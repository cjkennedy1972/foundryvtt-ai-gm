import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APITimeoutError

from vault.embeddings import OpenAIEmbeddings
from vault.indexer import SemanticIndexer


@pytest.mark.asyncio
async def test_slow_server_saves_partial_index_and_resumes(tmp_path):
    provider = OpenAIEmbeddings("unused")
    provider._client.embeddings.create = AsyncMock(
        side_effect=APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))
    )
    with pytest.raises(TimeoutError):
        await provider.embed(["a"])

    texts = ["a", "b", "c", "d"]
    provider.embed = AsyncMock(side_effect=[TimeoutError(), [[1., 0.], [0., 1.]],
                                           TimeoutError(), TimeoutError(), TimeoutError()])
    index = SemanticIndexer(provider, tmp_path)
    await index.replace_chunks(texts, texts)
    assert [call.args[0] for call in provider.embed.await_args_list] == [texts, ["a", "b"], ["c", "d"], ["c"], ["d"]]
    assert index.chunks == ["a", "b"]

    index = SemanticIndexer(provider, tmp_path)
    provider.embed = AsyncMock(return_value=[[1., 0.]])
    assert (await index.query("find", top_k=1))[0].text == "a"
    provider.embed = AsyncMock(return_value=[[1., 1.], [2., 1.]])
    await index.replace_chunks(texts, texts)
    provider.embed.assert_awaited_once_with(["c", "d"])
    assert SemanticIndexer(provider, tmp_path).chunks == texts


@pytest.mark.asyncio
async def test_index_bounds_cold_requests_and_preserves_duplicate_sources(tmp_path):
    provider = OpenAIEmbeddings("unused")
    provider.embed = AsyncMock(side_effect=lambda batch: [[1., 0.]] * len(batch))
    index = SemanticIndexer(provider, tmp_path)
    texts = list("abcdaefghi")
    sources = list("1234567890")
    await index.replace_chunks(texts, sources)
    assert [call.args[0] for call in provider.embed.await_args_list] == [list("abcdefgh"), ["i"]]
    assert index.chunks == texts
    assert [m["source"] for m in index.metadata] == sources


@pytest.mark.asyncio
async def test_stalled_request_splits_then_recovers_through_cache(tmp_path):
    from vault.embeddings import CachedEmbeddings

    calls = []

    async def slow_once(batch):
        calls.append(len(batch))
        if len(calls) == 1:
            await asyncio.Event().wait()
        return [[1., 0.]] * len(batch)

    provider = OpenAIEmbeddings("unused")
    provider.embed = slow_once
    provider.index_timeout_seconds = 0.1
    index = SemanticIndexer(CachedEmbeddings(provider, tmp_path / "cache"), tmp_path)
    texts = list("abcdefghijklmnopqrstuvwx")
    async with asyncio.timeout(3):
        await index.replace_chunks(texts, texts)
    assert calls == [8, 4, 4, 4, 4, 8]
    assert index.chunks == texts


@pytest.mark.asyncio
async def test_slow_host_gets_four_successes_between_probes(tmp_path):
    calls = []

    async def limited(batch):
        calls.append(len(batch))
        if len(batch) > 4:
            raise TimeoutError
        return [[1., 0.]] * len(batch)

    provider = OpenAIEmbeddings("unused")
    provider.embed = limited
    index = SemanticIndexer(provider, tmp_path)
    texts = [str(i) for i in range(32)]
    await index.replace_chunks(texts, texts)
    assert calls == [8, 4, 4, 4, 4] * 2
    assert index.chunks == texts
