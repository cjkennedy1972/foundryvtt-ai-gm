"""Focused tests for genuine session resume (no replayed opening/prologue),
shared-world prologue isolation, deleted/recreated campaign cleanup, combat mode
safety on resume, and configured world-clock session-end time policy."""

import asyncio
import json
import re
from types import SimpleNamespace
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
from npc import persistence as npc_persistence
from npc.goals import Goal
from npc.registry import NPCRegistry
from persistence.db import Database
from state.models import GameMode
from state.tracker import GameStateTracker
from world.settlement import Building, Settlement, SettlementNPC
from worldclock.agent import WorldClockAgent

CAMPAIGN = "Dragonlance: Shadow of the Dragon Queen"
OTHER_CAMPAIGN = "Curse of Strahd"


class _FakeFoundry:
    """Minimal Foundry client supporting multiple journals in a shared world."""

    def __init__(self, prologue_shown: bool = False, extra_journals: dict | None = None):
        self.is_connected = True
        self._ai_name = "AI GM"
        self.prologue_uuid = "JournalEntry.krynn-prologue"
        self.journals: dict[str, dict] = {
            self.prologue_uuid: {
                "uuid": self.prologue_uuid,
                "title": "Prologue — Krynn",
                "vessel": "chronicle",
                "shown": prologue_shown,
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
        if extra_journals:
            for uuid, entry in extra_journals.items():
                self.journals[uuid] = dict(entry)
        self.js_calls: list[str] = []

    @property
    def prologue_shown(self) -> bool:
        return bool(self.journals[self.prologue_uuid]["shown"])

    @prologue_shown.setter
    def prologue_shown(self, value: bool) -> None:
        self.journals[self.prologue_uuid]["shown"] = bool(value)

    async def execute_js(self, code: str, _timeout=None):
        self.js_calls.append(code)
        if "game.world?.title" in code:
            return {"result": {"title": "krynn", "id": "krynn-world"}}
        if "togglePause" in code:
            return {"result": True}
        if "flags.ai-gm.shown" in code:
            m = re.search(r'fromUuid\("([^"]+)"\)', code)
            target_uuid = m.group(1) if m else self.prologue_uuid
            if target_uuid not in self.journals:
                return {"result": False}
            self.journals[target_uuid]["shown"] = '": true' in code
            return {"result": True}
        if "j.flags?.[\"ai-gm\"]?.prologue" in code:
            include_shown = '!j.flags?.["ai-gm"]?.shown' not in code
            m = re.search(r"const target = (null|\"[^\"]+\");", code)
            target_uuid = json.loads(m.group(1)) if m and m.group(1) != "null" else None
            if target_uuid:
                entry = self.journals.get(target_uuid)
                if not entry:
                    return {"result": None}
                if entry.get("shown") and not include_shown:
                    return {"result": None}
                return {"result": dict(entry)}
            for entry in self.journals.values():
                if not entry.get("shown") or include_shown:
                    return {"result": dict(entry)}
            return {"result": None}
        if "canvas?.scene" in code:
            return {"result": {"name": "Vogler", "bg": "maps/vogler.webp", "arrival": False}}
        if "game.scenes.map" in code:
            return {"result": [{"name": "Vogler", "active": True}]}
        return {"result": None}

    async def get_actors(self):
        return []

    async def get_scene_tokens(self):
        return []

    async def get_active_modules_info(self):
        return {"modules": []}

    async def get_player_actor_mapping(self):
        return {"actor_names": {}}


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
    listener._combat_loop = None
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


def test_resume_after_session_end_with_recap_does_not_replay_opening_or_do_global_prologue_writes():
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        other_uuid = "JournalEntry.strahd-prologue"
        foundry = _FakeFoundry(
            prologue_shown=False,
            extra_journals={
                other_uuid: {
                    "uuid": other_uuid,
                    "title": "Prologue — Barovia",
                    "vessel": "tome",
                    "shown": False,
                    "frame_narrative": "Mists gather...",
                    "pages": [{"name": "Mists", "type": "text", "content": "<p>Mists.</p>", "index": 0}],
                }
            },
        )
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            # Session 1 fresh start: opening fires and no global prologue write happens.
            r1 = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": False})
            assert r1.status_code == 200
            s1 = r1.json()["session_id"]
            assert s1
            listener._process_proactive_action.assert_called_once_with(reason="session_start")
            spawn.assert_called_once_with("proactive-coro")
            assert foundry.prologue_shown is False
            assert foundry.journals[other_uuid]["shown"] is False

            # Simulate play + saved recap, and suppose player interrupted prologue so shown stayed False.
            asyncio.run(db.save_conversation(s1, CAMPAIGN, "user", "We head toward Vogler."))
            asyncio.run(db.add_memory_node(CAMPAIGN, s1, 2, 1, 1, "The party arrived at Vogler.", ["Vogler"]))
            asyncio.run(state.state_tracker.set_mode(GameMode.SOCIAL))

            # End session 1: closes active session WITHOUT doing global Foundry journal writes.
            r_end = client.post("/api/session/end", json={"reason": "break"})
            assert r_end.status_code == 200
            assert r_end.json()["status"] == "ended"
            assert asyncio.run(db.get_active_session()) is None
            assert not any("flags.ai-gm.shown" in js for js in foundry.js_calls)
            assert foundry.journals[other_uuid]["shown"] is False

            listener._process_proactive_action.reset_mock()
            spawn.reset_mock()

            # Genuine resume seconds later with continue_from_last=True.
            r2 = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r2.status_code == 200
            body2 = r2.json()
            assert body2["status"] == "started"
            assert body2["session_id"] != s1
            # Must NOT replay session_start opening or mutate any journal flags globally.
            listener._process_proactive_action.assert_not_called()
            spawn.assert_not_called()
            assert not any("flags.ai-gm.shown" in js for js in foundry.js_calls)
            assert foundry.journals[other_uuid]["shown"] is False
            # Saved non-combat mode is preserved on genuine resume.
            assert state.state_tracker.state.mode == GameMode.SOCIAL
            listener.prepare_session.assert_awaited_with(body2["session_id"], CAMPAIGN)
            listener.sync_active_scene.assert_awaited()
    finally:
        asyncio.run(db.close())


def test_session_two_with_continue_false_skips_prologue_without_global_writes():
    """Explicit new session (continue_from_last=False) on a played campaign runs
    returning-table recap without replaying an unshown prologue or mutating Foundry."""
    async def run():
        db = Database(":memory:")
        await db.init()
        try:
            foundry = _FakeFoundry(prologue_shown=False)
            llm = MagicMock()
            llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": "Welcome back."}]})
            dispatcher = MagicMock()
            dispatcher.execute_batch = AsyncMock(return_value=[{"type": "narrate", "success": True}])
            tracker = GameStateTracker(db)
            await tracker.load()
            await tracker.set_campaign(CAMPAIGN)

            # Prior session played and closed, while prologue flag remained False.
            await db.create_session("s1", CAMPAIGN)
            await db.save_conversation("s1", CAMPAIGN, "user", "We investigate the tower.")
            await db.add_memory_node(CAMPAIGN, "s1", 2, 1, 1, "Investigated the tower.", ["Tower"])
            await db.close_session("s1")
            await db.create_session("s2", CAMPAIGN)

            sink = SimpleNamespace(narration=AsyncMock())
            listener = ChatListener(
                foundry=foundry,
                llm=llm,
                dispatcher=dispatcher,
                state_tracker=tracker,
                db=db,
                narrative_sink=sink,
            )
            listener._turn_context = AsyncMock(return_value="")
            listener._record_actions = AsyncMock()
            listener._record_exchange = AsyncMock()
            listener._record_action_resolved_events = AsyncMock()

            await listener._run_proactive_action("session_start")

            # Returning-table prompt ran, prologue was NOT loaded/presented/mutated.
            prompt = llm.generate.await_args.kwargs["user_message"]
            assert "RETURNING table" in prompt
            assert "This is Krynn" not in prompt
            assert foundry.prologue_shown is False
            assert not any("flags.ai-gm.shown" in js for js in foundry.js_calls)
            sink.narration.assert_not_awaited()
        finally:
            await db.close()

    asyncio.run(run())


def test_continue_active_without_any_play_does_not_seal_prologue_and_keeps_first_intro():
    """Continuing an active session that has zero recorded play must NOT seal the prologue."""
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db, recap_text="")
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            # Start session 1, but no player turns or memory are recorded yet.
            r1 = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": False})
            assert r1.status_code == 200
            s1 = r1.json()["session_id"]
            assert foundry.prologue_shown is False

            # Continuing the still-active unplayed session must NOT seal the prologue.
            r_cont = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r_cont.status_code == 200
            assert r_cont.json()["session_id"] == s1
            assert spawn.call_count == 2
            listener._combat_loop = SimpleNamespace(is_running=True)
            during_fight = client.post("/api/campaign/start", json={
                "campaign_name": CAMPAIGN, "continue_from_last": True})
            assert during_fight.json()["session_id"] == s1
            assert spawn.call_count == 2
            listener._combat_loop = None
            assert foundry.prologue_shown is False
            assert not any("flags.ai-gm.shown" in js for js in foundry.js_calls)

            # Ending the unplayed session and starting again still keeps the first unplayed intro.
            r_end = client.post("/api/session/end", json={"reason": "false start"})
            assert r_end.status_code == 200
            assert foundry.prologue_shown is False

            listener._process_proactive_action.reset_mock()
            spawn.reset_mock()
            r_retry = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r_retry.status_code == 200
            assert foundry.prologue_shown is False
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


def test_deleted_and_recreated_campaign_same_name_clears_db_history_and_keeps_fresh_prologue():
    """Deleting a played campaign and recreating one with the same name must not
    retain old DB history or suppress the recreated campaign's fresh intro/prologue."""
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=False)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        # Play a session in the original campaign.
        asyncio.run(db.create_session("old-s1", CAMPAIGN))
        asyncio.run(db.save_conversation("old-s1", CAMPAIGN, "user", "Old campaign play."))
        asyncio.run(db.add_memory_node(CAMPAIGN, "old-s1", 2, 1, 1, "Old recap.", ["Old"]))
        asyncio.run(state.state_tracker.set_campaign(CAMPAIGN))
        asyncio.run(state.state_tracker.set_mode(GameMode.SOCIAL))
        assert asyncio.run(prologue.campaign_has_prior_play(db, CAMPAIGN)) is True

        # Delete the campaign via API.
        with patch("campaign.obsidian_sync.delete_campaign", AsyncMock(return_value=True)):
            r_del = client.post("/api/campaign/delete", json={"name": CAMPAIGN})
        assert r_del.status_code == 200 and r_del.json() == {"status": "deleted"}
        assert asyncio.run(prologue.campaign_has_prior_play(db, CAMPAIGN)) is False
        assert asyncio.run(db.get_active_session()) is None
        assert state.state_tracker.state.campaign == ""

        # Recreate a brand-new campaign with the SAME name and start it.
        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn") as spawn:

            r_start = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r_start.status_code == 200
            assert r_start.json()["status"] == "started"
            assert foundry.prologue_shown is False
            assert state.state_tracker.state.mode == GameMode.EXPLORATION
            listener._process_proactive_action.assert_called_once_with(reason="session_start")
            spawn.assert_called_once_with("proactive-coro")
    finally:
        asyncio.run(db.close())


