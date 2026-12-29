"""
Campaign Context Loader — reads campaign data from the Obsidian vault
and makes it available to the AI GM's system prompt.
"""

import asyncio
import math
import os
import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple

from config import settings
from utils.token_counter import CHARS_PER_TOKEN
from utils.path_safety import sanitize_filename, validate_contained_path
from utils.tasks import spawn

logger = logging.getLogger(__name__)

_HEADING_RE = re.compile(r"^#{1,3}\s+.+$", re.MULTILINE)
_WORD_RE = re.compile(r"\w+")


# Headings that title a section rather than name a character. Needed for the
# multi-NPC layout, where the characters are ## headings and their own
# subsections are ### headings at the same depth the regex matches. A note
# that holds ONE NPC does not rely on this list — its title names the
# character whatever its sections are called.
SECTION_HEADINGS = frozenset({
    "abilities", "act i npcs", "act ii npcs", "act iii npcs", "allies",
    "antagonists", "appearance", "background", "description", "enemies",
    "first appearance", "goals", "history", "hooks", "inventory",
    "key npcs", "motivations", "notes", "npcs", "overview", "personality",
    "quotes", "relationships", "secrets", "stat block", "summary",
    "tactics", "voice",
})


_MAP_PREFIX = re.compile(r"^\s*(?:map|scene)\b\s*[\d.]*\s*[:–—-]\s*", re.IGNORECASE)


def scene_key(name: str) -> str:
    """A scene name reduced to what identifies the place, so "Map 6.4: Temple
    of Paladine" (an imported map), "Scene - Temple of Paladine" (its note) and
    "Temple of Paladine" (the campaign's scene) are the same one."""
    name = _MAP_PREFIX.sub("", str(name or "")).lower().replace("’", "'").replace("'", "")
    return re.sub(r"\W+", " ", re.sub(r"^the\s+", "", name.strip())).strip()


def _tokenize(text: str) -> List[str]:
    return _WORD_RE.findall(text.lower())


def _bm25_rank(query: str, documents: List[str], max_results: int,
               k1: float = 1.5, b: float = 0.75) -> List[int]:
    """Rank documents against a query with BM25. Returns indices of the top
    max_results documents with a nonzero score, best first.

    Pure Python, no dependencies: a campaign vault is a few hundred lore
    chunks at most, far too small to justify a vector index or an embedding
    model, and BM25's term-rarity weighting handles this proper-noun-heavy
    content (NPC/place names) better than naive keyword-overlap counting.
    """
    if not documents or not query.strip():
        return []
    tokenized_docs = [_tokenize(doc) for doc in documents]
    doc_lens = [len(d) for d in tokenized_docs]
    avgdl = sum(doc_lens) / len(doc_lens) if doc_lens else 0
    n_docs = len(documents)

    df: Dict[str, int] = {}
    for doc in tokenized_docs:
        for term in set(doc):
            df[term] = df.get(term, 0) + 1

    scores = [0.0] * n_docs
    for term in set(_tokenize(query)):
        n_qi = df.get(term, 0)
        if n_qi == 0:
            continue
        idf = math.log((n_docs - n_qi + 0.5) / (n_qi + 0.5) + 1)
        for i, doc in enumerate(tokenized_docs):
            f = doc.count(term)
            if f == 0:
                continue
            denom = f + k1 * (1 - b + b * doc_lens[i] / avgdl) if avgdl else f
            scores[i] += idf * (f * (k1 + 1)) / denom

    ranked = sorted(range(n_docs), key=lambda i: scores[i], reverse=True)
    return [i for i in ranked[:max_results] if scores[i] > 0]


