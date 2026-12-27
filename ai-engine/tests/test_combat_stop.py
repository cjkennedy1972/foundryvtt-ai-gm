"""Stopping combat settles the turn in progress and leaves Foundry and the engine agreeing.

Rehearsal 2026-12-27: Stop Combat returned "stopped", then three seconds later the NPC narrated, took Dodge and
advanced initiative, with Foundry still in combat and the engine still in combat mode.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import AppState, get_app_state
from api.routes import combat as combat_routes
from combat.loop import CombatLoop
from config import settings
from foundry.client import FoundryClient
from state.models import GameMode
from state.tracker import GameStateTracker

TOKENS = [{"id": "n", "name": "Rovina", "disposition": -1, "actorUuid": "Actor.n", "hp": 9},
          {"id": "p", "name": "Grazen", "disposition": 1, "actorUuid": "Actor.p", "hp": 9}]


@pytest.fixture
def loop(monkeypatch):
    """A loop whose first turn is an NPC's, blocked inside the model request."""
    monkeypatch.setattr(settings, "combat_turn_gap_seconds", 0)
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))
    monkeypatch.setattr("combat.loop.get_death_save_status", AsyncMock(return_value=None))
    foundry = AsyncMock()
    foundry.get_world_info.return_value = {"modules": []}
    foundry.get_scene_tokens.return_value = TOKENS

    async def execute_js(script):
        if "Combat.create" in script:
            return {"result": {"ok": True, "combatId": "fight1"}}
        return {"result": ["n", "p"] if "turns" in script else None}

    foundry.execute_js.side_effect = execute_js
    db = AsyncMock()
    db.load_state.return_value = None
    loop = CombatLoop(foundry, MagicMock(), AsyncMock(), GameStateTracker(db), db)
    loop.deciding, loop.decide = asyncio.Event(), asyncio.Event()

    async def generate(**kw):
        loop.deciding.set()
        await loop.decide.wait()
        return {"actions": [{"type": "narrate", "text": "Rovina dodges."}]}

    loop.llm.generate = AsyncMock(side_effect=generate)
    return loop


async def _until_npc_decides(loop):
    fight = asyncio.create_task(loop.start_combat_loop(TOKENS))
    await asyncio.wait_for(loop.deciding.wait(), 5)
    return fight


async def _late_reply(loop):
    """The model answers after the stop; give anything still alive a chance to act."""
    loop.decide.set()
    await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_stop_during_a_model_request_allows_no_late_action_or_initiative(loop):
    fight = await _until_npc_decides(loop)
    turn = loop.turn_key
    await loop.stop(end_encounter=True)
    assert loop._task.done()
    chats, scripts = loop.foundry.chat_message.await_count, loop.foundry.execute_js.await_count

    await _late_reply(loop)
    loop.dispatcher.execute_batch.assert_not_awaited()
    assert loop.turn_key == turn
    assert (loop.foundry.chat_message.await_count, loop.foundry.execute_js.await_count) == (chats, scripts)
    await asyncio.wait_for(fight, 1)  # the caller of start is released, not cancelled


@pytest.mark.asyncio
async def test_ending_the_encounter_reconciles_foundry_engine_and_listeners(loop):
    ended, events = AsyncMock(), AsyncMock()
    loop.set_combat_end_callback(ended)
    loop.set_turn_complete_callback(events)
    await _until_npc_decides(loop)
    assert loop.state_tracker.state.mode == GameMode.COMBAT

    await asyncio.gather(loop.stop(end_encounter=True), loop.stop(end_encounter=True))
    loop.foundry.end_encounter.assert_awaited_once_with("fight1")
    state = loop.state_tracker.state
    assert state.mode == GameMode.EXPLORATION and not state.combat.in_combat and state.combat.turn_order == []
    ended.assert_awaited_once_with()
    events.assert_awaited_once_with({"type": "combat_ended", "rounds": 1})


@pytest.mark.asyncio
async def test_plain_stop_for_shutdown_settles_the_turn_but_keeps_the_fight(loop):
    await _until_npc_decides(loop)
    await loop.shutdown()
    assert loop._task.done()
    await _late_reply(loop)
    loop.dispatcher.execute_batch.assert_not_awaited()
    loop.foundry.end_encounter.assert_not_awaited()
    state = loop.state_tracker.state
    assert state.mode == GameMode.COMBAT and state.combat.in_combat and state.combat.turn_order == ["n", "p"]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_stop_during_setup_prevents_the_fight_from_starting(loop, explicit):
    reading = asyncio.Event()

    async def world():
        reading.set()
        await asyncio.Event().wait()

    loop._ended = True  # left over from the previous fight
    loop.foundry.get_world_info.side_effect = world
    fight = asyncio.create_task(loop.start_combat_loop(TOKENS))
    await reading.wait()
    ended = AsyncMock()
    loop.set_combat_end_callback(ended)
    await loop.stop(end_encounter=explicit)
    ended.assert_not_awaited()
    loop.foundry.end_encounter.assert_not_awaited()
    await asyncio.wait_for(fight, 1)
    assert not loop.is_running and loop.state_tracker.state.mode == GameMode.EXPLORATION