def test_shared_world_mark_prologue_shown_requires_uuid_and_isolates_campaigns():
    """mark_prologue_shown must never scan a shared world and seal another campaign's prologue."""
    async def run():
        other_uuid = "JournalEntry.strahd-prologue"
        foundry = _FakeFoundry(
            prologue_shown=True,  # Campaign A already played its prologue
            extra_journals={
                other_uuid: {
                    "uuid": other_uuid,
                    "title": "Prologue — Barovia",
                    "vessel": "tome",
                    "shown": False,  # Campaign B's prologue is unshown!
                    "frame_narrative": "Mists...",
                    "pages": [],
                }
            },
        )

        # Calling without an explicit journal_uuid is a safe no-op with zero JS calls.
        assert await prologue.mark_prologue_shown(None, other_uuid) is False
        assert await prologue.mark_prologue_shown(foundry) is False
        assert await prologue.mark_prologue_shown(foundry, "") is False
        assert foundry.js_calls == []
        assert foundry.journals[other_uuid]["shown"] is False

        # Targeting Campaign A's already-shown UUID does not touch Campaign B.
        assert await prologue.mark_prologue_shown(foundry, foundry.prologue_uuid) is False
        assert foundry.journals[other_uuid]["shown"] is False

        # Targeting Campaign B's exact UUID seals ONLY Campaign B, then becomes a no-op.
        assert await prologue.mark_prologue_shown(foundry, other_uuid) is True
        assert foundry.journals[other_uuid]["shown"] is True
        assert await prologue.mark_prologue_shown(foundry, other_uuid) is False

        # Campaign-specific target resolution isolates campaigns in a shared world.
        loader_with_uuid = SimpleNamespace(_campaign_data={"prologue": {"_deployed_uuid": other_uuid}})
        assert prologue.resolve_campaign_prologue_target(loader_with_uuid) == (True, other_uuid)
        loader_without_prologue = SimpleNamespace(_campaign_data={"campaign": {"name": "NoPrologue"}, "scenes": []})
        assert prologue.resolve_campaign_prologue_target(loader_without_prologue) == (False, None)
        assert prologue.resolve_campaign_prologue_target(None) == (True, None)

    asyncio.run(run())


