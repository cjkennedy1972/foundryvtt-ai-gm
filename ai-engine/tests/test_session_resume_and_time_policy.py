"""Focused tests for genuine session resume (no replayed opening/prologue)
and configured world-clock session-end time policy."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.deps import ApiError, AppState, ErrorResponse, get_app_state
from api.routes import campaign as campaign_routes
from campaign import prologue
from config import Settings, settings
from events.store import EventStore
from foundry.chat_listener import ChatListener
from npc.goals import Goal
from npc.registry import NPCRegistry
from persistence.db import Database
from state.models import GameMode
from state.tracker import GameStateTracker
from world.settlement import Building, Settlement, SettlementNPC
from worldclock.agent import WorldClockAgent

CAMPAIGN = "Dragonlance: Shadow of the Dragon Queen"


class _FakeFoundry:
    """Minimal Foundry client tracking world info and prologue shown flag."""

    def __init__(self, prologue_shown: bool = False):
        self.is_connected = True
        self.prologue_shown = prologue_shown
        self.prologue_uuid = "JournalEntry.krynn-prologue"
        self.js_calls: list[str] = []

    async def execute_js(self, code: str, _timeout=None):
        self.js_calls.append(code)
        if "game.world?.title" in code:
            return {"result": {"title": "krynn", "id": "krynn-world"}}
        if "togglePause" in code:
            return {"result": True}
        if 'flags.ai-gm.shown": true' in code:
            self.prologue_shown = True
            return {"result": True}
        if 'flags.ai-gm.shown": false' in code:
            self.prologue_shown = False
            return {"result": True}
        if "j.flags?.[\"ai-gm\"]?.prologue" in code:
            include_shown = '!j.flags?.["ai-gm"]?.shown' not in code
            if self.prologue_shown and not include_shown:
                return {"result": None}
            return {
                "result": {
                    "uuid": self.prologue_uuid,
                    "title": "Prologue — Krynn",
                    "vessel": "chronicle",
                    "shown": self.prologue_shown,
                    "frame_narrative": "This is Krynn...",
                    "pages": [
                        {
                            "name": "Age of Despair",
                            "type": "text",
                            "content": "<p>This is Krynn, and the continent of Ansalon.</p>",
                            "index": 0,
                        }
                    ],
                }
            }
        return {"result": None}


def _make_app(state: AppState) -> TestClient:
    app = FastAPI()
    app.include_router(campaign_routes.router)
    app.dependency_overrides[get_app_state] = lambda: state

    @app.exception_handler(ApiError)
    async def _handle_api_error(request, exc: ApiError):
        return JSONResponse(
            status_code=exc.status,
            content=ErrorResponse(status="error", error=exc.error, code=exc.code).model_dump(),
        )

    return TestClient(app, raise_server_exceptions=False)


def _make_listener_stub(db: Database, recap_text: str = "The party survived the road to Vogler."):
    listener = MagicMock()
    listener._running = False
    listener.preparing_session = False
    listener.pause = AsyncMock(side_effect=lambda: setattr(listener, "_running", False))
    listener.start = AsyncMock(side_effect=lambda: setattr(listener, "_running", True))
    listener._update_player_actors = AsyncMock()
    listener.prepare_session = AsyncMock()
    listener.sync_active_scene = AsyncMock()
    listener._reset_idle_timer = MagicMock()
    listener.reset_ai_speakers = MagicMock()
    listener._process_proactive_action = MagicMock(return_value="proactive-coro")

    async def _end_session(session_id: str, campaign_name: str) -> str:
        await db.close_session(session_id)
        return recap_text

    listener.end_session = AsyncMock(side_effect=_end_session)
    return listener


def _build_state(db: Database, foundry: _FakeFoundry, listener):
    state = AppState()
    state.db = db
    state.foundry_client = foundry
    state.state_tracker = GameStateTracker(db)
    state.campaign_loader = MagicMock()
    state.campaign_loader.load = AsyncMock()
    state.campaign_loader.register_vault_npcs = MagicMock()
    state.npc_registry = MagicMock()
    state.llm_manager = MagicMock()
    state.chat_listener = listener
    return state


def test_resume_after_session_end_with_recap_does_not_replay_opening_or_prologue():
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            # Session 1 fresh start: opening fires and prologue stays unshown until playback finishes.
            r1 = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": False})
            assert r1.status_code == 200
            s1 = r1.json()["session_id"]
            assert s1
            listener._process_proactive_action.assert_called_once_with(reason="session_start")
            spawn.assert_called_once_with("proactive-coro")
            assert foundry.prologue_shown is False

            # Simulate play + saved recap, and suppose player interrupted prologue so shown stayed False.
            asyncio.run(db.save_conversation(s1, CAMPAIGN, "user", "We head toward Vogler."))
            asyncio.run(db.add_memory_node(CAMPAIGN, s1, 2, 1, 1, "The party arrived at Vogler.", ["Vogler"]))
            asyncio.run(state.state_tracker.set_mode(GameMode.SOCIAL))

            # End session 1: seals unshown prologue and closes active session.
            r_end = client.post("/api/session/end", json={"reason": "break"})
            assert r_end.status_code == 200
            assert r_end.json()["status"] == "ended"
            assert foundry.prologue_shown is True
            assert asyncio.run(db.get_active_session()) is None

            # Reset prologue_shown to False to prove /api/campaign/start also guards on its own
            # (e.g. if session 1 ended via /gm end session or engine crash).
            foundry.prologue_shown = False
            listener._process_proactive_action.reset_mock()
            spawn.reset_mock()

            # Genuine resume seconds later in the same engine with continue_from_last=True.
            r2 = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r2.status_code == 200
            body2 = r2.json()
            assert body2["status"] == "started"
            assert body2["session_id"] != s1
            # Must NOT replay session_start opening or leave prologue unshown.
            listener._process_proactive_action.assert_not_called()
            spawn.assert_not_called()
            assert foundry.prologue_shown is True
            # Saved non-exploration mode is preserved on genuine resume.
            assert state.state_tracker.state.mode == GameMode.SOCIAL
            listener.prepare_session.assert_awaited_with(body2["session_id"], CAMPAIGN)
            listener.sync_active_scene.assert_awaited()
    finally:
        asyncio.run(db.close())


def test_session_two_with_continue_false_seals_prologue_before_opening():
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        # Prior session played and closed, but prologue flag was still False.
        asyncio.run(db.create_session("s1", CAMPAIGN))
        asyncio.run(db.save_conversation("s1", CAMPAIGN, "user", "We investigate the tower."))
        asyncio.run(db.add_memory_node(CAMPAIGN, "s1", 2, 1, 1, "Investigated the tower.", ["Tower"]))
        asyncio.run(db.close_session("s1"))

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            resp = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": False})
            assert resp.status_code == 200
            assert resp.json()["status"] == "started"
            # Explicit new session still triggers returning-table session_start,
            # but prologue is marked shown first so "This is Krynn..." cannot replay.
            assert foundry.prologue_shown is True
            listener._process_proactive_action.assert_called_once_with(reason="session_start")
            spawn.assert_called_once_with("proactive-coro")
    finally:
        asyncio.run(db.close())


def test_continue_from_last_without_prior_play_still_opens_first_session():
    """An abandoned/empty session_info row (no conversations, no memory) is not a genuine resume."""
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        # Simulate a failed startup that created and closed an empty session_info row.
        asyncio.run(db.create_session("empty-s0", CAMPAIGN))
        asyncio.run(db.close_session("empty-s0"))

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            resp = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert resp.status_code == 200
            assert resp.json()["status"] == "started"
            assert foundry.prologue_shown is False
            listener._process_proactive_action.assert_called_once_with(reason="session_start")
            spawn.assert_called_once_with("proactive-coro")
    finally:
        asyncio.run(db.close())


def test_mark_prologue_shown_handles_unshown_already_shown_and_missing():
    async def run():
        assert await prologue.mark_prologue_shown(None) is False

        foundry = _FakeFoundry(prologue_shown=False)
        assert await prologue.mark_prologue_shown(foundry) is True
        assert foundry.prologue_shown is True
        # Already shown -> no-op.
        assert await prologue.mark_prologue_shown(foundry) is False

        no_uuid = MagicMock()
        no_uuid.execute_js = AsyncMock(return_value={"result": {"title": "not-a-prologue"}})
        assert await prologue.mark_prologue_shown(no_uuid) is False

    asyncio.run(run())


def test_world_clock_time_policy_defaults_validation_and_zero_noop():
    assert Settings(model="test-model").world_clock_session_end_advance_seconds == 28800
    assert Settings(model="test-model", world_clock_session_end_advance_seconds=0).world_clock_session_end_advance_seconds == 0
    with pytest.raises(ValidationError):
        Settings(model="test-model", world_clock_session_end_advance_seconds=-1)

    async def run():
        db = Database(":memory:")
        await db.init()
        try:
            store = EventStore(db)
            reg = NPCRegistry()
            reg.register_npc("n1", "Becklin", "Knight of Solamnia")
            reg.add_goal("n1", Goal(
                description="march to Vogler",
                trigger_conditions={"event_type": "time_advanced"},
            ))
            town = Settlement("vogler", "Vogler", "Kalaman", 200, "fishing village")
            town.buildings["inn"] = Building("inn", "Brass Crab", "tavern")
            town.npcs["n1"] = SettlementNPC("n1", "Becklin", "knight", "inn", "stern", schedule={"dawn": "inn"})
            sink = MagicMock()
            sink.narration = AsyncMock()

            clock = WorldClockAgent(store, reg, settlements={"vogler": town}, narrative_sink=sink)

            # 0 and negative durations are complete no-ops (respects disabled time policy).
            assert await clock.advance("s1", CAMPAIGN, 0) == []
            assert await clock.advance("s1", CAMPAIGN, -120) == []
            assert reg.get_npc("n1").goals[0].status == "pending"
            assert await db.get_events_full(CAMPAIGN) == []
            sink.narration.assert_not_awaited()

            # Positive configured policy (e.g. default 28800s = 8 in-game hours) advances & narrates.
            activated = await clock.advance("s1", CAMPAIGN, 28800)
            assert activated == ["n1:march to Vogler"]
            assert reg.get_npc("n1").goals[0].status == "active"
            state = await store.replay(CAMPAIGN)
            assert state["world_time_elapsed_seconds"] == 28800
            sink.narration.assert_awaited_once()
            assert "While you were away, 28800 seconds passed" in sink.narration.await_args.args[0]
        finally:
            await db.close()

    asyncio.run(run())


def test_end_session_with_zero_time_policy_emits_no_away_narration(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "world_clock_session_end_advance_seconds", 0)

    async def run():
        db = Database(str(tmp_path / "zero_clock.db"))
        await db.init()
        try:
            await db.create_session("s1", campaign=CAMPAIGN)
            reg = NPCRegistry()
            reg.register_npc("n1", "Becklin", "Knight of Solamnia")
            sink = MagicMock()
            sink.narration = AsyncMock()
            foundry = MagicMock()
            foundry.chat_message = AsyncMock()
            foundry.create_entity = AsyncMock(return_value={"uuid": "JournalEntry.recap"})

            listener = ChatListener(
                foundry=foundry,
                llm=MagicMock(),
                dispatcher=MagicMock(),
                state_tracker=MagicMock(),
                db=db,
                npc_registry=reg,
                narrative_sink=sink,
            )
            listener._export_session_recap = AsyncMock()
            listener._export_public_session_recap = AsyncMock()
            listener._generate_and_store_canon_proposals = AsyncMock()

            await listener.end_session("s1", CAMPAIGN)

            assert await db.get_events_full(CAMPAIGN) == []
            for call in sink.narration.await_args_list:
                assert "While you were away" not in call.args[0]
        finally:
            await db.close()

    asyncio.run(run())


def test_prior_play_and_prologue_seal_errors_are_non_fatal():
    async def run():
        assert await campaign_routes._has_prior_play(None, CAMPAIGN) is False
        assert await campaign_routes._has_prior_play(object(), "") is False
        # Object without the DB methods and one whose query raises both safely return False.
        assert await campaign_routes._has_prior_play(object(), CAMPAIGN) is False
        broken_db = MagicMock()
        broken_db.get_campaign_sessions_in_order = AsyncMock(side_effect=RuntimeError("db hiccup"))
        broken_db.get_memory_nodes = AsyncMock(return_value=[{"id": 1, "level": 2}])
        assert await campaign_routes._has_prior_play(broken_db, CAMPAIGN) is True

    asyncio.run(run())

    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        asyncio.run(db.create_session("s1", CAMPAIGN))
        asyncio.run(db.save_conversation("s1", CAMPAIGN, "user", "We camp for the night."))
        client = _make_app(state)

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch("campaign.prologue.mark_prologue_shown", AsyncMock(side_effect=RuntimeError("relay glitch"))):

            r_end = client.post("/api/session/end", json={"reason": "done"})
            assert r_end.status_code == 200 and r_end.json()["status"] == "ended"

            r_resume = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r_resume.status_code == 200 and r_resume.json()["status"] == "started"
    finally:
        asyncio.run(db.close())

