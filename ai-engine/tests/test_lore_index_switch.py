"""Switching campaigns: the old lore is hidden at once, its vectors are reused
privately, and nothing stale is published, cached or saved afterwards."""

import asyncio
import json

import pytest

from context.loader import CampaignLoader
from vault.indexer import SemanticIndexer

pytestmark = pytest.mark.asyncio


class Provider:
    def __init__(self):
        self.embedded, self.gate, self.bad = [], None, ()
        self.swallow_cancel = False

    def get_dimension(self):
        return 2

    async def embed(self, texts):
        if self.gate:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                if not self.swallow_cancel:
                    raise
        self.embedded += texts
        return [None if any(b in t for b in self.bad) else [1.0, float(len(t))] for t in texts]


@pytest.fixture
def vault(tmp_path):
    for name in "AB":
        camp = tmp_path / "vault" / "Campaigns" / name
        camp.mkdir(parents=True)
        (camp / "Tavern.md").write_text(f"## Tavern\nsmoky {name}")
        (camp / "Inn.md").write_text("## Inn\nshared")
    return tmp_path / "vault"


def saved(idx):
    return json.loads((idx.index_path / "chunks.json").read_text())["chunks"]


A = ["## Inn\nshared", "## Tavern\nsmoky A"]
B = ["## Inn\nshared", "## Tavern\nsmoky B"]


async def _loaded(vault, tmp_path):
    p = Provider()
    idx = SemanticIndexer(p, index_path=str(tmp_path / "i"))
    loader = CampaignLoader(str(vault), semantic_indexer=idx)
    await loader.load("A")
    await loader._index_task
    assert idx.chunks == saved(idx) == A and loader.index_status == "ready"
    return p, idx, loader


async def test_switch_hides_old_lore_keeps_disk_and_reuses_vectors(vault, tmp_path):
    p, idx, loader = await _loaded(vault, tmp_path)
    await idx.query("smoky")
    p.embedded, p.gate = [], asyncio.Event()
    await loader.load("B")
    await asyncio.sleep(0)
    assert await idx.query("smoky") == []  # not even from the query cache
    assert saved(idx) == A and loader.index_status == "indexing"
    p.gate.set()
    await loader._index_task
    assert idx.chunks == saved(idx) == B
    assert p.embedded == ["## Tavern\nsmoky B"]  # "shared" was reused


async def test_lore_is_hidden_before_the_files_are_read(vault, tmp_path):
    _, idx, loader = await _loaded(vault, tmp_path)
    task = asyncio.create_task(loader.load("B"))
    await asyncio.sleep(0)
    assert idx.chunks == []
    await task
    await loader._index_task
    loader.vault_path = str(tmp_path / "gone")
    assert await loader.load("A") == {}
    assert idx.chunks == [] and saved(idx) == B and loader.index_status == "idle"


async def test_cancelled_run_that_swallows_the_cancel_cannot_publish(vault, tmp_path):
    p = Provider()
    p.gate, p.swallow_cancel = asyncio.Event(), True
    idx = SemanticIndexer(p, index_path=str(tmp_path / "i"))
    loader = CampaignLoader(str(vault), semantic_indexer=idx)
    await loader.load("A")
    await asyncio.sleep(0)
    first = loader._index_task
    await loader.load("B")
    await asyncio.wait({first})
    assert idx.chunks == [] and loader.index_status == "indexing"
    p.gate.set()
    await loader._index_task
    assert idx.chunks == saved(idx) == B and loader.index_status == "ready"


async def test_disowned_run_does_not_report_a_status(vault, tmp_path):
    p, _, loader = await _loaded(vault, tmp_path)
    p.gate, p.swallow_cancel = asyncio.Event(), True
    await loader.load("B")
    await asyncio.sleep(0)
    loader._cancel_indexing()
    await asyncio.wait({loader._index_task})
    assert loader.index_status == "idle" and loader._index_error is None


async def test_partial_then_total_embedding_failure(vault, tmp_path):
    p, idx, loader = await _loaded(vault, tmp_path)
    p.bad = ("smoky B",)
    await loader.load("B")
    await loader._index_task
    assert idx.chunks == ["## Inn\nshared"] and loader.index_status == "partial"
    p.bad = ()
    await loader.reload()  # the missing one is retried
    await loader._index_task
    assert idx.chunks == B and loader.index_status == "ready"

    (vault / "Campaigns" / "A" / "Inn.md").unlink()
    p.bad = ("smoky A",)
    await loader.load("A")
    await loader._index_task
    assert idx.chunks == [] and saved(idx) == B
    assert loader.index_status == "error" and loader._index_error == "NoEmbeddings"


async def test_query_overlapping_a_switch_returns_and_caches_nothing(vault, tmp_path):
    p, idx, _ = await _loaded(vault, tmp_path)
    search = idx._search_linear

    def switched_mid_search(*args):
        results = search(*args)
        idx.hide()
        return results

    idx.index, idx._search_linear = None, switched_mid_search
    assert await idx.query("smoky") == []
    assert idx.cache.stats()["size"] == 0


async def test_an_older_save_never_lands_on_a_newer_one(tmp_path):
    idx = SemanticIndexer(Provider(), index_path=str(tmp_path / "i"), cache_enabled=False)
    idx.hide()
    idx._save_index((["new"], [{}], [[1.0]]), revision=5)
    idx._save_index((["old"], [{}], [[1.0]]), revision=4)
    assert saved(idx) == ["new"]


async def test_overlapping_loads_and_reloads_keep_the_newest_campaign(vault, tmp_path):
    for start in ("load", "reload"):
        loader = CampaignLoader(str(vault), semantic_indexer=SemanticIndexer(
            Provider(), index_path=str(tmp_path / start)))
        if start == "reload":
            await loader.load("A")
        older = asyncio.create_task(loader.load("A") if start == "load" else loader.reload())
        await asyncio.sleep(0)
        await asyncio.gather(older, loader.load("B"))
        await loader._index_task
        assert loader.current_campaign_name == "B"
        if start == "load":
            assert loader._index_generation == 3  # A hid, B hid, B indexed; A never indexes
        assert loader._data["Tavern"] == "## Tavern\nsmoky B"
        assert loader._semantic_indexer.chunks == B