def _unique_npc_id(npc_registry, name: str) -> str:
    """The id for *name*, suffixed if another NPC already sanitised to it."""
    base = re.sub(r"[^a-z0-9_]", "_", name.lower())
    npc_id = base
    for n in range(2, 1000):  # bounded: a misbehaving registry must never hang the loader
        existing_name = getattr(npc_registry.get_npc(npc_id), "npc_name", None)
        if not isinstance(existing_name, str) or existing_name.lower() == name.lower():
            return npc_id
        npc_id = f"{base}_{n}"
    return npc_id


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class CampaignLoader:
    """Loads and caches campaign data from the Obsidian vault."""

    # Shared reference files loaded for every campaign
    SHARED_FILES = [
        "DnD_SRD_v5.2.1_Full_Text.txt",
        "DM_Reference.md",
        "Dungeons_and_Dragons.md",
    ]

    # Class-level so a loader built with __new__ has them too.
    _semantic_indexer = None
    _index_task: Optional[asyncio.Task] = None
    _index_generation = 0
    _index_status = "idle"
    _index_error: Optional[str] = None

    def __init__(self, vault_path: str = None, semantic_indexer=None):
        self.vault_path = vault_path or settings.campaign_vault_path
        self._data: Dict[str, str] = {}
        # campaign.json for the loaded campaign: the structured source the
        # Markdown is rendered from. Held so callers read fields off it rather
        # than parsing them back out of the render.
        self._campaign_data: Dict[str, Any] = {}
        self._loaded_campaign: str = ""
        self._srd_chunks: List[str] = []
        # (source_key, chunk_text) for campaign-specific lore — excludes the
        # shared reference files (SRD/DM reference), which have their own
        # dedicated search_srd() path for rules lookups.
        self._vault_chunks: List[Tuple[str, str]] = []
        self._semantic_indexer = semantic_indexer

    @property
    def index_status(self) -> str:
        """Semantic lore index: "idle", "indexing", "ready" (every chunk is
        searchable), "partial" (some could not be embedded) or "error"."""
        return self._index_status

    @property
    def campaign_scenes(self) -> List[Dict[str, Any]]:
        """The loaded campaign's scenes from campaign.json ([] if none)."""
        scenes = (getattr(self, "_campaign_data", None) or {}).get("scenes")
        return [s for s in scenes if isinstance(s, dict)] if isinstance(scenes, list) else []

    @property
    def current_campaign_name(self) -> str:
        """The campaign whose vault files are currently loaded, "" if none.

        Public read accessor for `_loaded_campaign`, which api/routes/campaign.py
        needs to answer "which campaign is loaded right now?".
        """
        return self._loaded_campaign

    def resolve_path(self) -> Path:
        """Resolve the vault path, handling ~ expansion."""
        path = Path(self.vault_path).expanduser()
        return path

    async def reload(self) -> Dict[str, str]:
        """Re-read the loaded campaign from disk, dropping the load() cache.

        load() returns its cached data for a campaign that is already loaded,
        so lore files written after startup (e.g. by campaign enrichment) were
        invisible until a restart. This re-runs the whole load, including the
        keyword and semantic indexes. Callers should also refresh the
        LLMManager (refresh_campaign_context) so the new context is used.

        Reads into a fresh loader and swaps the result in: load() empties
        the data before re-reading the folder, and a turn running during
        that (a mid-session enrichment) got no scene briefing or NPCs.
        """
        fresh = CampaignLoader(self.vault_path)
        campaign = self._loaded_campaign
        await fresh.load(campaign)
        if self._loaded_campaign != campaign:
            return self._data  # another campaign was loaded meanwhile
        (self._data, self._campaign_data, self._srd_chunks, self._vault_chunks, self._loaded_campaign) = (
            fresh._data, fresh._campaign_data, fresh._srd_chunks, fresh._vault_chunks, fresh._loaded_campaign)
        await self._index_in_background()
        return self._data

    async def load(self, campaign_name: str = "") -> Dict[str, str]:
        """Load campaign files and return as dict of name->content.

        Loads shared reference files plus all .md files found in the
        campaign's own subfolder (if campaign_name is provided).
        """
        if campaign_name and campaign_name == self._loaded_campaign and self._data:
            return self._data

        # Held locally: a load that overlaps this one swaps in its own dict.
        data = self._data = {}
        self._campaign_data = {}
        self._loaded_campaign = campaign_name
        # Before the first await, so no turn can look up the last campaign's lore.
        self._cancel_indexing()
        if self._semantic_indexer:
            self._semantic_indexer.hide()
        vault_path = self.resolve_path()
        if not vault_path.exists():
            logger.warning(f"Vault path not found: {vault_path}")
            return {}

        # Load shared reference files
        for filename in self.SHARED_FILES:
            file_path = vault_path / filename
            if file_path.exists():
                content = await asyncio.to_thread(file_path.read_text, encoding="utf-8")
                key = filename.split("/")[-1].replace(".md", "").replace(".txt", "")
                data[key] = content
                if "SRD" in filename:
                    self._srd_chunks = self._chunk_text(content)

        # Load campaign-specific files from the vault's Campaigns/<safe_name>/
        # folder (and all its subfolders: Story/, NPCs/, Quests/, ...).
        # Resolved via the same helper the deploy pipeline uses so the
        # sanitized folder name (e.g. ":" -> "_") matches on disk.
        campaign_files = 0
        if campaign_name:
            from campaign.obsidian_sync import get_campaign_folder
            campaign_dir = get_campaign_folder(vault_path, campaign_name)
            if not campaign_dir.is_dir():
                # Fall back to the legacy flat layout <vault>/<campaign_name>/
                campaign_dir = vault_path / campaign_name
                # Contain the legacy path: an unsanitised name must not walk
                # out of the vault.
                resolved = os.path.realpath(campaign_dir)
                if not (resolved + os.sep).startswith(os.path.realpath(vault_path) + os.sep):
                    logger.warning(f"Campaign name {campaign_name!r} escapes the vault; ignored")
                    campaign_dir = None
            if campaign_dir is not None and campaign_dir.is_dir():
                for file_path in sorted(campaign_dir.rglob("*.md")):
                    try:
                        content = await asyncio.to_thread(file_path.read_text, encoding="utf-8")
                    except (UnicodeDecodeError, OSError) as read_err:
                        logger.warning(f"Skipping {file_path.name}: {read_err}")
                        continue
                    # Use the path relative to the campaign dir as the key so
                    # files with the same stem in different subfolders (e.g.
                    # NPCs/Index.md vs Quests/Index.md) don't clobber each other.
                    rel = file_path.relative_to(campaign_dir).with_suffix("")
                    data[str(rel)] = content
                    campaign_files += 1

                manifest = campaign_dir / "campaign.json"
                if manifest.exists():
                    try:
                        raw = await asyncio.to_thread(manifest.read_text, encoding="utf-8")
                        loaded = json.loads(raw)
                        if isinstance(loaded, dict) and self._data is data:
                            self._campaign_data = loaded
                    except (json.JSONDecodeError, OSError) as manifest_err:
                        logger.warning(f"Could not read {manifest}: {manifest_err}")
            else:
                logger.warning(
                    f"Campaign folder not found for {campaign_name!r}: tried "
                    f"{get_campaign_folder(vault_path, campaign_name)} and "
                    f"{vault_path / campaign_name}"
                )

        if self._data is not data:
            return self._data  # superseded by a newer load
        logger.info(
            f"Loaded {len(data)} files for campaign={campaign_name!r} "
            f"({campaign_files} campaign-specific) from {vault_path}"
        )
        self._build_vault_index()
        await self._index_in_background()
        return self._data

    def _cancel_indexing(self) -> None:
        """Stop the running index task and disown whatever it still reports."""
        if self._index_task:
            self._index_task.cancel()
        self._index_generation += 1
        self._index_status = "idle"
        self._index_error = None

    async def _index_in_background(self) -> None:
        """Embed the lore without making the caller wait: a big vault on a slow
        embedding host takes many minutes, and a campaign start that waited for
        it left the game paused with no opening. load() has already hidden the
        previous campaign's lore; a reload keeps serving its own until the new
        snapshot is published."""
        if not self._semantic_indexer:
            return
        self._cancel_indexing()
        self._index_status = "indexing"
        self._index_task = spawn(self._index_semantic())

    async def _index_semantic(self) -> None:
        """Make the semantic index SemanticRAG queries each turn hold exactly
        this campaign's lore chunks — not the last campaign's as well.

        Each chunk is embedded under its note's title: a section is often
        just "## Description" and a line, which says nothing about what it
        describes, so it matched any query equally badly."""
        generation = self._index_generation
        texts, sources = [], []
        for source, chunk in self._vault_chunks:
            title = self._note_title(source)
            first_line = chunk.split("\n", 1)[0]
            texts.append(chunk if title.lower() in first_line.lower() else f"# {title}\n{chunk}")
            sources.append(source)
        error = None
        if texts != self._semantic_indexer.chunks:
            try:
                await self._semantic_indexer.replace_chunks(texts, sources)
            except Exception as e:
                logger.warning(f"Semantic indexing of campaign lore failed; lore lookup is off until the next load: {e}")
                error = type(e).__name__
        if generation != self._index_generation:
            return  # a newer load owns the index and its status
        if error:
            # Hidden, not stale: no lore is better than another campaign's.
            self._semantic_indexer.hide()
        elif texts and not self._semantic_indexer.chunks:
            error = "NoEmbeddings"
        self._index_error = error
        if error:
            self._index_status = "error"
        else:
            self._index_status = "ready" if texts == self._semantic_indexer.chunks else "partial"

    def _build_vault_index(self) -> None:
        """Chunk every loaded campaign-lore file for search_vault().

        Excludes the shared reference files (SRD/DM reference/core rules) —
        those are rules text, not campaign lore, and already have their own
        search_srd() path.
        """
        shared_keys = {
            f.split("/")[-1].replace(".md", "").replace(".txt", "")
            for f in self.SHARED_FILES
        }
        # Notes the system prompt carries in full (canon, house rules) and the
        # part of the world note it carries are left out: retrieving them only
        # repeats the prompt and spends the lookup's few slots on it.
        in_prompt = {self._context_key("Canon"), self._house_rules_key()} - {None}
        world_key = self._world_key()
        self._vault_chunks = []
        for key, content in self._data.items():
            if key in shared_keys or key in in_prompt:
                continue
            if key == world_key:
                content = self._world_parts()[1]
            for chunk in self._chunk_by_headings(content):
                self._vault_chunks.append((key, chunk))

    def register_vault_npcs(self, npc_registry) -> int:
        """Register this campaign's NPCs in the personality registry.

        Reads campaign.json, which is what the Markdown notes are rendered
        from. This used to regex the render instead, which cost every field
        the render drops (alignment, disposition, personality) and handed the
        registry a 400-character slab of raw Markdown as the description.

        Falls back to scanning the notes when there is no campaign.json, for
        hand-made and legacy vaults that only ever had prose.

        Returns the number of newly registered NPCs.
        """
        npcs = self._campaign_data.get("npcs")
        if isinstance(npcs, list) and npcs:
            return self._register_npcs_from_manifest(npcs, npc_registry)
        return self._register_npcs_from_notes(npc_registry)

    @staticmethod
    def _register_npcs_from_manifest(npcs: List[Dict[str, Any]], npc_registry) -> int:
        registered = 0
        for npc in npcs:
            if not isinstance(npc, dict):
                continue
            name = str(npc.get("name", "")).strip()
            if not name or npc_registry.get_npc_by_name(name) is not None:
                continue

            record = npc_registry.register_npc(
                npc_id=_unique_npc_id(npc_registry, name),
                npc_name=name,
                description=str(npc.get("description", "")),
                alignment=npc.get("alignment") or None,
                disposition=_as_float(npc.get("disposition"), 0.0),
            )
            # NPCRecord.personality is {category: [trait, ...]}; the manifest
            # carries a flat list.
            traits = npc.get("personality")
            if isinstance(traits, list) and traits:
                npc_registry.set_npc_personality(record.npc_id, {"traits": [str(t) for t in traits]})
            elif isinstance(traits, dict) and traits:
                npc_registry.set_npc_personality(record.npc_id, traits)

            for note in ("role", "faction", "first_appearance"):
                if npc.get(note):
                    record.notes.append(f"{note.replace('_', ' ').title()}: {npc[note]}")
            registered += 1

        if registered:
            logger.info(f"[NPC] Registered {registered} NPCs from campaign.json")
        return registered

    def _register_npcs_from_notes(self, npc_registry) -> int:
        """Legacy path: recover names from the Markdown when no manifest exists."""
        import re
        registered = 0
        seen: set = set()

        heading_re = re.compile(r"^#{1,3}\s+(.+)", re.MULTILINE)
        title_re = re.compile(r"^#\s+(.+)", re.MULTILINE)
        bold_re = re.compile(r"^\*\*([^*:]+):\*\*", re.MULTILINE)

        def is_section(text: str) -> bool:
            return text.strip().strip("*").strip().lower() in SECTION_HEADINGS

        for key, content in self._data.items():
            if "npc" not in key.lower():
                continue
            # Two layouts have to work here. One note per NPC, where the single
            # title IS the character and every ## below it is a section of
            # their sheet — take the title alone, or the note's own
            # "## Description" and "## Stat Block" register as characters. And
            # one note listing many NPCs, where the title is a section label
            # like "Key NPCs" and the ## headings are the characters — scan
            # everything, as before.
            titles = title_re.findall(content)
            if len(titles) == 1 and not is_section(titles[0]):
                names = titles
            else:
                names = heading_re.findall(content) or bold_re.findall(content)
            for raw in names:
                name = raw.strip().strip("*").strip()
                if not name or len(name) > 60 or is_section(name):
                    continue
                if name in seen:
                    continue
                seen.add(name)

                # Extract a short description from the text block after the heading
                idx = content.find(raw)
                snippet = content[idx : idx + 400].strip()

                npc_id = _unique_npc_id(npc_registry, name)
                if npc_registry.get_npc_by_name(name) is None:
                    npc_registry.register_npc(
                        npc_id=npc_id,
                        npc_name=name,
                        description=snippet,
                    )
                    registered += 1

        if registered:
            logger.info(f"[NPC] Registered {registered} vault NPCs by scanning notes")
        return registered

    def _chunk_text(self, text: str, target_tokens: int = 500) -> List[str]:
        """Split text into token-aware chunks for context window management.

        Uses a ~6 char/token ratio as a rough estimate to stay within
        token budgets while breaking at paragraph boundaries.
        """
        char_budget = target_tokens * 6  # Rough char/token ratio for English
        window = 200  # how far from the budget a break is still worth taking
        chunks = []
        start = 0
        while start < len(text):
            end = start + char_budget
            if end < len(text):
                # Break at a paragraph boundary for clean context, else a line
                # ending, else hard-split on the budget.
                #
                # Both directions: this only searched forward, so a paragraph
                # break a few characters BEFORE the budget was ignored and the
                # chunk cut mid-sentence into the next paragraph instead. And
                # the line-ending search was unbounded, so a note with one long
                # line produced a single 40,000-character chunk against a 3,000
                # budget — which also skews avgdl and misprices every other
                # chunk in the BM25 ranking.
                for sep, offset in (("\n\n", 2), ("\n", 1)):
                    back = text.rfind(sep, max(start, end - window), end)
                    forward = text.find(sep, end, end + window)
                    breaks = [p + offset for p in (back, forward) if p != -1]
                    if breaks:
                        end = min(breaks, key=lambda p: abs(p - end))
                        break
            chunks.append(text[start:end].strip())
            start = end
        return chunks

    def _chunk_by_headings(self, text: str, target_tokens: int = 150) -> List[str]:
        """Split markdown into sections at ## headings, so one NPC/location/
        quest stays a single retrievable chunk instead of being cut mid-thought
        by a fixed character budget. Falls back to _chunk_text (paragraph-
        boundary splitting) for headingless text and for any section still
        oversized after the heading split.

        target_tokens defaults much smaller than _chunk_text's SRD default
        (150 vs 500): these chunks get rendered as single-line "anchor fact"
        bullets, not verbose rules references, so shorter is more useful.
        """
        positions = [m.start() for m in _HEADING_RE.finditer(text)]
        if not positions:
            return self._chunk_text(text, target_tokens=target_tokens)

        sections = []
        if positions[0] > 0:
            lead = text[: positions[0]].strip()
            if lead:
                sections.append(lead)
        # A heading with no body of its own ("## Details" straight above its
        # "### ..." subsections) is carried into the next section rather than
        # kept as a chunk that says nothing and still matches queries.
        carry = ""
        for i, start in enumerate(positions):
            end = positions[i + 1] if i + 1 < len(positions) else len(text)
            section = text[start:end].strip()
            if "\n" not in section:
                carry += section + "\n\n"
                continue
            sections.append(carry + section)
            carry = ""

        char_budget = target_tokens * 6
        chunks = []
        for section in sections:
            if not section:
                continue
            if len(section) > char_budget * 1.5:
                chunks.extend(self._chunk_text(section, target_tokens=target_tokens))
            else:
                chunks.append(section)
        return chunks

    def search_vault(self, query: str, max_results: int = 5) -> List[str]:
        """Retrieve the most relevant campaign-lore chunks for a query via BM25.

        Scoped to campaign-specific lore (world notes, NPCs, quests,
        locations) — rules lookups have their own search_srd() path.
        """
        if not self._vault_chunks:
            return []
        texts = [text for _source, text in self._vault_chunks]
        top = _bm25_rank(query, texts, max_results)
        return [f"[{self._vault_chunks[i][0]}] {self._vault_chunks[i][1]}" for i in top]

    @property
    def srd_chunks(self) -> List[str]:
        return self._srd_chunks

    async def search_srd(self, query: str, max_results: int = 3) -> str:
        """Simple keyword search through the SRD chunks."""
        query_lower = query.lower()
        scores = []
        keywords = query_lower.split()

        for i, chunk in enumerate(self._srd_chunks):
            chunk_lower = chunk.lower()
            score = sum(1 for kw in keywords if kw in chunk_lower)
            if score > 0:
                scores.append((score, i, chunk))

        scores.sort(reverse=True)
        selected = [chunk for _, _, chunk in scores[:max_results]]

        if selected:
            return "## SRD Reference ##\n" + "\n---\n".join(selected)
        return ""

    async def get_npc_context(self) -> str:
        """Extract NPC context from loaded files."""
        return self.get_npc_context_sync()

    def get_npc_context_sync(self) -> str:
        """The NPC section of the system prompt: empty for a campaign with
        one note per NPC, which reach the model when they are in play (on
        the map or named — chat_listener's characters block) or when a turn
        describes them (lore retrieval). A list of every NPC would grow with
        the campaign on every turn. This used to return the first note whose
        path held "NPC": one arbitrary character, in every prompt.

        A campaign with its NPCs in one root note (the old layout) still
        gets that note.
        """
        for key, content in self._data.items():
            if "NPC" in key and "/" not in key:
                return f"## NPCs ##\n{content}"
        return ""

    async def get_world_context(self) -> str:
        """Extract worldbuilding context from loaded files."""
        return self.get_world_context_sync()

    def get_world_context_sync(self) -> str:
        """The world section of the system prompt: the campaign's own
        worldbuilding, up to WORLD_CONTEXT_MAX_TOKENS. What enrichment
        appended and anything past the cap are indexed for retrieval
        instead (_build_vault_index)."""
        head, _ = self._world_parts()
        return f"## Worldbuilding ##\n{head}" if head else ""

    def _world_key(self) -> Optional[str]:
        # The campaign's own root Worldbuilding note wins; otherwise a note like
        # "Lore/Sources/x/World of Krynn" could shadow it just by sorting first.
        if "Worldbuilding" in self._data:
            return "Worldbuilding"
        return next((k for k in self._data
                     if ("Worldbuilding" in k or "World" in k) and not k.startswith("Lore/Sources/")), None)

    def _world_parts(self) -> Tuple[str, str]:
        """(the part of the world note the system prompt carries, the rest).

        The system prompt goes out on every turn, and whatever it takes comes
        out of the room left for recent conversation. Enrichment appends a
        "## From <source>" section per source to this note, so carrying it
        whole let each sourcebook shrink the GM's short-term memory — to the
        last two messages once the prompt filled the budget. Those sections
        are kept for retrieval, which surfaces them when they are relevant.
        """
        key = self._world_key()
        if not key:
            return "", ""
        md = self._data[key]
        # Enrichment only ever appends, so everything from its first section
        # on is sourced lore, including any headings its additions contain.
        cut = re.search(r"^## From ", md, re.MULTILINE)
        authored, sourced = (md[:cut.start()], md[cut.start():]) if cut else (md, "")
        limit = settings.world_context_max_tokens * CHARS_PER_TOKEN
        if len(authored) > limit:
            # At the last section or paragraph boundary under the cap (whichever
            # is later), so no fact is cut in half.
            split = max(authored.rfind("\n## ", 0, limit), authored.rfind("\n\n", 0, limit))
            split = split if split > 0 else limit
            authored, sourced = authored[:split], authored[split:] + "\n\n" + sourced
        return authored.strip(), sourced.strip()

    def _note_title(self, source: str) -> str:
        """What a note is about, for titling its retrieval chunks. Usually its
        file name; but "NPCs/Index" is titled by its folder, and a numbered
        note (enrichment's Lore/Sources/<id>/03) by its own first heading."""
        parts = source.split("/")
        if parts[-1].lower() == "index" and len(parts) > 1:
            return parts[-2]
        if parts[-1].isdigit():
            first = self._data.get(source, "").lstrip().split("\n", 1)[0]
            if first.startswith("# "):
                return first[2:].strip()
            return parts[-2] if len(parts) > 1 else parts[-1]
        return parts[-1]

    def _context_key(self, marker: str) -> Optional[str]:
        return next((k for k in self._data if marker in k), None)

    def _house_rules_key(self) -> Optional[str]:
        return next((k for k in self._data
                     if "houserules" in k.lower().replace("_", "").replace("-", "")), None)

    def get_house_rules_context_sync(self) -> str:
        """Synchronous version of get_house_rules_context for use in system prompt."""
        for key, content in self._data.items():
            # Match "HOUSE_RULES", "HouseRules", "house-rules", etc.
            normalized = key.lower().replace("_", "").replace("-", "")
            if normalized == "houserules" or "houserules" in normalized:
                return f"## House Rules ##\n{content}"
        return ""

    def get_canon_context_sync(self) -> str:
        """Synchronous version of get_canon_context for use in system prompt."""
        for key, content in self._data.items():
            if "Canon" in key:
                return f"## Canon / Established Facts ##\n{content}"
        return ""

    def get_scene_briefing(self, scene_name: str) -> str:
        """Return the authored description/atmosphere for a scene, for per-turn
        grounding.

        The GM is a text model and cannot see the map image, so without this it
        narrates off the campaign *title* and drifts (e.g. narrating a "library
        of flesh" while standing on an authored wilderness-cave map). This pulls
        the scene's own vault file so narration matches the map that is actually
        displayed. Returns "" for improvised/generated scenes with no vault file.
        """
        want = scene_key(scene_name)
        if not want:
            return ""
        # The rooms this map shows: one published map often holds several of
        # the campaign's scenes, and is named "Map 5.2: ..." after none of them.
        rooms = {scene_key(s.get("name", "")) for s in self.campaign_scenes
                 if scene_key(s.get("foundry_scene_name") or "") == want} - {want}
        # Prefer the scene-specific Story file, then a Locations file, then any
        # loaded file whose name contains the scene name.
        best, parts = None, {}
        for key, content in self._data.items():
            kl = key.lower()
            if not (kl.startswith("story/") or kl.startswith("locations/")):
                continue
            base = scene_key(key.split("/")[-1])
            if base == want and kl.startswith("story/scene - "):
                # Story/Scene file is the most specific — take it and stop.
                best = content
                break
            if base == want or want in base:
                best = best or content
            elif base in rooms and (base not in parts or kl.startswith("story/")):
                parts[base] = content
        if best:
            return self._narratable(best)
        texts = [self._narratable(c) for c in parts.values()]
        return "\n\n".join(t if len(t) <= 700 else t[:700].rsplit(" ", 1)[0] + "…" for t in texts[:8])

    @staticmethod
    def _narratable(best: str) -> str:
        # Drop the "## Map" section — that's the image-gen prompt, not narration
        # the GM should read aloud — and the leading tags line.
        lines = []
        skip = False
        for line in best.splitlines():
            if line.strip().lower().startswith("## map"):
                skip = True
                continue
            if line.startswith("## "):
                skip = False
            if skip or line.strip().startswith("tags:"):
                continue
            lines.append(line)
        briefing = "\n".join(lines).strip()
        return briefing

    def get_encounter_context_for_scene(self, scene_name: str) -> str:
        """Return encounter briefs whose linked scene matches scene_name.

        Reads the loaded Encounters.md (key "Encounters"), splits on `---`
        separators, and returns only the sections whose **Scene:** line matches.
        Returns an empty string when no encounters are relevant.
        """
        raw = self._data.get("Encounters", "")
        if not raw or not scene_name:
            return ""

        want = scene_key(scene_name)
        here = {want} | {scene_key(s.get("name", "")) for s in self.campaign_scenes
                         if scene_key(s.get("foundry_scene_name") or "") == want}

        # Split into per-encounter blocks (separator written by save_encounter_notes)
        blocks = [b.strip() for b in raw.split("---") if b.strip()]
        matched = []
        for block in blocks:
            # Match lines like "**Scene:** The Sunken Crypt"
            for line in block.splitlines():
                if line.startswith("**Scene:**"):
                    scene_val = line.replace("**Scene:**", "").strip()
                    if scene_key(scene_val) in here:
                        matched.append(block)
                    break

        if not matched:
            return ""

        header = (
            "## Encounter Briefs for This Scene\n"
            "Pre-staged hidden tokens are already on the map. "
            "Watch for trigger conditions in player actions and dialogue.\n\n"
        )
        return header + "\n\n---\n\n".join(matched)

    async def get_campaign_state(self) -> str:
        """Extract current campaign state."""
        for key, content in self._data.items():
            if "State" in key or "Campaign" in key:
                return f"## Campaign State ##\n{content}"
        return ""

    async def get_character_hooks(self) -> str:
        """Extract character hooks/backstory."""
        for key, content in self._data.items():
            # By title: "Character Creation — Backgrounds" is a rules note.
            if "Hook" in key.split("/")[-1]:
                return f"## Character Hooks ##\n{content}"
        return ""

    async def get_dm_reference(self) -> str:
        """Extract DM reference notes."""
        for key, content in self._data.items():
            if "DM" in key or "Reference" in key:
                return f"## DM Reference ##\n{content}"
        return ""

    async def get_session_plan(self) -> str:
        """Extract session plan."""
        for key, content in self._data.items():
            title = key.split("/")[-1]
            # The engine's own "Session Recap - <date>" is what happened, not what is planned.
            if title.startswith(("Session", "Next Session")) and not title.startswith("Session Recap"):
                return f"## Session Plan ##\n{content}"
        return ""

    def get_all_loaded_data(self) -> Dict[str, str]:
        """Return all loaded campaign data."""
        return dict(self._data)

    async def load_custom_campaign(
        self, name: str, files: List[str]
    ) -> Dict[str, Any]:
        """Load a custom set of campaign files into a campaign-specific subfolder.

        Creates a subfolder under the vault at:
            <vault>/<CampaignName>/
        Copies (via symlink) the selected source files into that subfolder
        so Obsidian can still see the original files and any edits the GM
        makes inside the campaign folder propagate back.

        All file paths are validated to ensure they stay within the vault
        directory (prevents path traversal attacks).

        Returns a summary dict with the campaign folder path and loaded files.
        """
        vault_path = self.resolve_path()
        # `name` arrives straight from CampaignCreate.name on POST
        # /api/campaign/load. Every other campaign-name path in the tree
        # sanitizes (campaign/vault.py, campaign/obsidian_sync.py); this one
        # did not, so "../../../../tmp/pwn" created that directory and dropped
        # vault files into it. The source paths below were already validated,
        # so the hole was the destination, not the content.
        campaign_dir = validate_contained_path(
            sanitize_filename(name), str(vault_path), allow_absolute=False
        )
        campaign_dir.mkdir(exist_ok=True)

        linked: List[str] = []
        for filepath in files:
            # Strip known vault prefixes to handle mismatched paths
            stripped = filepath
            for prefix in ("Dungeons_and_Dragons/", "Vaults/MyStuff/games/Dungeons_and_Dragons/", "~/Vaults/MyStuff/games/Dungeons_and_Dragons/"):
                if stripped.startswith(prefix):
                    stripped = stripped[len(prefix):]
                    break

            # Validate that the resolved path stays within the vault
            try:
                src = validate_contained_path(stripped, str(vault_path))
            except ValueError as e:
                logger.warning(f"Rejected unsafe file path: {filepath} — {e}")
                continue

            if not src.exists():
                logger.warning(f"Source file not found: {filepath} (tried {src})")
                continue

            # Never write over what is there: it may be a link to another original, or a note the GM wrote.
            src_bytes = await asyncio.to_thread(src.read_bytes)
            dest, n = campaign_dir / src.name, 2
            while os.path.lexists(dest) and not (
                dest.exists() and (dest.samefile(src) or dest.read_bytes() == src_bytes)
            ):
                dest, n = campaign_dir / f"{src.stem} {n}{src.suffix}", n + 1
            if not dest.exists():
                try:
                    dest.symlink_to(src.resolve())
                    logger.info(f"Linked {dest.name} → {src.resolve()}")
                except OSError:
                    # Symlinks not supported – copy as fallback
                    await asyncio.to_thread(dest.write_bytes, src_bytes)
                    logger.info(f"Copied {dest.name} into campaign folder")

            linked.append(dest.name)
            # Also read into in-memory cache
            content = await asyncio.to_thread(dest.read_text, encoding="utf-8")
            self._data[dest.name] = content

        return {"status": "ok", "name": name, "folder": str(campaign_dir), "linked_files": linked}

    async def save_campaign(self, name: str, data: Dict[str, str]) -> bool:
        """Save a campaign configuration."""
        campaigns_dir = Path(__file__).parent.parent / "campaigns"
        campaigns_dir.mkdir(exist_ok=True)

        campaign_file = validate_contained_path(
            f"{sanitize_filename(name)}.json", str(campaigns_dir), allow_absolute=False
        )
        await asyncio.to_thread(
            campaign_file.write_text, json.dumps(data, indent=2), encoding="utf-8"
        )
        logger.info(f"Saved campaign: {name}")
        return True
