"""A retry must not apply HP/effects twice, and a move must be acknowledged truthfully."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from foundry.chat_listener import ChatListener, _landed_actions, _repeats_landed
from foundry.client import FoundryClient
from tests.test_playwright_ops_js import _run

ACTORS = [{"uuid": "Actor.abc", "name": "Goblin"}, {"uuid": "Actor.def", "name": "Orc"}]


def _row(kind, params, success=True, error=None):
    return {"type": kind, "success": success, "error": error, "_audit": {"params": json.dumps(params)}}


def _retry(results, retry_actions):
    llm = MagicMock()
    llm.generate = AsyncMock(return_value={"actions": retry_actions})
    dispatcher = MagicMock()
    dispatcher.execute_batch = AsyncMock(return_value=[])
    foundry = MagicMock()
    foundry.get_actors = AsyncMock(return_value=ACTORS)
    listener = ChatListener(foundry=foundry, llm=llm, dispatcher=dispatcher,
                            state_tracker=MagicMock(), db=MagicMock())
    asyncio.run(listener._notify_llm_of_failures(results))
    sent = dispatcher.execute_batch.await_args
    return llm, [{k: v for k, v in a.items() if k != "source"} for a in sent.args[0]] if sent else []


FAILED = _row("play_sound", {"sound": "x"}, success=False, error="no such sound")


@pytest.mark.parametrize("kind,done,again", [
    ("update_hp", {"actor_uuid": "Actor.abc", "damage": 8, "hp_path": "hp.value"},
     {"actor_uuid": "goblin", "damage": "8"}),
    ("update_hp", {"actor_uuid": "Goblin", "damage": 8}, {"actor_uuid": "abc", "damage": 8}),
    ("apply_condition", {"actor_uuid": "Actor.abc", "condition": "poisoned"},
     {"actor_uuid": "Actor.abc", "condition": "Poisoned", "duration": "1 minute"}),
    ("set_exhaustion", {"actor_uuid": "Actor.abc", "delta": 1, "reason": "march"},
     {"actor_uuid": "Goblin", "delta": 1, "reason": "the long march"}),
])
def test_rephrased_repeat_of_a_landed_action_is_dropped(kind, done, again):
    assert _retry([_row(kind, done), FAILED], [{"type": kind, **again}])[1] == []


@pytest.mark.parametrize("again", [
    {"actor_uuid": "Orc", "damage": 8},
    {"actor_uuid": "Actor.abc", "damage": 3},
    {"actor_uuid": "Actor.abc", "damage": -8},
])
def test_corrections_still_go_through(again):
    done = _row("update_hp", {"actor_uuid": "Actor.abc", "damage": 8})
    action = {"type": "update_hp", **again}
    assert _retry([done, FAILED], [dict(action)])[1] == [action]


@pytest.mark.parametrize("error", [
    "RPC request decrease timed out",
    "HP for 'Actor.abc' changed by an unexpected amount (9→2, expected 1); not retried to avoid double-apply.",
    "HP update for actor uuid 'Actor.abc' failed transiently; not retried.",
])
def test_an_uncertain_change_is_not_offered_or_replayed(error):
    params = {"actor_uuid": "Actor.abc", "damage": 8}
    unsure = _row("update_hp", params, success=False, error=error)
    llm, sent = _retry([unsure], [{"type": "update_hp", **params}])
    assert sent == [] and llm.generate.await_count == 0
    llm, sent = _retry([unsure, FAILED], [{"type": "update_hp", **params}])
    assert sent == [] and "update_hp" not in llm.generate.await_args.kwargs["user_message"]


def test_actor_list_unavailable_still_drops_exact_repeats():
    done = _row("update_hp", {"actor_uuid": "Actor.abc", "damage": 8})
    llm = MagicMock()
    llm.generate = AsyncMock(return_value={"actions": [{"type": "update_hp", "actor_uuid": "Actor.abc", "damage": 8}]})
    dispatcher = MagicMock()
    dispatcher.execute_batch = AsyncMock()
    listener = ChatListener(foundry=MagicMock(), llm=llm, dispatcher=dispatcher,
                            state_tracker=MagicMock(), db=MagicMock())
    asyncio.run(listener._notify_llm_of_failures([done, FAILED]))
    assert dispatcher.execute_batch.await_count == 0


def _client(*replies):
    client = FoundryClient()
    client.execute_js = AsyncMock(side_effect=list(replies))
    client._send = AsyncMock()
    return client


TIMEOUT = ConnectionError("RPC request execute-js timed out")


def test_move_lost_reply_is_verified_without_a_bogus_undo_point():
    there = {"ok": True, "id": "t", "x": 3, "y": 4, "fromX": 3, "fromY": 4}
    client = _client(TIMEOUT, {"result": there})
    assert asyncio.run(client.move_token("t", 3, 4)) == {
        "ok": True, "id": "t", "x": 3, "y": 4, "verified_after_lost_reply": True}
    client._send.assert_not_awaited()


def test_move_performed_by_the_second_attempt_keeps_its_origin():
    moved = {"ok": True, "id": "t", "x": 3, "y": 4, "fromX": 0, "fromY": 0}
    assert asyncio.run(_client(TIMEOUT, {"result": moved}).move_token("t", 3, 4)) == moved


def test_move_never_acknowledged_is_reported_as_uncertain():
    client = _client(TIMEOUT, TIMEOUT)
    out = asyncio.run(client.move_token("t", 3, 4))
    assert out["ok"] is False and "timed out" in out["error"]
    client._send.assert_not_awaited()


def test_move_fallback_success_is_acknowledged():
    client = _client(RuntimeError("gated"))
    client._send.return_value = {"tokenUuid": "Scene.s.Token.t", "x": 3, "y": 4}
    assert asyncio.run(client.move_token("t", 3, 4))["ok"] is True


def test_page_op_reports_a_vetoed_move():
    out = _run("""
      const tok = {id: 't1', name: 'Hero', _source: {x: 0, y: 0}, update: async () => {}};
      const tokens = [tok]; tokens.get = () => tok;
      const scene = {id: 's', tokens};
      globalThis.game = {scenes: {active: scene}};
      globalThis.canvas = {scene};
      try { await window.__aigmOps.moveToken({tokenId: 't1', x: 300, y: 400, animate: false}); }
      catch (e) { return e.message; }
      return 'no error';""")
    assert "did not move" in out


def test_unreadable_audit_and_odd_field_values():
    cut = {"type": "update_hp", "success": True, "_audit": {"params": '{"actor_uuid": "Act…'}}
    assert _landed_actions([cut]) == []
    landed = [("cast_spell", {"spell_level": "cantrip", "ritual": True})]
    assert _repeats_landed({"type": "cast_spell", "spell_level": "cantrip", "ritual": True}, landed)


def test_move_over_a_dropped_connection_falls_back():
    client = _client(ConnectionError("Not connected to Foundry"))
    client._send.side_effect = ConnectionError("Not connected to Foundry")
    with pytest.raises(ConnectionError, match="Not connected"):
        asyncio.run(client.move_token("t", 3, 4))
    client._send.assert_awaited_once()
