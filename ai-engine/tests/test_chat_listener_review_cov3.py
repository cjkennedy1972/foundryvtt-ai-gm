"""Behavioural coverage for foundry/chat_listener.py, part 3: proactive
beats, session start, downtime commands, scene sync and small edge cases."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import foundry.chat_listener as cl
from config import settings
from foundry.chat_listener import ChatListener
from immersion.cinema import CinemaDirector


def make(**overrides):
    kwargs = dict(
        foundry=MagicMock(), llm=MagicMock(), dispatcher=MagicMock(),
        state_tracker=MagicMock(), db=MagicMock(),
    )
    kwargs.update(overrides)
    ll = ChatListener(**kwargs)
    ll.foundry._ai_name = "AI GM"
    ll.narrative_sink = SimpleNamespace(narration=AsyncMock())
    ll.db.get_active_session = AsyncMock(return_value="sess-1")
    ll.db.get_active_session_info = AsyncMock(return_value={"session_id": "sess-1", "campaign": "Camp"})
    ll.state_tracker.state.mode = "explore"
    ll.state_tracker.get_snapshot = MagicMock(return_value="SNAP")
    return ll


def said(ll):
    return [c.args[0] for c in ll.narrative_sink.narration.call_args_list]


run = asyncio.run


def test_cinema_of_returns_only_a_real_director():
    director = MagicMock(spec=CinemaDirector)
    assert cl._cinema_of(SimpleNamespace(cinema=director)) is director
    assert cl._cinema_of(SimpleNamespace(cinema="nope")) is None
    assert cl._cinema_of(SimpleNamespace()) is None


def test_flush_with_nothing_pending_runs_no_turn():
    ll = make()
    ll._run_turn = AsyncMock()
    run(ll._flush_input_batch(0))
    ll._run_turn.assert_not_awaited()


def test_stream_drops_an_identical_repeated_action_within_one_turn():
    ll = make()
    ll.llm._extract_json = None
    twice = '{"actions":[{"type":"narrate","text":"Boom"},{"type":"narrate","text":"Boom"}]}'

    async def gen(**kw):
        for ch in twice:
            yield ch

    ll.llm.generate_stream = gen
    ll._referee = MagicMock()
    ll._referee.adjudicate_batch = AsyncMock(side_effect=lambda a: [SimpleNamespace(action=x, approved=True, reason="") for x in a])
    ll.dispatcher.execute_batch = AsyncMock(return_value=[{"type": "narrate", "success": True}])
    ll._notify_llm_of_failures = AsyncMock(return_value=[])
    ll._place_referenced_combatants = AsyncMock()
    ll._handle_generated_npcs = AsyncMock()
    ll._update_immersion_state = AsyncMock()
    ll._record_action_resolved_events = AsyncMock()
    actions, _ = run(ll._process_player_input("go", "A", "S", "C"))
    assert len(actions) == 1 and ll.dispatcher.execute_batch.await_count == 1


def test_pause_hook_with_malformed_payload_is_swallowed():
    ll = make()
    ll._running = True
    run(ll._handle_hook_event({"hook": "pauseGame", "data": None}))
    assert ll._running is True


def test_npc_context_survives_registry_lookup_failure():
    registry = MagicMock()
    registry.get_npc_by_name = MagicMock(side_effect=RuntimeError("x"))
    ll = make(npc_registry=registry)
    ll.state_tracker.state.player_actors = {"Aria": "u1"}
    ll.state_tracker.state.current_scene = ""
    ll.state_tracker.get_encounter_context = MagicMock(return_value="")
    ll.foundry.get_actors = AsyncMock(return_value=[{"name": "Aria", "uuid": "A1", "hp": 1, "max_hp": 2}])
    ll.foundry.get_scene_tokens = AsyncMock(return_value=[])
    ll.foundry.get_scene_details = AsyncMock(return_value=None)
    blocks = run(ll._get_npc_context(""))
    assert any("Aria" in b.text for b in blocks)


def test_allies_named_with_a_quantity_are_still_not_dropped_on_the_battlefield():
    ll = make()
    ll.foundry.get_actors = AsyncMock(return_value=[{"name": "Guard"}])
    ll.foundry.get_scene_tokens = AsyncMock(return_value=[])
    ll.foundry.get_actor_dispositions = AsyncMock(return_value={"Guard": 1})
    ll.foundry.place_token = AsyncMock()
    ll.register_ai_speaker = AsyncMock()
    run(ll._place_referenced_combatants([{"type": "narrate", "text": "Two Guards watch from the wall."}]))
    ll.foundry.place_token.assert_not_awaited()


def test_idle_countdown_does_nothing_without_a_session_or_when_stopped():
    ll = make()
    ll._running = True
    ll.db.get_active_session = AsyncMock(return_value=None)
    ll._process_proactive_action = AsyncMock()
    run(ll._idle_countdown(0))
    ll._process_proactive_action.assert_not_awaited()
    ll.db.get_active_session = AsyncMock(return_value="s")
    ll._running = False
    run(ll._idle_countdown(0))
    ll._process_proactive_action.assert_not_awaited()


# ------------------------------------------------------------ scene sync

def test_sync_active_scene_pushes_scene_into_tracker_and_awareness():
    awareness = MagicMock()
    awareness.on_scene_change = AsyncMock()
    ll = make(scene_awareness=awareness)
    ll.state_tracker.set_scene = AsyncMock()
    ll.foundry._get_active_scene_name = AsyncMock(return_value="Crypt")
    run(ll.sync_active_scene())
    ll.state_tracker.set_scene.assert_awaited_once_with("Crypt")
    awareness.on_scene_change.assert_awaited_once_with("Crypt")
    ll.state_tracker.set_scene.reset_mock()
    ll.foundry._get_active_scene_name = AsyncMock(return_value="")
    run(ll.sync_active_scene())
    ll.state_tracker.set_scene.assert_not_awaited()
    ll.state_tracker = None
    run(ll.sync_active_scene())


# -------------------------------------------------------------- downtime

def test_downtime_command_usage_receipt_and_each_stop_reason(monkeypatch):
    ll = make()
    run(ll._cmd_resolve_downtime("no colon here"))
    assert said(ll)[-1].startswith("Usage: /gm downtime")

    ll._downtime = MagicMock()
    ll._downtime.resolve = AsyncMock(return_value={"resolved": True, "player": "Bob"})
    run(ll._cmd_resolve_downtime("Bob: forge a blade"))
    ll._downtime.resolve.assert_awaited_once_with("Camp", "Bob", " forge a blade")
    assert "Downtime recorded for **Bob**" in said(ll)[-1]

    expected = {
        "empty_action": "Usage: /gm downtime",
        "no_session": "'Camp' has no session history yet",
        "llm_error": "could not be resolved; nothing was recorded",
        "no_outcome": "produced nothing to narrate",
        "weird": "could not be resolved.",
    }
    for reason, text in expected.items():
        ll._downtime.resolve = AsyncMock(return_value={"resolved": False, "stopped_reason": reason})
        run(ll._cmd_resolve_downtime("Bob: x"))
        assert text in said(ll)[-1], reason

    ll.db.get_active_session_info = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "default_campaign", "Fallback")
    run(ll._cmd_resolve_downtime("Bob: x"))
    assert ll._downtime.resolve.await_args.args[0] == "Fallback"


def test_narrate_pending_downtime_marks_only_what_was_delivered():
    ll = make()
    ll._downtime = MagicMock()
    ll._downtime.pending = AsyncMock(return_value=[
        {"id": 1, "player": "Bob", "outcome": "Forged a sword."},
        {"id": 2, "player": "Al", "outcome": "Found a map."},
    ])
    ll._downtime.mark_narrated = AsyncMock()
    run(ll._narrate_pending_downtime("sess-1", "Camp"))
    assert said(ll) == ["*While the party was apart — Bob:* Forged a sword.",
                        "*While the party was apart — Al:* Found a map."]
    ll._downtime.mark_narrated.assert_awaited_once_with("sess-1", "Camp", [1, 2])

    # delivery fails on the 2nd: nothing is marked, so it is retried next session
    ll._downtime.mark_narrated.reset_mock()
    ll.narrative_sink.narration = AsyncMock(side_effect=[None, RuntimeError("relay")])
    run(ll._narrate_pending_downtime("sess-1", "Camp"))
    ll._downtime.mark_narrated.assert_not_awaited()

    ll._downtime.pending = AsyncMock(return_value=[])
    run(ll._narrate_pending_downtime("sess-1", "Camp"))
    ll._downtime.mark_narrated.assert_not_awaited()


# --------------------------------------------------------- session start

def test_start_session_refuses_when_one_is_active():
    ll = make()
    ll.db.create_session = AsyncMock()
    ll.db.get_active_session = AsyncMock(return_value="abcdef1234567890")
    run(ll._cmd_start_session("Camp"))
    ll.db.create_session.assert_not_awaited()
    assert "already active (ID: abcdef12…)" in said(ll)[-1]


def test_start_session_creates_resets_state_rehydrates_npcs_and_opens(monkeypatch):
    registry = MagicMock()
    ll = make(npc_registry=registry)
    ll.db.get_active_session = AsyncMock(return_value=None)
    ll.db.create_session = AsyncMock()
    ll.state_tracker.set_campaign = AsyncMock()
    ll._npc_llm = MagicMock()
    ll._running = False
    ll._player_message_count = 4
    ll.state_tracker.save = AsyncMock()
    ll.sync_active_scene = AsyncMock()
    ll.load_campaign_settlements = AsyncMock()
    ll.db.get_campaign_sessions_in_order = AsyncMock(return_value=["old-1", "old-2"])
    ll.state_tracker.set_session_number = AsyncMock()
    ll._memory = MagicMock(close_session=AsyncMock(), recent_messages=AsyncMock(return_value=[]))
    ll.foundry.get_active_modules_info = AsyncMock(return_value={"modules": [
        {"id": "midi-qol", "title": "Midi QOL", "active": True}, {"id": "off", "active": False}]})
    ll._narrate_pending_downtime = AsyncMock()
    ll._process_proactive_action = AsyncMock()
    ll._reset_idle_timer = MagicMock()
    loaded = SimpleNamespace(npcs={"n": 1}, relationships={"r": 2})
    monkeypatch.setattr(cl.npc_persistence, "load", AsyncMock(return_value=loaded))
    ll.foundry.get_player_actor_mapping = AsyncMock(return_value={"actor_names": {"Hero": "u1"}})
    run(ll._cmd_start_session("Camp"))
    ll.state_tracker.state.set_player_actors.assert_called_once_with({"Hero": "u1"})
    sid = ll.db.create_session.await_args.args[0]
    assert ll.db.create_session.await_args.args[1] == "Camp"
    ll.llm.set_usage_context.assert_called_once_with(sid, "Camp")
    ll._npc_llm.set_usage_context.assert_called_once_with(sid, "Camp")
    assert ll._running is True and ll._player_message_count == 0
    assert registry.npcs == {"n": 1} and registry.relationships == {"r": 2}   # updated in place
    assert ll.state_tracker.state.current_scene == "" and ll.state_tracker.state.scene_data == {}
    ll.state_tracker.save.assert_awaited_once()
    ll.state_tracker.set_session_number.assert_awaited_once_with(3)
    ll._memory.close_session.assert_awaited_once_with("Camp", "old-2")          # a session cut short still gets its recap
    ll.llm.set_active_modules.assert_called_once_with(["midi-qol"])             # by id, which the prompt is keyed on
    ll.sync_active_scene.assert_awaited_once()
    ll._narrate_pending_downtime.assert_awaited_once_with(sid, "Camp")
    # Returning campaign (prior sessions on record) must not replay the opening.
    ll._process_proactive_action.assert_not_awaited()
    assert "Session started" in said(ll)[0]

    # A brand-new unplayed campaign still fires the first-session opening, and
    # NPC rehydration failure is non-fatal.
    ll.db.get_campaign_sessions_in_order = AsyncMock(return_value=[])
    ll.db.get_memory_nodes = AsyncMock(return_value=[])
    monkeypatch.setattr(cl.npc_persistence, "load", AsyncMock(side_effect=RuntimeError("db")))
    run(ll._cmd_start_session("Camp"))                                          # rehydration failure is non-fatal
    ll._process_proactive_action.assert_awaited_once_with(reason="session_start")


# ------------------------------------------------------- proactive beats

def _proactive(reason="idle"):
    ll = make()
    ll._turn_context = AsyncMock(return_value="CTX")
    ll.llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": "x"}]})
    ll._record_actions = AsyncMock()
    ll._record_exchange = AsyncMock()
    ll.dispatcher.execute_batch = AsyncMock(return_value=[{"type": "narrate", "success": True}])
    ll._record_action_resolved_events = AsyncMock()
    ll._on_results_callback = AsyncMock()
    return ll


def test_pacing_beat_prompt_counts_exchanges_and_results_reach_dispatcher_and_callback():
    ll = _proactive()
    ll._player_message_count = 12
    run(ll._run_proactive_action("pacing"))
    kw = ll.llm.generate.await_args.kwargs
    assert "After 12 player exchanges" in kw["user_message"]
    assert kw["extra_context"] == "CTX"
    ll._record_exchange.assert_awaited_once_with(None, [{"type": "narrate", "text": "x"}])
    ll._record_action_resolved_events.assert_awaited_once_with([{"type": "narrate", "success": True}], trigger_npcs=False)
    ll._on_results_callback.assert_awaited_once()

    ll = _proactive()
    run(ll._run_proactive_action("idle"))
    assert "NO PLAYER INPUT RECEIVED" in ll.llm.generate.await_args.kwargs["user_message"]


def test_idle_beats_are_dropped_while_a_turn_runs_or_right_after_another_beat():
    ll = _proactive()
    ll._running = True
    ll._run_proactive_action = AsyncMock()

    async def locked():
        async with ll._turn_lock:
            await ll._process_proactive_action("idle")
    run(locked())
    ll._run_proactive_action.assert_not_awaited()

    ll._last_proactive_beat_at = cl.time.monotonic()
    run(ll._process_proactive_action("pacing"))
    ll._run_proactive_action.assert_not_awaited()
    run(ll._process_proactive_action("session_start"))        # never subject to the gap
    ll._run_proactive_action.assert_awaited_once_with("session_start")


def _opening(ll, scenes=None, actors=None, prologue=None, scene_js=None):
    async def execute_js(js):
        if "game.scenes" in js:
            return {"result": scenes or []}
        return {"result": scene_js}

    ll.foundry.execute_js = execute_js
    ll.foundry.get_actors = AsyncMock(return_value=actors or [])
    ll.foundry.load_prologue = None
    return ll


def test_session_opening_names_only_the_heroes_missing_from_the_map(monkeypatch):
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    _opening(ll,
             scenes=[{"name": "Zeta", "active": False}, {"name": "Monastery Gate", "active": True}, {"name": ""}],
             actors=[{"name": "Aria", "uuid": "Actor.A1", "has_player_owner": True}, {"name": "Orc", "uuid": "Actor.A2"},
                     {"name": "Bo", "uuid": "Actor.B1", "has_player_owner": True}],
             scene_js={"name": "Zeta", "bg": ""})
    ll.foundry.get_scene_tokens = AsyncMock(return_value=[{"id": "t", "name": "Bo", "actorUuid": "B1"}])
    run(ll._run_proactive_action("session_start"))
    prompt = ll.llm.generate.await_args.kwargs["user_message"]
    assert prompt.startswith("[SESSION OPENING]")
    assert "Active scene: Zeta. Background image: NONE" in prompt
    assert "Aria (uuid=Actor.A1)" in prompt and "Orc" not in prompt and "Bo (" not in prompt
    # The map on the table is where the party is, whatever the other maps are called.
    assert "Switch to" not in prompt
    # A published map keeps the vision it came with.
    assert "tokenVision" not in prompt and "setup_scene` to configure" not in prompt


def test_session_opening_recaps_a_campaign_with_history(monkeypatch):
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    for played, expected in ((["old"], "RETURNING table"), ([], "FIRST session")):
        ll = _proactive()
        ll.db.get_campaign_sessions_in_order = AsyncMock(return_value=played)
        _opening(ll, scenes=[{"name": "Beta", "active": True}], scene_js={"name": "Beta", "bg": "b.webp"})
        run(ll._run_proactive_action("session_start"))
        prompt = ll.llm.generate.await_args.kwargs["user_message"]
        assert expected in prompt and "beginning of the campaign" not in prompt


def test_session_opening_falls_back_to_active_scene_and_shows_bg(monkeypatch):
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(side_effect=RuntimeError("no journal")))
    _opening(ll, scenes=[{"name": "Alpha", "active": False}, {"name": "Beta", "active": True}],
             scene_js={"name": "Beta", "bg": "maps/b.webp"})
    run(ll._run_proactive_action("session_start"))
    prompt = ll.llm.generate.await_args.kwargs["user_message"]
    assert "Background image: maps/b.webp" in prompt
    assert "Switch to" not in prompt
    # no active scene -> the first listed
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    _opening(ll, scenes=[{"name": "Alpha", "active": False}], scene_js=None)
    run(ll._run_proactive_action("session_start"))
    assert 'Switch to "Alpha"' in ll.llm.generate.await_args.kwargs["user_message"]


def test_session_opening_plays_prologue_then_cleans_up_interrupt_event(monkeypatch):
    ll = _proactive()
    entry = {"uuid": "J.1"}
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=entry))
    monkeypatch.setattr(cl, "describe_prologue", lambda e: "PROLOGUE SUMMARY")
    seen = {}

    async def present(foundry, say, uuid, interrupt_event=None, entry=None, cinema=None, voice=None):
        seen["uuid"] = uuid
        seen["event_attr"] = foundry._prologue_interrupt_event
        seen["event"] = interrupt_event
        await say("Once upon a time")

    monkeypatch.setattr(cl, "present_prologue", present)
    _opening(ll, scenes=[], scene_js=None)
    run(ll._run_proactive_action("session_start"))
    assert seen["uuid"] == "J.1" and seen["event_attr"] is seen["event"]
    assert not isinstance(getattr(ll.foundry, "_prologue_interrupt_event", None), asyncio.Event)
    assert said(ll) == ["Once upon a time"]
    assert "PROLOGUE SUMMARY" in ll.llm.generate.await_args.kwargs["user_message"]


def test_failed_session_opening_retries_once_but_failed_idle_beat_does_not(monkeypatch):
    sleeps = []

    async def fake_sleep(n):
        sleeps.append(n)

    monkeypatch.setattr(cl.asyncio, "sleep", fake_sleep)
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    _opening(ll)
    ll.llm.generate = AsyncMock(side_effect=RuntimeError("llm down"))
    run(ll._run_proactive_action("session_start"))
    assert ll.llm.generate.await_count == 2 and sleeps == [5]

    ll = _proactive()
    ll.llm.generate = AsyncMock(side_effect=RuntimeError("llm down"))
    run(ll._run_proactive_action("idle"))
    assert ll.llm.generate.await_count == 1


def test_session_opening_is_not_rerun_when_failure_comes_after_dispatch(monkeypatch):
    """A post-dispatch error must not replay setup_scene/place_token."""
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    monkeypatch.setattr(cl.asyncio, "sleep", AsyncMock())
    _opening(ll, scenes=[{"name": "Alpha", "active": True}], scene_js=None)
    ll.llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": "hi"}]})
    ll.dispatcher.execute_batch = AsyncMock(return_value=[{"type": "narrate", "success": True}])
    ll._record_action_resolved_events = AsyncMock(side_effect=RuntimeError("audit down"))
    run(ll._run_proactive_action("session_start"))
    assert ll.dispatcher.execute_batch.await_count == 1


def test_interrupted_opening_yields_to_player(monkeypatch):
    ll = _proactive()
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value={"uuid": "J"}))

    async def interrupt(*args, interrupt_event, **kwargs):
        interrupt_event.set()

    monkeypatch.setattr(cl, "present_prologue", interrupt)
    _opening(ll, scenes=[], scene_js=None)
    run(ll._run_proactive_action("session_start"))
    ll.llm.generate.assert_not_awaited()
    assert not isinstance(getattr(ll.foundry, "_prologue_interrupt_event", None), asyncio.Event)


def test_imported_opening_reads_panels_without_journal(monkeypatch):
    ll = _proactive()
    _opening(ll, scenes=[], scene_js=None)
    ll._campaign_loader = MagicMock()
    monkeypatch.setattr("campaign.prologue._dwell", AsyncMock())
    ll._campaign_loader._campaign_data = {"prologue": {
        "frame_narrative": "<p>Gather round.</p>", "panels": [{"body": "Welcome to Krynn."}]}}
    monkeypatch.setattr(cl.playback, "is_active", lambda: True)
    monkeypatch.setattr(cl.playback, "narrate", AsyncMock())
    run(ll._run_proactive_action("session_start"))
    ll.narrative_sink.narration.assert_any_await("Welcome to Krynn.", speaker="GM")
    cl.playback.narrate.assert_any_await("Gather round.", ll.foundry)
    cl.playback.narrate.assert_any_await("Welcome to Krynn.", ll.foundry)
    assert "Welcome to Krynn." in ll.llm.generate.await_args.kwargs["user_message"]


def test_opening_never_replays_deployed_or_retried_manifest(monkeypatch):
    play = AsyncMock()
    monkeypatch.setattr(cl, "_play_pages", play)
    monkeypatch.setattr(cl, "load_prologue_entry", AsyncMock(return_value=None))
    for deployed, retry in [(True, False), (True, True), (False, True)]:
        ll = _proactive()
        _opening(ll, scenes=[], scene_js=None)
        intro = {"frame_narrative": "An old letter."}
        if deployed:
            intro["_deployed_uuid"] = "JournalEntry.krynn"
        ll._campaign_loader = SimpleNamespace(_campaign_data={"prologue": intro})
        run(ll._run_proactive_action("session_start", _retried=retry))
        play.assert_not_awaited()
        prompt = ll.llm.generate.await_args.kwargs["user_message"]
        assert ("An old letter." in prompt) == (not deployed)


def test_interrupted_imported_frame_yields_without_overwriting_next_event(monkeypatch):
    ll = _proactive()
    _opening(ll, scenes=[], scene_js=None)
    ll._campaign_loader = SimpleNamespace(_campaign_data={"prologue": {"frame_narrative": "Welcome."}})
    replacement = asyncio.Event()

    async def interrupt(foundry, say, intro, pages, event, cinema, voice):
        event.set()
        foundry._prologue_interrupt_event = replacement

    monkeypatch.setattr(cl, "_play_pages", interrupt)
    run(ll._run_proactive_action("session_start"))
    assert ll.foundry._prologue_interrupt_event is replacement
    ll.llm.generate.assert_not_awaited()
