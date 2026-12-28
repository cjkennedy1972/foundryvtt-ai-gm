"""A delayed exploration check must not consume a combat d20."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_chat_listener_behavioral_edges import make


def _exploration():
    listener = make()
    listener._remember_check({"type": "skill_check", "success": True, "deferred_to_player": True,
                              "player_name": "Aria", "skill": "perception", "dc": 10})
    return listener


def _fight(listener):
    listener.state_tracker.state.mode = "combat"
    listener._combat_loop = SimpleNamespace(is_running=True, _encounter_id="fight", turn_key=(1, 0),
                                            awaiting_pc={"name": "Aria", "id": "pc"})


def _roll(listener, uid="u1"):
    return listener._describe_rolls({"author": {"id": uid}, "rolls": [{"formula": "1d20+5", "total": 11}]},
                                    "Player B")


def test_generic_attack_roll_cannot_answer_prior_exploration_check():
    listener = _exploration()
    _fight(listener)
    assert _roll(listener) == "Player B rolled 11 for 1d20+5."
    assert not listener._pending_checks


def test_combat_save_replaces_exploration_scope_and_survives_other_player_roll():
    listener = _exploration()
    _fight(listener)
    listener._remember_check({"type": "use_save_item", "success": True, "deferred_players": ["Aria"],
                              "ability": "dex", "dc": 13})
    assert "requested check" not in _roll(listener, "u2")
    assert "requested check: dex saving throw (private DC 13)" in _roll(listener)


@pytest.mark.parametrize("next_mode", ["combat", "exploration"])
def test_old_combat_prompt_does_not_escape_its_encounter(next_mode):
    listener = make()
    _fight(listener)
    listener._remember_check({"type": "prompt_player", "success": True, "player_id": "u1",
                              "_audit": {"params": '{"question":"Roll your attack."}'}})
    if next_mode == "combat":
        listener.state_tracker.combat_generation = 2
    else:
        listener._combat_loop.is_running = False
    listener.state_tracker.state.mode = next_mode
    assert "requested check" not in _roll(listener)


@pytest.mark.asyncio
async def test_typed_result_does_not_consume_an_exploration_check_in_combat():
    listener = _exploration()
    _fight(listener)
    listener._running = True
    listener._is_player_message = AsyncMock(return_value=True)
    listener._run_turn = AsyncMock()
    listener._reset_idle_timer = lambda: None
    await listener.handle_message({"author": {"id": "u1"}, "speaker": {"alias": "Aria"}, "content": "11"})
    listener._run_turn.assert_awaited_once()
    assert "requested check" not in listener._run_turn.await_args.args[0]


@pytest.mark.asyncio
async def test_startup_window_and_repeated_fights_without_foundry_ids():
    from state.tracker import GameStateTracker

    tracker = GameStateTracker(AsyncMock())
    listener = make()
    listener.state_tracker = tracker
    listener._combat_loop = SimpleNamespace(is_running=False, _encounter_id="")
    check = {"type": "skill_check", "success": True, "deferred_to_player": True,
             "player_name": "u1", "skill": "perception"}
    listener._remember_check(check)
    await tracker.set_combat_mode(True)
    assert "perception" not in _roll(listener)
    listener._remember_check(check)
    listener._combat_loop.is_running = True
    listener._combat_loop._encounter_id = "late"
    await tracker.set_combat_mode(True)
    assert "perception" in _roll(listener)
    listener._combat_loop._encounter_id = ""
    listener._remember_check(check)
    await tracker.set_combat_mode(False)
    await tracker.set_mode("combat")
    assert "perception" not in _roll(listener)


@pytest.mark.asyncio
async def test_mixed_batch_keeps_only_checks_after_successful_transition():
    listener = make()
    _fight(listener)
    listener.db.get_active_session_info = AsyncMock(return_value={"session_id": "s"})
    listener._event_store = AsyncMock()
    await listener._record_action_resolved_events([
        {"type": "skill_check", "success": True, "deferred_to_player": True,
         "player_name": "Aria", "skill": "perception"},
        {"type": "start_encounter", "success": True},
        {"type": "use_save_item", "success": True, "deferred_players": ["u2"], "ability": "dex"},
    ], trigger_npcs=False)
    assert listener._event_store.append.await_count == 3
    assert "perception" not in _roll(listener)
    assert "dex saving throw" in _roll(listener, "u2")


@pytest.mark.asyncio
@pytest.mark.parametrize("combat", [False, True])
async def test_typed_result_keeps_current_prompt_across_initiative(combat):
    listener = _exploration()
    if combat:
        _fight(listener)
        listener._remember_check({"type": "use_save_item", "success": True, "deferred_players": ["Aria"],
                                  "ability": "dex", "dc": 13})
        listener._combat_loop.turn_key = (1, 1)
    listener._running = True
    listener._is_player_message = AsyncMock(return_value=True)
    listener._run_turn = AsyncMock()
    listener._reset_idle_timer = lambda: None
    await listener.handle_message({"author": {"id": "u1"}, "speaker": {"alias": "Aria"}, "content": "14"})
    expected = "dex saving throw" if combat else "perception"
    assert f"requested check: {expected}" in listener._run_turn.await_args.args[0]
    assert not listener._pending_checks


@pytest.mark.parametrize("metadata", [
    {"flavor": "Longsword Attack Roll"},
    {"flags": {"dnd5e": {"activity": {"type": "attack"}}}},
])
def test_attack_label_does_not_consume_a_pending_save(metadata):
    listener = make()
    _fight(listener)
    listener._remember_check({"type": "use_save_item", "success": True, "deferred_players": ["Aria"],
                              "ability": "dex", "dc": 13})
    attack = {"user": "u1", "rolls": [{"formula": "1d20+5", "total": 11}], **metadata}
    assert "requested check" not in listener._describe_rolls(attack, "Aria")
    listener._combat_loop.turn_key = (2, 1)
    assert "dex saving throw" in _roll(listener)


@pytest.mark.asyncio
async def test_silent_fight_invalidates_exploration_roll():
    from state.tracker import GameStateTracker

    listener = make()
    listener.state_tracker = GameStateTracker(AsyncMock())
    listener._remember_check({"type": "skill_check", "success": True, "deferred_to_player": True,
                              "player_name": "u1", "skill": "perception"})
    await listener.state_tracker.set_combat_mode(True)
    await listener.state_tracker.set_combat_mode(False)
    assert "perception" not in _roll(listener)


def test_save_against_attack_is_still_a_save():
    listener = make()
    _fight(listener)
    listener._remember_check({"type": "use_save_item", "success": True, "deferred_players": ["Aria"],
                              "ability": "dex", "dc": 13})
    card = {"user": "u1", "flavor": "Saving throw against attack", "rolls": [{"total": 14}]}
    assert "dex saving throw" in listener._describe_rolls(card, "Aria")


@pytest.mark.parametrize("flavor,flags", [("Athletics Check", {}), ("", {"skill": "ath", "activity": {"type": "check"}})])
def test_untyped_skill_card_does_not_take_other_checks(flavor, flags):
    listener = _exploration()
    card = {"author": {"id": "u1"}, "flavor": flavor, "flags": {"dnd5e": flags},
            "rolls": [{"formula": "1d20+2", "total": 13}]}
    assert "requested check" not in listener._describe_rolls(card, "Aria")
    assert "perception" in _roll(listener)
    listener._remember_check({"type": "death_save", "success": True, "player_name": "Aria",
                              "deferred_to_player": True})
    assert "requested check" not in listener._describe_rolls(card, "Aria")
    card.update(flavor="Death Saving Throw", flags={})
    assert "requested check: death_save" in listener._describe_rolls(card, "Aria")


@pytest.mark.asyncio
async def test_loop_only_registers_results_after_last_transition():
    from combat.loop import CombatLoop

    rows = [{"type": "skill_check"}, {"type": "generate_encounter", "deployed_to_foundry": True},
            {"type": "saving_throw"}, {"type": "end_encounter", "success": False}]
    received = []
    loop = SimpleNamespace(dispatcher=SimpleNamespace(execute_batch=AsyncMock(return_value=rows)),
                           on_result=received.append)
    assert await CombatLoop._dispatch(loop, []) == rows
    assert received == rows[2:]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_generated_combat_changes_mode_only_on_success(monkeypatch, success):
    from actions.generation_actions import execute_generate_encounter
    from tests.test_compendium_integration import _make_foundry

    foundry = _make_foundry()
    foundry.start_encounter.return_value = {"success": success}
    tracker = AsyncMock()
    monkeypatch.setattr("campaign.monster_actor.ensure_monster_actor", AsyncMock(return_value="Actor.worlduuid"))
    result = await execute_generate_encounter(5, 4, "medium", foundry=foundry,
                                              app_state=SimpleNamespace(state_tracker=tracker))
    assert result["deployed_to_foundry"] is success
    if success:
        tracker.set_combat_mode.assert_awaited_once_with(
            in_combat=True, turn_order=foundry.start_encounter.await_args.args[0])
    else:
        tracker.set_combat_mode.assert_not_awaited()
