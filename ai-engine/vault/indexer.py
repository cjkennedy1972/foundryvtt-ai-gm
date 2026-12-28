"""Semantic indexer for campaign lore — builds and queries searchable vector index.

Chunks campaign documents, generates embeddings, stores in HNSW index.
"""

import json
import math
import logging
import re
import time
import threading
from collections import OrderedDict
from dataclasses import dataclass
from operator import mul
from pathlib import Path
from typing import List, Optional, Dict, Tuple
import asyncio

logger = logging.getLogger(__name__)


class QueryCache:
    """Thread-safe LRU cache for query results with TTL.

    ponytail: simple dict-based LRU with time tracking. No external deps.
    """

    def __init__(self, max_size: int = 100, ttl_seconds: int = 300):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.cache: OrderedDict[str, Tuple[List, float]] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: str) -> Optional[List]:
        """Get cached result if exists and not expired."""
        with self.lock:
            if key not in self.cache:
                return None

            results, timestamp = self.cache[key]
            if time.time() - timestamp > self.ttl_seconds:
                del self.cache[key]
                return None

            # Move to end (LRU)
            self.cache.move_to_end(key)
            return results

    def set(self, key: str, results: List) -> None:
        """Cache results with current timestamp."""
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)

            self.cache[key] = (results, time.time())

            # Evict oldest if over size
            if len(self.cache) > self.max_size:
                self.cache.popitem(last=False)

    def clear(self) -> None:
        """Clear cache."""
        with self.lock:
            self.cache.clear()

    def stats(self) -> Dict:
        """Cache statistics."""
        with self.lock:
            return {
                "size": len(self.cache),
                "max_size": self.max_size,
                "ttl_seconds": self.ttl_seconds
            }


@dataclass
class RetrievalResult:
    """Single search result."""
    text: str
    source: str  # e.g., "settlement:redmarch", "npc:mara"
    score: float  # similarity score 0-1
    # The chunk's vector, so callers can compare results by meaning.
    embedding: Optional[List[float]] = None


