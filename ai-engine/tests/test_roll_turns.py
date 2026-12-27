"""Player rolls travel through the same filters as spoken chat."""
import json
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import settings
from foundry.chat_listener import ChatListener
from foundry.scripts import resolve_item_attack
from foundry.playwright_transport import _INSTALL_CHANNEL


@pytest.fixture
def listener(monkeypatch):
    monkeypatch.setattr(settings, "input_batch_debounce_seconds", 0)
    monkeypatch.setattr("foundry.chat_listener.playback.stop_playback", AsyncMock())
    loop = ChatListener(MagicMock(), MagicMock(), MagicMock(), MagicMock(), AsyncMock())
    loop.db.get_active_session.return_value = "s"
    loop.db.get_active_session_info.return_value = {"session_id": "s"}
    loop.state_tracker.state.player_actors = {"Aria": "p"}
    loop._gm_user_ids = {"gm"}
    loop._running = True
    loop._reset_idle_timer = MagicMock()
    loop._run_turn = AsyncMock()
    return loop


def message(**fields):
    return {"id": "m", "speaker": {"alias": "Aria"}, "author": {"id": "p"}, "content": "20",
            "isRoll": True, "rolls": [{"formula": "1d20", "total": 20, "isCritical": True}], **fields}


@pytest.mark.asyncio
async def test_roll_as_sentence_uses_active_die_not_the_total(listener):
    await listener.handle_message(message(flavor="<b>History</b>", rolls=[{
        "formula": "2d20kl+5", "total": 6, "dice": [{"faces": 20, "results": [
            {"result": 20, "active": False}, {"result": 1, "active": True}]}]}]))
    line, who = listener._run_turn.await_args.args
    assert who == "Aria" and "Aria rolled 6" in line and "History" in line and "natural 1" in line
    assert "natural 20" not in line and "<b>" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"flavor": "Initiative", "content": "3.11"},
    {"flags": {"core": {"initiativeRoll": True}}},
    {"flags": {"dnd5e": {"roll": {"type": "initiative"}}}},
    {"isRoll": False, "rolls": [], "flags": {"dnd5e": {"messageType": "usage"}}},
    {"whisper": ["other"]}, {"author": {"id": "gm"}}, {"speaker": {"alias": "GM"}},
])
async def test_non_player_rolls_and_empty_cards_never_take_a_turn(listener, fields):
    await listener.handle_message(message(**fields))
    listener._run_turn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
async def test_real_hooks_forward_new_rolls_once_and_keep_whispers(listener):
    attack_js = resolve_item_attack("Actor.bandit", "Scimitar", "Aria")
    post = next(line for line in attack_js.splitlines() if line.startswith("await ChatMessage.create("))
    driver = """
const install = (__JS__), hooks = {}, events = [];
globalThis.window = {__aigmEmit: m => events.push(JSON.parse(m))};
globalThis.Hooks = {on: (key, cb) => hooks[key] = cb};
install("chat-events"); install("roll-events");
const actor = {name: "Bandit"}, flavor = "Bandit attacks with Scimitar: Hit!";
const ChatMessage = {create: data => hooks.createChatMessage({id: "npc", author: {id:"p"}, ...data})};
__POST__
const m = {id: "card", author: {id: "p"}, speaker: {alias: "Aria"}, content: "<div>Use</div>",
           flags: {dnd5e: {item: {name: "Bow"}, messageType: "usage"}}, rolls: []};
hooks.createChatMessage(m);
m.rolls.push({formula: "1d20+3", total: 23, isCritical: true, options: {type: "attack"}});
hooks.updateChatMessage(m, {rolls: m.rolls});
m.rolls.push({formula: "2d8", total: 10, options: {type: "damage"}});
hooks.updateChatMessage(m, {rolls: m.rolls});
hooks.updateChatMessage(m, {rolls: m.rolls});
m.id = "secret"; m.whisper = ["other"]; hooks.updateChatMessage(m, {rolls: m.rolls});
m.id = "normal"; m.whisper = ["gm"]; m.isRoll = true; m.rolls = [m.rolls[0]];
hooks.createChatMessage(m);
console.log(JSON.stringify(events));
"""
    driver = driver.replace("__POST__", post.removeprefix("await "))
    events = json.loads(subprocess.check_output(["node", "-e", driver.replace("__JS__", _INSTALL_CHANNEL)], timeout=10))
    assert "aigmCombatResult" in json.dumps(events)
    for event in events:
        if event["type"] == "chat-event":
            await listener._handle_chat_event(event)
        else:
            await listener._handle_roll_event(event)
    attack, damage, normal = [c.args[0] for c in listener._run_turn.await_args_list]
    assert all(x in attack for x in ("Bow", "attack", "23", "natural 20"))
    assert "damage" in damage and "10" in damage and "23" not in damage
    assert normal == attack


@pytest.mark.asyncio
async def test_only_requested_player_consumes_the_latest_pending_check(listener):
    listener._event_store = AsyncMock()
    await listener._record_action_resolved_events([
        {"type": "prompt_player", "player_id": "p", "success": True,
         "_audit": {"params": json.dumps({"question": "Roll Arcana (DC 14)"})}},
        {"type": "skill_check", "success": True, "deferred_to_player": True, "player_name": "Aria",
         "skill": "investigation", "dc": 13, "_audit": {"params": '{"reason":"the drawer"}'}},
        {"type": "prompt_player", "player_id": "p2", "success": True,
         "_audit": {"params": json.dumps({"question": "Roll Insight DC 11"})}},
    ])
    await listener.handle_message(message(id="i", flavor="Initiative"))
    await listener.handle_message(message(id="d", flavor="Fire damage", rolls=[{"formula": "1d6", "total": 2}]))
    await listener.handle_message(message(id="b", speaker={"alias": "Bo"}, author={"id": "p2"}))
    await listener.handle_message(message(id="a", content=""))
    await listener.handle_message(message(id="again"))
    damage, bo, aria, later = [c.args[0] for c in listener._run_turn.await_args_list]
    assert "drawer" not in damage and "Roll Insight DC 11" in bo
    assert all(x in aria for x in ("investigation", "DC 13", "the drawer", "natural 20"))
    assert "Arcana" not in aria and "DC" not in later


@pytest.mark.asyncio
async def test_skill_and_ability_flags_are_readable_and_ignore_unused_dice(listener):
    await listener.handle_message(message(
        flags={"dnd5e": {"roll": {"type": "skill", "skillId": "prc", "abilityId": "wis"}}},
        rolls=[{"formula": "1d20+2", "total": 3, "isFumble": True}]))
    line = listener._run_turn.await_args.args[0].lower()
    assert "perception" in line and "wisdom" in line and "natural 1" in line