@pytest.mark.asyncio
async def test_combat_can_start_again_after_a_stop(loop):
    await _until_npc_decides(loop)
    await loop.stop(end_encounter=True)
    loop.deciding.clear()
    await _until_npc_decides(loop)
    assert loop.is_running and loop.state_tracker.state.mode == GameMode.COMBAT
    await loop.stop()


@pytest.mark.asyncio
async def test_a_start_is_refused_while_the_encounter_is_being_ended(loop):
    await _until_npc_decides(loop)

    async def end(_id):
        await loop.start_combat_loop(TOKENS)

    loop.foundry.end_encounter.side_effect = end
    await asyncio.wait_for(loop.stop(end_encounter=True), 1)
    assert not loop.is_running and loop.state_tracker.state.mode == GameMode.EXPLORATION


@pytest.mark.asyncio
async def test_foundrys_ended_event_does_not_cut_off_a_natural_ending(loop):
    """end_encounter makes Foundry emit encounter-ended, whose handler calls stop() mid-_end_combat."""
    loop.foundry.get_scene_tokens.return_value = [dict(TOKENS[0], hp=0), TOKENS[1]]
    events = AsyncMock()
    loop.set_turn_complete_callback(events)

    async def end_from_elsewhere(_id):
        await asyncio.create_task(loop.stop())

    loop.foundry.end_encounter.side_effect = end_from_elsewhere
    fight = await _until_npc_decides(loop)
    loop.decide.set()
    await asyncio.wait_for(fight, 2)
    assert events.await_args.args[0]["type"] == "combat_ended"
    assert loop.state_tracker.state.mode == GameMode.EXPLORATION


@pytest.mark.asyncio
async def test_stop_during_a_natural_ending_waits_for_it(loop):
    aftermath, finish = asyncio.Event(), asyncio.Event()

    async def slow(report):
        aftermath.set()
        await finish.wait()
        return "Victory."

    loop._aftermath = slow
    loop.foundry.get_scene_tokens.return_value = [dict(TOKENS[0], hp=0), TOKENS[1]]
    await _until_npc_decides(loop)
    loop.decide.set()
    await asyncio.wait_for(aftermath.wait(), 2)
    stopping = asyncio.create_task(loop.stop(end_encounter=True))
    await asyncio.sleep(0.02)
    assert not stopping.done()
    finish.set()
    await asyncio.wait_for(stopping, 1)
    loop.foundry.end_encounter.assert_awaited_once_with("fight1")


@pytest.mark.asyncio
async def test_combat_mode_without_a_loop_is_reconciled_and_an_idle_stop_is_a_no_op(loop):
    await loop.stop(end_encounter=True)
    loop.foundry.end_encounter.assert_not_awaited()  # not ours: a GM may be running it by hand

    await loop.state_tracker.set_combat_mode(True)
    loop.foundry.end_encounter.side_effect = RuntimeError("Foundry error [end-encounter]: No encounter not found")
    await loop.stop(end_encounter=True)
    loop.foundry.end_encounter.assert_awaited_once_with(None)
    assert loop.state_tracker.state.mode == GameMode.EXPLORATION


@pytest.mark.asyncio
async def test_a_foundry_failure_is_reported_and_can_be_retried(loop):
    await _until_npc_decides(loop)
    loop.foundry.end_encounter.side_effect = ConnectionError("relay down")
    with pytest.raises(ConnectionError):
        await loop.stop(end_encounter=True)
    assert not loop.is_running and loop.state_tracker.state.mode == GameMode.COMBAT

    loop.foundry.end_encounter.side_effect = None
    await loop.stop(end_encounter=True)
    loop.foundry.end_encounter.assert_awaited_with("fight1")
    assert loop.state_tracker.state.mode == GameMode.EXPLORATION


@pytest.mark.parametrize("failure, status", [(None, 200), (ConnectionError("/secret"), 502)])
def test_stop_route_ends_the_encounter_and_reports_failure(failure, status):
    state = AppState()
    state.combat_loop = SimpleNamespace(stop=AsyncMock(side_effect=failure))
    app = FastAPI()
    app.include_router(combat_routes.router)
    app.dependency_overrides[get_app_state] = lambda: state
    response = TestClient(app).post("/api/combat/stop")
    state.combat_loop.stop.assert_awaited_once_with(end_encounter=True)
    assert response.status_code == status and "secret" not in response.text
    assert response.json().get("status") == ("error" if failure else "stopped")


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_shutdown_drains_natural_ending_before_db_close(loop, timeout):
    from api.startup import shutdown

    entered, release = asyncio.Event(), asyncio.Event()
    events = []

    async def aftermath(report):
        entered.set()
        try:
            await release.wait()
            return "Victory."
        finally:
            events.append("afterplay")

    async def close():
        assert loop._task.done()
        events.append("closed")

    loop._aftermath = aftermath
    loop.foundry.get_scene_tokens.return_value = [dict(TOKENS[0], hp=0), TOKENS[1]]
    fight = await _until_npc_decides(loop)
    loop.decide.set()
    await asyncio.wait_for(entered.wait(), 2)
    if timeout:
        original = loop.shutdown
        loop.shutdown = lambda: original(grace_seconds=0)
    stopping = asyncio.create_task(shutdown(SimpleNamespace(combat_loop=loop, db=SimpleNamespace(close=close))))
    await asyncio.sleep(0)
    if not timeout:
        assert not stopping.done()
        release.set()
    await asyncio.wait_for(asyncio.gather(stopping, fight), 2)
    assert events == ["afterplay", "closed"]
    prior = loop._task
    await loop.start_combat_loop(TOKENS)
    assert loop._task is prior


