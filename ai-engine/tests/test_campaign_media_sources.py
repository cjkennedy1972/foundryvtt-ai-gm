import json
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from campaign import lore_lookup as ll, ltx_clip


def test_lore_parse_plain():
    assert ll.look_from_wikitext(
        "{{Infobox person|race=Elf|hair color=Silver|eye color=Blue\n}}\nShe has silver hair. A quiet figure waits."
    ).startswith("Elf, silver hair, blue eyes")
    assert ll.look_from_wikitext("A stone wall stands here.") is None


@pytest.mark.asyncio
async def test_canon_look_cache_exact_page_and_failures(tmp_path):
    cache = tmp_path / "cache.json"
    with (
        patch.object(ll, "CACHE_FILE", cache),
        patch.object(ll.settings, "lore_wiki_api", "https://wiki.test/api"),
        patch.object(ll.httpx, "AsyncClient") as factory,
    ):
        client = AsyncMock()
        factory.return_value.__aenter__.return_value = client
        client.get.side_effect = [
            MagicMock(json=lambda: {"query": {"search": [{"title": "Raistlin"}]}}),
            MagicMock(
                json=lambda: {
                    "parse": {
                        "wikitext": {"*": "{{Infobox|race=Human}}\nHe has golden eyes."}
                    }
                }
            ),
        ]
        assert "Raistlin" in await ll.canon_look("Raistlin (Majere)")
        assert (
            await ll.canon_look("RAISTLIN") == json.loads(cache.read_text())["raistlin"]
        )
        assert client.get.await_count == 2
        client.get.reset_mock(side_effect=True)
        client.get.return_value = MagicMock()
        client.get.return_value.json.return_value = {
            "query": {"search": [{"title": "Other"}]}
        }
        assert await ll.canon_look("OtherName") is None
        client.get.assert_awaited_once()
        assert json.loads(cache.read_text())["othername"] is None
        client.get.side_effect = RuntimeError("offline")
        assert await ll.canon_look("Crysania") is None
        assert "crysania" not in json.loads(cache.read_text())


@pytest.mark.asyncio
async def test_ltx_resume_failures_cache_and_install(tmp_path):
    client = AsyncMock()
    client.post.return_value = MagicMock(json=lambda: {"id": "job"})
    client.get.side_effect = [
        MagicMock(json=lambda: {"status": "processing"}),
        MagicMock(
            json=lambda: {
                "status": "completed",
                "result": {"video_url": "https://cdn.test/a"},
            }
        ),
        MagicMock(content=b"xxxxftypdata"),
    ]
    with patch.object(ltx_clip.asyncio, "sleep", new=AsyncMock()):
        clip = await ltx_clip.render(
            "Original scene", "key", client, tmp_path / "cache"
        )
    assert clip.exists()
    assert (
        await ltx_clip.render("Original scene", None, client, tmp_path / "cache")
        == clip
    )
    mod = tmp_path / "modules"
    mod.mkdir()
    target = ltx_clip.install(clip, mod, "krynn", "scene_1", "arrival")
    assert target.read_bytes() == clip.read_bytes()
    assert ltx_clip.install(clip, mod, "krynn", "scene_1", "arrival") == target


@pytest.mark.asyncio
async def test_preview_never_submits_and_install_needs_modules(
    tmp_path, monkeypatch, capsys
):
    argv = ["ltx", "--prompt", "Dawn", "--install", "test", "scene", "arrival"]
    monkeypatch.setattr("sys.argv", argv)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    with (
        patch.object(
            ltx_clip, "render", new_callable=AsyncMock, return_value=clip
        ) as render,
        patch.object(
            ltx_clip, "resolve_modules_path", side_effect=[None, tmp_path / "modules"]
        ),
        patch.object(ltx_clip.httpx, "AsyncClient"),
    ):
        await ltx_clip.main()
        render.assert_not_awaited()
        assert "Preview only" in capsys.readouterr().out
        argv.append("--render")
        with pytest.raises(RuntimeError, match="FOUNDRY_MODULES_PATH"):
            await ltx_clip.main()
        await ltx_clip.main()
        assert (
            tmp_path / "ai-gm-cinematic/test/scene/arrival.mp4"
        ).read_bytes() == b"clip"
        with pytest.raises(ValueError, match="Invalid"):
            ltx_clip.install(clip, tmp_path / "modules", "../bad", "scene", "arrival")


@pytest.mark.asyncio
async def test_render_resumes_one_paid_job_and_rejects_invalid_results(tmp_path):
    client = AsyncMock()
    client.post.return_value = MagicMock(json=lambda: {"id": "job"})

    async def submit(key="fixture"):
        return await ltx_clip.render("A river", key, client, tmp_path)

    with pytest.raises(ValueError, match="LTX_API_KEY"):
        await submit(None)
    client.get.return_value = MagicMock(json=lambda: {"status": "processing"})
    with (
        patch.object(ltx_clip.asyncio, "sleep", new_callable=AsyncMock),
        pytest.raises(TimeoutError),
    ):
        await submit()
    client.get.return_value = MagicMock(json=lambda: {"status": "failed"})
    with pytest.raises(RuntimeError, match="generation failed"):
        await submit()
    for url, reason in [
        ("http://example.test", "HTTPS"),
        ("https://example.test", "invalid MP4"),
    ]:
        client.get.side_effect = [
            MagicMock(
                json=lambda: {"status": "completed", "result": {"video_url": url}}
            ),
            MagicMock(content=b"not video"),
        ]
        with pytest.raises(ValueError, match=reason):
            await submit()
    client.post.assert_awaited_once()
    assert not list(tmp_path.glob("*.mp4"))


@pytest.mark.asyncio
async def test_corrupt_cache_and_read_only_storage_do_not_block_portraits(
    tmp_path, monkeypatch
):
    cache = tmp_path / "broken.json"
    cache.write_text("{")
    monkeypatch.setattr(ll, "CACHE_FILE", cache)
    monkeypatch.setattr(ll.settings, "lore_wiki_api", "https://wiki.test/api")
    with (
        patch.object(ll.httpx, "AsyncClient") as factory,
        patch("pathlib.Path.write_text", side_effect=PermissionError()),
    ):
        client = factory.return_value.__aenter__.return_value
        client.get = AsyncMock(
            return_value=MagicMock(json=lambda: {"query": {"search": []}})
        )
        assert await ll.canon_look("Unknown") is None
        client.get.assert_awaited_once()
        assert cache.read_text() == "{"