def test_gm_end_session_then_gm_start_session_skips_opening_after_play_but_keeps_first_intro(tmp_path, monkeypatch):
    """/gm start session opens on first unplayed campaign, but after recorded play
    /gm end session -> /gm start session must not replay the opening."""
    monkeypatch.setattr(settings, "world_clock_session_end_advance_seconds", 0)

    async def run():
        db = Database(str(tmp_path / "gm_cmd.db"))
        await db.init()
        try:
            foundry = _FakeFoundry(prologue_shown=False)
            tracker = GameStateTracker(db)
            await tracker.load()
            sink = SimpleNamespace(narration=AsyncMock())

            listener = ChatListener(
                foundry=foundry,
                llm=MagicMock(),
                dispatcher=MagicMock(),
                state_tracker=tracker,
                db=db,
                narrative_sink=sink,
            )
            listener._export_session_recap = AsyncMock()
            listener._export_public_session_recap = AsyncMock()
            listener._generate_and_store_canon_proposals = AsyncMock()
            listener.sync_active_scene = AsyncMock()
            listener._narrate_pending_downtime = AsyncMock()
            listener._process_proactive_action = AsyncMock()

            loader = listener._campaign_loader = SimpleNamespace(
                current_campaign_name=OTHER_CAMPAIGN, load=AsyncMock(), reload=AsyncMock(),
                register_vault_npcs=MagicMock())
            listener._npc_registry = MagicMock()
            loop = listener._combat_loop = SimpleNamespace(is_running=True, stop=AsyncMock())
            # 1. Brand-new unplayed campaign: /gm start session opens with session_start.
            await listener._cmd_start_session(CAMPAIGN)
            loop.stop.assert_awaited_once()
            loader.load.assert_awaited_once_with(CAMPAIGN)
            listener.llm.reset_campaign_state.assert_called_once()
            listener.llm.invalidate_system_prompt.assert_called_once()
            listener._npc_registry.clear.assert_called_once()
            loader.register_vault_npcs.assert_called_once_with(listener._npc_registry)
            loader.current_campaign_name = CAMPAIGN
            s1 = await db.get_active_session()
            assert s1 is not None
            listener._process_proactive_action.assert_awaited_once_with(reason="session_start")

            # 2. Record play, end via /gm end session, then start again via /gm start session.
            await db.save_conversation(s1, CAMPAIGN, "user", "We cross the bridge into Vogler.")
            pending = listener._input_batch_task = asyncio.create_task(asyncio.sleep(60))
            await listener._handle_gm_command("GM", "/gm end session")
            assert pending.cancelled()
            assert await db.get_active_session() is None
            assert loop.stop.await_count == 2
            loop.is_running = False

            listener._process_proactive_action.reset_mock()
            await listener._cmd_start_session(CAMPAIGN)
            loader.reload.assert_awaited_once()
            s2 = await db.get_active_session()
            assert s2 is not None and s2 != s1
            # Must NOT replay opening after recorded play.
            listener._process_proactive_action.assert_not_awaited()
        finally:
            await db.close()

    asyncio.run(run())


