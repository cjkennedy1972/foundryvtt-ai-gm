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


@pytest.mark.parametrize("next_mode", ["combat", "explore"])
def test_old_combat_prompt_does_not_escape_its_encounter(next_mode):
    listener = make()
    _fight(listener)
    listener._remember_check({"type": "prompt_player", "success": True, "player_id": "u1",
                              "_audit": {"params": '{"question":"Roll your attack."}'}})
    listener._combat_loop._encounter_id = "another"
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