class SemanticIndexer:
    """Builds and queries a semantic index of campaign lore."""

    def __init__(self, embedding_provider, index_path: str = ".vault_index",
                 cache_enabled: bool = True, cache_size: int = 100,
                 cache_ttl_seconds: int = 300):
        self.provider = embedding_provider
        self.index_path = Path(index_path)
        self.index_path.mkdir(parents=True, exist_ok=True)

        self.chunks: List[str] = []
        self.metadata: List[Dict] = []
        self.embeddings: List[List[float]] = []
        self.index = None
        self._norms: List[float] = []
        # Exact text -> vector from hidden or unfinished snapshots. Only ever
        # saves re-embedding; query() never sees it.
        self._reusable: Dict[str, List[float]] = {}
        # Bumped whenever the visible lore changes hands, so work that began
        # before the change can tell it is stale.
        self._revision = 0
        self._append_lock = asyncio.Lock()
        self._save_lock = threading.Lock()
        self._saved_revision = 0

        # Query result cache
        self.cache = QueryCache(max_size=cache_size, ttl_seconds=cache_ttl_seconds) if cache_enabled else None
        self._load_or_init_index()

    def _normalize_query(self, query_text: str) -> str:
        """Normalize query for cache key: lowercase, remove punctuation.

        ponytail: simple normalization to deduplicate similar queries.
        Helps cache hit rate on variant phrasings.
        """
        # Lowercase
        text = query_text.lower()
        # Remove punctuation but keep spaces
        text = re.sub(r'[^\w\s]', '', text)
        # Collapse whitespace
        text = ' '.join(text.split())
        return text

    def _load_or_init_index(self):
        """Load existing index or create new one."""
        chunks_file = self.index_path / "chunks.json"
        embeddings_file = self.index_path / "embeddings.json"

        if chunks_file.exists() and embeddings_file.exists():
            try:
                with open(chunks_file) as f:
                    data = json.load(f)
                    self.chunks = data.get("chunks", [])
                    self.metadata = data.get("metadata", [])

                with open(embeddings_file) as f:
                    self.embeddings = json.load(f)

                self._build_hnsw_index()
                logger.info(f"Loaded {len(self.chunks)} cached chunks")
                return
            except Exception as e:
                logger.warning(f"Failed to load cached index: {e}")

        logger.info("Starting fresh semantic index")

    def _build_hnsw_index(self):
        """Build HNSW index from embeddings (and the norms linear search uses)."""
        self.index, self._norms = self._build_search(self.embeddings)

    @staticmethod
    def _build_search(embeddings):
        """Build detached search state, never mutating the live index from a worker."""
        norms = [math.sqrt(sum(map(mul, e, e))) if e else 0.0 for e in embeddings]
        if not embeddings:
            return None, norms
        try:
            import hnswlib

            # From the vectors themselves: a provider's declared dimension is
            # a guess for any model it doesn't know (an OpenAI-compatible
            # server can serve anything), and a wrong one breaks add_items.
            dim = len(embeddings[0])
            index = hnswlib.Index(space="cosine", dim=dim)
            index.init_index(max_elements=len(embeddings), ef_construction=200, M=16)
            try:
                # Bound Python-list conversion time under the GIL.
                for start in range(0, len(embeddings), 256):
                    batch = embeddings[start:start + 256]
                    index.add_items(batch, list(range(start, start + len(batch))))
            except Exception as e:
                # Mixed dimensions (an embedding model was switched): don't keep
                # a half-built/empty index — use linear search instead.
                logger.warning(f"HNSW add_items failed ({e}); using fallback linear search.")
                return None, norms

            logger.info(f"Built HNSW index with {len(embeddings)} vectors")
            return index, norms
        except ImportError:
            logger.warning("hnswlib not installed. Using fallback linear search.")
            return None, norms

    async def index_settlement(self, settlement_id: str, settlement_data: Dict):
        """Index a settlement and its NPCs."""
        chunks = []

        # Index settlement description
        desc = settlement_data.get("character", "")
        if desc:
            chunks.append({
                "text": f"Settlement {settlement_id}: {desc}",
                "source": f"settlement:{settlement_id}:description"
            })

        # Index buildings
        for building_id, building in settlement_data.get("buildings", {}).items():
            building_desc = building.get("description", "") or building.get("services", "")
            if building_desc:
                chunks.append({
                    "text": f"Building {building_id} in {settlement_id}: {building_desc}",
                    "source": f"settlement:{settlement_id}:building:{building_id}"
                })

        # Index NPCs
        for npc_id, npc in settlement_data.get("npcs", {}).items():
            npc_desc = npc.get("description", "") or npc.get("occupation", "")
            goals = npc.get("goals", "")
            text_parts = [f"NPC {npc_id} ({npc.get('occupation', 'unknown')})"]
            if npc_desc:
                text_parts.append(npc_desc)
            if goals:
                text_parts.append(f"Goals: {goals}")

            chunks.append({
                "text": " ".join(text_parts),
                "source": f"settlement:{settlement_id}:npc:{npc_id}"
            })

        await self.add_chunks([c["text"] for c in chunks], [c["source"] for c in chunks])

    async def add_chunks(self, texts: List[str], sources: List[str]):
        """Add text chunks to the index."""
        if not texts:
            return

        async with self._append_lock:
            revision = self._revision
            embeddings = await self.provider.embed(texts)
            rows = [(t, s, e) for t, s, e in zip(texts, sources, embeddings) if e]
            await self._publish(revision, self.chunks + [t for t, _, _ in rows],
                                self.metadata + [{"source": s} for _, s, _ in rows],
                                self.embeddings + [e for _, _, e in rows])

    async def _publish(self, revision, chunks, metadata, embeddings, *, complete=False, persist=True):
        index, norms = await asyncio.to_thread(self._build_search, embeddings)
        if revision != self._revision:
            return  # hidden or superseded while building
        # Swap the entire snapshot without yielding. Old readers retain their lists.
        self._revision += 1
        self.chunks, self.metadata, self.embeddings = chunks, metadata, embeddings
        self.index, self._norms = index, norms
        if self.cache:
            self.cache.clear()
        if complete:
            self._reusable = {}
        if persist:
            await asyncio.to_thread(self._save_index, (chunks, metadata, embeddings), self._revision)

    def hide(self) -> None:
        """Stop serving the current lore at once, keeping its vectors for exact
        reuse. The disk copy is left alone: it is the warm cache."""
        self._revision += 1
        self._reusable.update(zip(self.chunks, self.embeddings))
        self.chunks, self.metadata, self.embeddings = [], [], []
        self._build_hnsw_index()
        if self.cache:
            self.cache.clear()

    async def replace_chunks(self, texts: List[str], sources: List[str], batch_size: int = 8):
        """Make the index hold exactly these chunks. add_chunks only ever
        appends, so a second campaign's lore sat beside the first's and an
        edited note kept its old text too. Embeds in batches; the provider's
        disk cache makes texts it has seen before free."""
        # Index paths are per embedding model. Reuse only exact text matches,
        # assigning the current campaign's sources even when a note moved.
        self._revision += 1
        revision = self._revision
        vectors = self._reusable
        vectors.update(zip(self.chunks, self.embeddings))
        pending = list(dict.fromkeys(text for text in texts if text not in vectors))
        successes = 0
        max_batch = batch_size
        deadline = getattr(self.provider, "index_timeout_seconds", None)
        offset = 0
        singleton_timeout = False
        while offset < len(pending) and revision == self._revision:
            batch = pending[offset:offset + batch_size]
            try:
                # Split stalled batches before the SDK retries the same payload.
                async with asyncio.timeout(deadline if len(batch) > 1 else None):
                    results = await self.provider.embed(batch)
            except TimeoutError:
                successes = 0
                if len(batch) <= 1:
                    if not singleton_timeout:
                        # One unusually long note must not block all later notes.
                        singleton_timeout = True
                        offset += 1
                        continue
                    logger.warning("Repeated timeouts. Saving partial lore for next load.")
                    break
                batch_size = len(batch) // 2
                logger.warning("Embedding timed out. Retrying with batches of %d", batch_size)
                continue
            singleton_timeout = False
            vectors.update((t, v) for t, v in zip(batch, results) if v)
            offset += len(batch)
            # A temporary outage should not throttle the rest of the vault.
            successes += 1
            if successes >= 4:
                batch_size = min(max_batch, batch_size * 2)
                successes = 0
        if revision != self._revision:
            return  # hidden or replaced meanwhile; this lore is stale
        kept = [(t, s, vectors[t]) for t, s in zip(texts, sources) if vectors.get(t)]
        await self._publish(revision, [t for t, _, _ in kept], [{"source": s} for _, s, _ in kept],
                            [e for _, _, e in kept], complete=len(kept) == len(texts),
                            persist=bool(kept) or not texts)
        logger.info(f"Index now holds {len(self.chunks)} chunks")

    async def query(self, query_text: str, top_k: int = 5) -> List[RetrievalResult]:
        """Search index for similar passages.

        Checks cache first (normalized query key), falls back to embedding + search.
        """
        if not self.chunks:
            return []

        # Check cache
        cache_key = f"{self._normalize_query(query_text)}:{top_k}"
        if self.cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                logger.debug(f"Cache hit: {query_text[:50]}")
                return cached

        revision = self._revision

        # Embed query
        embeddings = await self.provider.embed([query_text])
        if not embeddings or not embeddings[0]:
            return []

        query_embedding = embeddings[0]

        # Search
        if self.index:
            results = self._search_hnsw(query_embedding, top_k)
        else:
            # Off the event loop: pure-Python cosine over every chunk took
            # 0.37s for 2000 chunks x 2560 dims, freezing Foundry socket and
            # delaying the turn's first narration. ponytail: install hnswlib
            # (or vectorise with numpy) if that latency itself starts to matter.
            results = await asyncio.to_thread(self._search_linear, query_embedding, top_k)

        if revision != self._revision:
            return []  # the lore changed mid-query; these may be another campaign's

        # Cache results
        if self.cache:
            self.cache.set(cache_key, results)

        return results

    def _search_hnsw(self, query_embedding: List[float], top_k: int) -> List[RetrievalResult]:
        """Search using HNSW index."""
        try:
            labels, distances = self.index.knn_query([query_embedding], k=min(top_k, len(self.chunks)))

            results = []
            for label, distance in zip(labels[0], distances[0]):
                if label < len(self.chunks):
                    # Convert distance to similarity (cosine distance -> similarity)
                    similarity = 1 - (distance / 2)  # Normalize from [-1, 1] to [0, 1]
                    results.append(RetrievalResult(
                        text=self.chunks[label],
                        source=self.metadata[label].get("source", "unknown"),
                        embedding=self.embeddings[label],
                        score=float(max(0, min(1, similarity)))  # Keep NumPy scalars out of API results
                    ))

            return results
        except Exception as e:
            logger.error(f"HNSW search failed: {e}")
            return []

    def _search_linear(self, query_embedding: List[float], top_k: int) -> List[RetrievalResult]:
        """Linear search fallback when HNSW unavailable: cosine against every
        chunk, using the norms cached by _build_hnsw_index.

        ponytail: pure Python, ~5x faster than recomputing both norms per
        chunk as this used to; install hnswlib (or vectorise with numpy) if a
        vault grows past what that covers.
        """
        norm_q = math.sqrt(sum(map(mul, query_embedding, query_embedding)))
        if not norm_q:
            return []
        # Runs in a thread: hold these lists, hide() may swap them mid-search.
        chunks, metadata, embeddings, norms = self.chunks, self.metadata, self.embeddings, self._norms
        dim = len(query_embedding)
        scores = []
        for i, (embedding, norm_e) in enumerate(zip(embeddings, norms)):
            if norm_e and len(embedding) == dim:
                cosine = sum(map(mul, query_embedding, embedding)) / (norm_q * norm_e)
                scores.append((i, (cosine + 1) / 2))  # reported in [0, 1]

        scores.sort(key=lambda x: x[1], reverse=True)
        return [
            RetrievalResult(
                text=chunks[idx],
                source=metadata[idx].get("source", "unknown"),
                embedding=embeddings[idx],
                score=max(0, min(1, score)),
            )
            for idx, score in scores[:top_k]
        ]

    def _save_index(self, snapshot=None, revision: Optional[int] = None):
        """Persist one consistent snapshot; an older one never lands on a newer."""
        chunks, metadata, embeddings = snapshot or (self.chunks, self.metadata, self.embeddings)
        revision = self._revision if revision is None else revision
        try:
            with self._save_lock:
                if revision < self._saved_revision:
                    return
                chunks_file = self.index_path / "chunks.json"
                embeddings_file = self.index_path / "embeddings.json"
                chunks_tmp = chunks_file.with_suffix(".json.tmp")
                embeddings_tmp = embeddings_file.with_suffix(".json.tmp")
                chunks_tmp.write_text(json.dumps({"chunks": chunks, "metadata": metadata}))
                # A single dumps of millions of floats monopolizes the GIL
                # even on a worker thread. Keep each encoder call to one row.
                with embeddings_tmp.open("w") as stream:
                    stream.write("[")
                    for i, vector in enumerate(embeddings):
                        if i:
                            stream.write(",")
                        stream.write(json.dumps(vector))
                    stream.write("]")
                # Without chunks.json the index loads as empty, so a crash
                # between the renames cannot pair texts with the wrong vectors.
                chunks_file.unlink(missing_ok=True)
                embeddings_tmp.replace(embeddings_file)
                chunks_tmp.replace(chunks_file)
                self._saved_revision = revision
            logger.info(f"Saved index with {len(chunks)} chunks")
        except Exception as e:
            logger.error(f"Failed to save index: {e}")

    def get_stats(self) -> Dict:
        """Get index statistics."""
        stats = {
            "total_chunks": len(self.chunks),
            "embedding_dim": len(self.embeddings[0]) if self.embeddings else self.provider.get_dimension(),
            "provider": self.provider.__class__.__name__,
            "index_path": str(self.index_path)
        }

        # Add cache stats if enabled
        if self.cache:
            stats["cache"] = self.cache.stats()

        return stats

    def clear_cache(self) -> None:
        """Clear query result cache."""
        if self.cache:
            self.cache.clear()
            logger.info("Query cache cleared")