def test_resume_avoids_restoring_combat_without_running_combat_loop():
    """Resuming a campaign whose saved mode was COMBAT must reset to EXPLORATION
    when no combat loop is running, while keeping live combat when a loop IS running."""
    db = Database(":memory:")
    asyncio.run(db.init())
    try:
        foundry = _FakeFoundry(prologue_shown=True)
        listener = _make_listener_stub(db)
        state = _build_state(db, foundry, listener)
        asyncio.run(state.state_tracker.load())
        client = _make_app(state)

        # Simulate a campaign that ended/crashed in COMBAT with prior play.
        asyncio.run(db.create_session("s1", CAMPAIGN))
        asyncio.run(db.save_conversation("s1", CAMPAIGN, "user", "I swing my sword!"))
        asyncio.run(state.state_tracker.set_campaign(CAMPAIGN))
        asyncio.run(state.state_tracker.set_combat_mode(in_combat=True, turn_order=["pc1", "orc1"]))
        asyncio.run(db.close_session("s1"))

        with patch.object(campaign_routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch("campaign.obsidian_sync.get_campaign_world", return_value={"world_name": "krynn", "world_id": "krynn-world"}), \
             patch("campaign.obsidian_sync.link_world_to_campaign"), \
             patch.object(campaign_routes, "broadcast_state_update", AsyncMock()), \
             patch.object(campaign_routes, "spawn"):

            # Resume via API with no running combat loop -> must NOT stay in COMBAT.
            r = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r.status_code == 200
            assert state.state_tracker.state.mode == GameMode.EXPLORATION
            assert state.state_tracker.state.combat.in_combat is False
            assert state.state_tracker.state.combat.turn_order == []

            # Continuing active session WITH a running combat loop preserves COMBAT.
            asyncio.run(state.state_tracker.set_combat_mode(in_combat=True, turn_order=["pc1", "orc1"]))
            listener._combat_loop = SimpleNamespace(is_running=True)
            r_live = client.post("/api/campaign/start", json={"campaign_name": CAMPAIGN, "continue_from_last": True})
            assert r_live.status_code == 200
            assert state.state_tracker.state.mode == GameMode.COMBAT
            assert state.state_tracker.state.combat.in_combat is True

            # A different campaign cannot inherit this loop or its initiative.
            loop = listener._combat_loop
            async def stop():
                loop.is_running = False

            loop.stop = AsyncMock(side_effect=stop)
            switched = client.post("/api/campaign/start", json={
                "campaign_name": OTHER_CAMPAIGN, "continue_from_last": True})
            assert switched.status_code == 200
            loop.stop.assert_awaited_once()
            assert state.state_tracker.state.campaign == OTHER_CAMPAIGN
            assert not state.state_tracker.state.combat.in_combat
    finally:
        asyncio.run(db.close())

    # Same guarantee on /gm start session after a combat crash.
    async def run_gm_start():
        db2 = Database(":memory:")
        await db2.init()
        try:
            tracker = GameStateTracker(db2)
            await tracker.load()
            await tracker.set_campaign(CAMPAIGN)
            await tracker.set_combat_mode(in_combat=True, turn_order=["pc1", "goblin1"])
            await db2.create_session("s1", CAMPAIGN)
            await db2.save_conversation("s1", CAMPAIGN, "user", "Initiative!")
            await db2.close_session("s1")

            listener2 = ChatListener(
                foundry=_FakeFoundry(prologue_shown=True),
                llm=MagicMock(),
                dispatcher=MagicMock(),
                state_tracker=tracker,
                db=db2,
                narrative_sink=SimpleNamespace(narration=AsyncMock()),
            )
            listener2.sync_active_scene = AsyncMock()
            listener2._narrate_pending_downtime = AsyncMock()
            listener2._process_proactive_action = AsyncMock()

            await listener2._cmd_start_session(CAMPAIGN)
            assert tracker.state.mode == GameMode.EXPLORATION
            assert tracker.state.combat.in_combat is False
            listener2._process_proactive_action.assert_not_awaited()
        finally:
            await db2.close()

    asyncio.run(run_gm_start())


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


def test_end_session_with_zero_time_policy_skips_clock_and_npc_time_advanced_goals(tmp_path, monkeypatch):
    """At zero duration, end_session must skip BOTH world_clock.advance and
    _maybe_trigger_npc_agents(TIME_ADVANCED), while still persisting NPCs."""
    monkeypatch.setattr(settings, "world_clock_session_end_advance_seconds", 0)

    async def run():
        db = Database(str(tmp_path / "zero_clock.db"))
        await db.init()
        try:
            await db.create_session("s1", campaign=CAMPAIGN)
            reg = NPCRegistry()
            reg.register_npc("n1", "Becklin", "Knight of Solamnia")
            reg.add_goal("n1", Goal(
                description="march to Vogler",
                trigger_conditions={"event_type": "time_advanced"},
            ))
            sink = MagicMock()
            sink.narration = AsyncMock()
            foundry = MagicMock()
            foundry.chat_message = AsyncMock()
            foundry.create_entity = AsyncMock(return_value={"uuid": "JournalEntry.recap"})
            llm = MagicMock()
            llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": "Should not fire."}]})
            dispatcher = MagicMock()
            dispatcher.execute_batch = AsyncMock()

            listener = ChatListener(
                foundry=foundry,
                llm=llm,
                dispatcher=dispatcher,
                state_tracker=MagicMock(),
                db=db,
                npc_registry=reg,
                narrative_sink=sink,
            )
            listener._export_session_recap = AsyncMock()
            listener._export_public_session_recap = AsyncMock()
            listener._generate_and_store_canon_proposals = AsyncMock()
            listener._world_clock.advance = AsyncMock(wraps=listener._world_clock.advance)
            listener._maybe_trigger_npc_agents = AsyncMock(wraps=listener._maybe_trigger_npc_agents)

            await listener.end_session("s1", CAMPAIGN)

            # Both calls skipped when duration == 0.
            listener._world_clock.advance.assert_not_awaited()
            listener._maybe_trigger_npc_agents.assert_not_awaited()
            assert reg.get_npc("n1").goals[0].status == "pending"
            llm.generate.assert_not_awaited()
            dispatcher.execute_batch.assert_not_awaited()
            assert await db.get_events_full(CAMPAIGN) == []
            for call in sink.narration.await_args_list:
                assert "While you were away" not in call.args[0]
            # NPC state is still persisted on session end.
            loaded = await npc_persistence.load(db, CAMPAIGN)
            assert loaded.get_npc("n1") is not None
        finally:
            await db.close()

    asyncio.run(run())


def test_prior_play_edge_cases_and_error_resilience():
    async def run():
        assert await campaign_routes._has_prior_play(None, CAMPAIGN) is False
        assert await campaign_routes._has_prior_play(object(), "") is False
        assert await campaign_routes._has_prior_play(object(), CAMPAIGN) is False
        broken_db = MagicMock()
        broken_db.get_campaign_sessions_in_order = AsyncMock(side_effect=RuntimeError("db hiccup"))
        broken_db.get_memory_nodes = AsyncMock(return_value=[{"id": 1, "level": 2}])
        assert await campaign_routes._has_prior_play(broken_db, CAMPAIGN) is True

    asyncio.run(run())


def test_undeployed_prologue_never_scans_shared_world():
    assert prologue.resolve_campaign_prologue_target(SimpleNamespace(_campaign_data={})) == (False, None)
    loader = SimpleNamespace(_campaign_data={"prologue": {"title": "Only Beta"}})
    assert prologue.resolve_campaign_prologue_target(loader) == (False, None)
    assert "Beats:" not in prologue.describe_prologue({"pages": [
        {"type": "text", "name": "Prologue", "content": " "}]})
    assert "Panel" in prologue.describe_prologue({"pages": [
        {"type": "text", "content": " "}]})
    client = SimpleNamespace(execute_js=AsyncMock(return_value={"result": None}))
    assert asyncio.run(prologue.load_prologue_entry(client, "JournalEntry.missing")) is None


@pytest.mark.asyncio
async def test_switch_campaign_save_failure_keeps_previous_state():
    tracker = GameStateTracker(AsyncMock())
    tracker.db.load_state.return_value = None
    tracker.state.campaign = CAMPAIGN
    with patch.object(tracker, "_save_current", side_effect=OSError):
        with pytest.raises(OSError):
            await tracker.set_campaign(OTHER_CAMPAIGN)
    assert tracker.state.campaign == CAMPAIGN


@pytest.mark.asyncio
async def test_delete_stops_only_matching_campaign():
    loop = SimpleNamespace(is_running=True, stop=AsyncMock())
    listener = SimpleNamespace(_running=True, pause=AsyncMock(), _combat_loop=loop)
    db = AsyncMock()
    db.get_active_session_info.return_value = {"campaign": CAMPAIGN}
    state = SimpleNamespace(chat_listener=listener, db=db, state_tracker=None)
    await campaign_routes._clear_campaign_db_state(state, OTHER_CAMPAIGN)
    listener.pause.assert_not_awaited()
    loop.stop.assert_not_awaited()
    await campaign_routes._clear_campaign_db_state(state, CAMPAIGN)
    listener.pause.assert_awaited_once()
    loop.stop.assert_awaited_once()
    db.delete_campaign_history.assert_awaited_with(CAMPAIGN)


@pytest.mark.asyncio
async def test_stale_combat_legacy_tracker():
    assert not campaign_routes._is_stale_combat_state(SimpleNamespace(state=None), None)
    tracker = SimpleNamespace(set_mode=AsyncMock())
    await campaign_routes._clear_stale_combat_state(tracker)
    tracker.set_mode.assert_awaited_once_with(GameMode.EXPLORATION)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [True, False])
async def test_switch_waits_for_combat_setup_or_aftermath(ending):
    from combat.session import settle_combat

    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())

    async def stop():
        if not ending:
            task.cancel()

    loop = SimpleNamespace(is_running=False, _task=task, stop=AsyncMock(side_effect=stop))
    switch = asyncio.create_task(settle_combat(loop))
    await asyncio.sleep(0)
    loop.stop.assert_awaited_once()
    if ending:
        assert not switch.done()
        gate.set()
    await asyncio.wait_for(switch, timeout=1)
    assert task.done()
    assert task.cancelled() is not ending
