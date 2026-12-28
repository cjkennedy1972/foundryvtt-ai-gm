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
    texts = list("abcdaef")
    sources = list("1234567")
    await index.replace_chunks(texts, sources)
    assert [call.args[0] for call in provider.embed.await_args_list] == [list("abcd"), list("ef")]
    assert index.chunks == texts
    assert [m["source"] for m in index.metadata] == sources
