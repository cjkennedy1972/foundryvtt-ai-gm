import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace

import httpx
import pytest

from actions.stage_actions import execute_show_image
from actions.schemas import NarrateAction
from campaign.ltx_clip import render, install
from foundry import handouts
from foundry.client import FoundryClient


def test_render_is_silent_cached_and_never_sends_auth_to_storage(tmp_path):
    requests = []

    def answer(req):
        import json
        requests.append(req)
        if req.method == "POST":
            assert json.loads(req.content)["generate_audio"] is False
            assert req.headers["Idempotency-Key"]
            return httpx.Response(202, json={"id": "1"})
        if req.url.host == "api.ltx.io":
            return httpx.Response(200, json={"status": "completed", "result": {"video_url": "https://cdn.test/x"}})
        assert "Authorization" not in req.headers
        return httpx.Response(200, content=b"0000ftypmp42")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            clip = await render("Temple", "test", client, tmp_path)
            assert await render("Temple", None, client, tmp_path) == clip
            assert len(requests) == 3
            path = install(clip, tmp_path / "modules", "world", "temple", "arrival")
            assert path.read_bytes() == clip.read_bytes()
            with pytest.raises(ValueError):
                install(clip, tmp_path / "modules", "../", "temple", "arrival")
    asyncio.run(run())


def test_only_public_narration_can_start_a_shot():
    with pytest.raises(ValueError):
        NarrateAction(text="Hello", cinematic="unknown")
    f = FoundryClient()
    f._send = AsyncMock()
    asyncio.run(f.chat_message("Hello", cinematic="dream", whisper=["user"]))
    assert "cinematic" not in f._send.await_args.kwargs
    asyncio.run(f.chat_message("Hello", cinematic="vision"))
    assert f._send.await_args.kwargs["cinematic"] == "vision"


def test_reviewed_handout_is_bound_to_page_index_and_world(monkeypatch):
    row = dict(j="entry", p="page", i=1, title="Kingfisher Festival", src="a.webp", group="Ready")
    monkeypatch.setattr(handouts, "catalog", lambda w: [row] if w == "krynn" else [])
    f = SimpleNamespace(execute_js=AsyncMock(return_value={"result": {"world": "krynn"}}))
    assert "Festival" in handouts.suggestions({"world":"krynn"}, "I enter the festival")
    assert not handouts.suggestions({"world":"another"}, "I enter the festival")
    for ref in (dict(src="a.webp"), dict(journal="entry", page="page", image_index=0)):
        assert not asyncio.run(execute_show_image(**ref, source="player_turn", foundry=f))["success"]
    f.execute_js.side_effect = [{"result": {"world": "krynn"}}, {"result": {"ok": True}}]
    assert asyncio.run(execute_show_image(journal="entry", page="page", image_index=1,
                                         source="model_turn", foundry=f))["success"]
    js = f.execute_js.await_args.args[0]
    assert "expected!==image" in js and "showTitle:false" in js and "a.webp" in js


def test_typed_search_reaches_exploration_once():
    from tests.test_chat_listener_review_cov2 import make
    ll = make()
    ll._running = True
    ll._is_player_message = AsyncMock(return_value=True)
    ll._pending_checks["user"] = "investigation (private DC 14)"
    ll._exploration = SimpleNamespace(searched=AsyncMock())
    ll._run_turn = AsyncMock()
    ll._reset_idle_timer = lambda: None
    speaker = {"token": "pc", "alias": "Aria"}
    asyncio.run(ll.handle_message({"author": {"id": "user"}, "speaker": speaker, "content": "18"}))
    ll._exploration.searched.assert_awaited_once_with(speaker, "inv", 18)