@pytest.mark.asyncio
async def test_caller_cancel_and_failed_restart_clear_running(loop):
    fight = await _until_npc_decides(loop)
    fight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fight
    assert not loop.is_running
    loop._process_turns = AsyncMock(side_effect=RuntimeError("turn failed"))
    with pytest.raises(RuntimeError, match="turn failed"):
        await loop.start_combat_loop(TOKENS)
    assert not loop.is_running


@pytest.mark.asyncio
async def test_shutdown_waits_for_explicit_stop_to_save_state(loop):
    entered, release = asyncio.Event(), asyncio.Event()

    async def finish(_id):
        entered.set()
        await release.wait()

    await _until_npc_decides(loop)
    loop.foundry.end_encounter.side_effect = finish
    stopping = asyncio.create_task(loop.stop(end_encounter=True))
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(loop.shutdown())
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(closing, stopping), 1)
    assert loop.state_tracker.state.mode == GameMode.EXPLORATION
    await loop.stop(end_encounter=True)
    loop.foundry.end_encounter.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reaction", [True, False])
async def test_stop_interrupts_player_wait_without_advancing(loop, monkeypatch, reaction):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 30)
    prompted = asyncio.Event()
    advanced = asyncio.Event()

    async def prompt(*args, **kwargs):
        prompted.set()

    async def turn(*args, **kwargs):
        if reaction:
            await loop._reaction_window("Enemy", [{"type": "attack_with_item", "target_token_id": "p"}])
        else:
            await loop._wait_for_pc_input(TOKENS[1])
        advanced.set()

    loop._process_turns = turn
    loop.foundry.chat_message.side_effect = prompt
    fight = asyncio.create_task(loop.start_combat_loop(TOKENS))
    await asyncio.wait_for(prompted.wait(), 1)
    assert loop.reaction_window_open if reaction else loop.awaiting_pc
    await asyncio.wait_for(loop.stop(end_encounter=True), 1)
    await fight
    assert not advanced.is_set()
    assert not loop.reaction_window_open and loop.awaiting_pc is None


@pytest.mark.asyncio
async def test_player_input_and_stop_in_same_tick_cannot_advance(loop):
    prompted = asyncio.Event()
    advanced = asyncio.Event()

    async def turn(*args, **kwargs):
        prompted.set()
        await loop._wait_for_pc_input(TOKENS[1])
        advanced.set()

    loop._process_turns = turn
    fight = asyncio.create_task(loop.start_combat_loop(TOKENS))
    await asyncio.wait_for(prompted.wait(), 1)
    assert loop.awaiting_pc
    loop.advance_pc_turn()
    await loop.stop(end_encounter=True)
    await fight
    assert not advanced.is_set()
    assert loop.awaiting_pc is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reaction", [False, True])
async def test_stop_racing_foundry_prompt_reply_never_advances(loop, monkeypatch, reaction):
    client = FoundryClient()
    prompted, reply = asyncio.Event(), asyncio.Event()
    marker = "Declare a reaction" if reaction else "What do you do"
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0.05)
    monkeypatch.setattr(settings, "pc_turn_timeout", 1)

    async def send(kind, **payload):
        if marker in payload.get("content", ""):
            prompted.set()
            await reply.wait()
        return {"ok": True}

    client._pw = SimpleNamespace(send=send)
    loop.foundry.chat_message = client.chat_message
    advanced = asyncio.Event()

    async def player_turn():
        await loop._wait_for_pc_input(TOKENS[1])
        advanced.set()

    if reaction:
        loop.llm.generate = AsyncMock(return_value={
            "actions": [{"type": "attack_with_item", "target_token_id": "p"}],
        })
    else:
        loop._process_turns = player_turn

    fight = asyncio.create_task(loop.start_combat_loop(TOKENS))
    await asyncio.wait_for(prompted.wait(), 2)
    key = loop.turn_key
    reply.set()
    await asyncio.sleep(0)  # Deliver the transport reply in the same tick as cancellation.
    stopping = asyncio.create_task(loop.stop())
    await asyncio.wait_for(asyncio.gather(stopping, fight), 2)
    assert not advanced.is_set() and loop.turn_key == key
    loop.dispatcher.execute_batch.assert_not_awaited()
