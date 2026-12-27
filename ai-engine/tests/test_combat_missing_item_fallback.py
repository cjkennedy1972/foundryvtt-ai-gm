"""Regression tests for NPC attack_with_item missing-item validation and fallback.

Dragonlance rehearsal bug: Rovina (friendly mage) chose Fire Bolt,
attack_with_item returned success=False error='item not found', and the combat
loop counted the action and moved on instead of using a validated available
attack item or taking a safe Dodge fallback.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from actions.dispatcher import ActionDispatcher
from combat.loop import CombatLoop
from config import settings


def _tok(tid, name, *, disp=1, hp=15, uuid=None, **extra):
    return {
        "id": tid,
        "name": name,
        "disposition": disp,
        "actorUuid": uuid or f"Actor.{tid}",
        "hp": hp,
        **extra,
    }


def _setup_loop(*, dispatcher=None):
    foundry = AsyncMock()
    foundry.get_world_info.return_value = {"modules": []}
    foundry.execute_js.return_value = {"result": None}
    foundry.get_multiattack_count.return_value = {"count": 1}
    foundry.get_actors.return_value = []
    foundry._get_speaker_name = MagicMock(return_value="GM")
    foundry.chat_message.return_value = {"success": True}

    llm = MagicMock()
    llm.generate = AsyncMock(return_value={"actions": []})
    llm.remember_combat = AsyncMock()

    if dispatcher is None:
        dispatcher = MagicMock()
        dispatcher.execute_batch = AsyncMock(return_value=[])

    state = AsyncMock()
    state.get_snapshot = MagicMock(return_value="SNAP")
    state.clear_combat_snapshot = MagicMock()

    loop = CombatLoop(
        foundry=foundry,
        llm=llm,
        dispatcher=dispatcher,
        state_tracker=state,
        db=AsyncMock(),
    )
    pc = _tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True, x=0, y=0)
    rovina = _tok("t_rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False, x=5, y=0)
    ally = _tok("t_ally", "Becklin", disp=1, actorType="npc", hasPlayerOwner=False, x=10, y=0)
    foe = _tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False, x=20, y=0)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, ally, foe]
    loop._turn_order = ["t_pc", "t_rovina", "t_ally", "t_foe"]
    foundry.get_scene_tokens.return_value = [pc, rovina, ally, foe]
    return loop, rovina, pc, ally, foe


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr(settings, "llm_combat_timeout", 5)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))


@pytest.mark.asyncio
async def test_post_dispatch_item_not_found_with_no_validated_items_uses_dodge_via_real_dispatcher():
    """End-to-end check through ActionDispatcher: unvalidated non-attack spells are ignored and Dodge succeeds."""
    foundry = AsyncMock()
    foundry.get_world_info.return_value = {"modules": []}
    foundry.get_multiattack_count.return_value = {"count": 1}
    foundry.get_actors.return_value = []
    foundry._get_speaker_name = MagicMock(return_value="GM")
    foundry.chat_message.return_value = {"success": True}

    dispatcher = ActionDispatcher(foundry)
    loop, rovina, _, _, _ = _setup_loop(dispatcher=dispatcher)
    loop.foundry = foundry

    # First call (pre-turn get_attack_items) returns None so attack_with_item reaches dispatch;
    # The resolver then definitively rejects the requested item.
    get_items_calls = 0

    async def staged_execute_js(script):
        nonlocal get_items_calls
        if "wantName" in script:
            return {"result": {"ok": False, "error": "item not found", "available": ["Shield", "Mage Armor"]}}
        if "a.type === 'attack'" in script and ".map(i => i.name)" in script:
            get_items_calls += 1
            return {"result": None if get_items_calls == 1 else []}
        return {"result": None}

    foundry.execute_js.side_effect = staged_execute_js
    foundry.get_scene_tokens.return_value = loop._pc_tokens + loop._npc_tokens

    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Fire Bolt", "target_token_id": "t_foe"},
    ]}
    completed = []

    async def on_complete(ev):
        completed.append(ev)

    loop.set_turn_complete_callback(on_complete)
    await loop._process_npc_turn(rovina)

    foundry.apply_condition.assert_awaited_once_with("Actor.t_rovina", "dodging", "1 round")
    assert loop._attacks_used_this_turn["Actor.t_rovina"] == 0
    assert list(loop._round_log) == ["R1: Rovina — dodge → Actor.t_rovina"]
    assert completed[0]["actions"][0]["type"] == "apply_condition"
    assert completed[0]["actions"][0]["success"] is True


# ── Double-attack & non-definitive error guards ─────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("error_msg", [
    "RPC timeout",
    "relay down",
    "attack roll failed",
    "target token not found on active scene",
    "actor not found",
])
async def test_non_missing_item_errors_never_retry_or_dodge(error_msg):
    loop, rovina, _, _, _ = _setup_loop()
    loop.foundry.execute_js.side_effect = [
        {"result": None},
        {"result": None},
        {"result": {}},
    ]
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Fire Bolt", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [
        {"type": "attack_with_item", "item": "Fire Bolt", "success": False, "error": error_msg},
    ]

    await loop._process_npc_turn(rovina)

    assert loop.dispatcher.execute_batch.await_count == 1
    assert loop._attacks_used_this_turn["Actor.t_rovina"] == 0


@pytest.mark.asyncio
async def test_multiattack_partial_success_with_no_fallback_item_does_not_add_dodge():
    loop, rovina, _, _, _ = _setup_loop()
    loop.foundry.get_multiattack_count.return_value = {"count": 2}
    loop.foundry.execute_js.side_effect = [
        {"result": None},
        {"result": None},
        {"result": {}},
        {"result": []},  # No validated attack items left on refresh
    ]
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Quarterstaff", "target_token_id": "t_foe"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Fire Bolt", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [
        {"type": "attack_with_item", "item": "Quarterstaff", "success": True, "hit": True, "damageTotal": 4},
        {"type": "attack_with_item", "item": "Fire Bolt", "success": False, "error": "item not found"},
    ]

    await loop._process_npc_turn(rovina)

    # First attack already used the Action — do not grant a free Dodge on top.
    assert loop.dispatcher.execute_batch.await_count == 1
    assert loop._attacks_used_this_turn["Actor.t_rovina"] == 1


# ── Friendly-fire protection ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_friendly_fire_missing_item_is_blocked_and_never_substituted_against_pc_or_ally():
    loop, rovina, _, _, _ = _setup_loop()
    loop.foundry.execute_js.side_effect = [
        {"result": None},
        {"result": ["Quarterstaff"]},
        {"result": {}},
    ]
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Fire Bolt", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina",
         "item_name": "Fire Bolt", "target_token_id": "t_ally"},
    ]}

    await loop._process_npc_turn(rovina)

    loop.dispatcher.execute_batch.assert_not_awaited()
    assert loop._attacks_used_this_turn["Actor.t_rovina"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["roll", "use_save_item", "attack_with_item", "cast_spell"])
async def test_spent_action_prevents_extra_attack_or_dodge(other):
    loop, actor, *_ = _setup_loop()
    actions = [{"type": "attack_with_item"}, {"type": other}]
    results = [{"success": False, "error": "item not found"}, {"success": True}]
    assert await loop._recover_missing_item_attacks(actor, actions, results) == (actions, results)
    loop.dispatcher.execute_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_items_dodge_once_preserving_movement_and_ownership():
    loop, actor, *_ = _setup_loop()
    move = {"type": "move_token"}
    attack = {"type": "attack_with_item", "attacker_uuid": "Actor.other"}
    failure = {"success": False, "error": "item has no usable attack"}
    success = {"success": True}
    await loop._recover_missing_item_attacks(actor, [attack], [failure])
    await loop._recover_missing_item_attacks(actor, [attack], [])
    loop.dispatcher.execute_batch.assert_not_awaited()
    attack["attacker_uuid"] = actor["actorUuid"]
    loop.dispatcher.execute_batch.return_value = [success]
    actions, results = await loop._recover_missing_item_attacks(
        actor, [move, attack, attack], [success, failure, failure])
    loop.dispatcher.execute_batch.assert_awaited_once()
    assert actions[0] == move and actions[1]["condition"] == "dodging"
    assert results == [success, success]


@pytest.mark.asyncio
async def test_prompt_list_does_not_override_valid_consumable_attack():
    loop, actor, *_ = _setup_loop()
    loop.foundry.execute_js.return_value = {"result": ["Quarterstaff", None, "", "quarterstaff"]}
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": actor["actorUuid"],
         "item_name": "Alchemist's Fire", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}]
    await loop._process_npc_turn(actor)
    loop.dispatcher.execute_batch.assert_awaited_once()
    assert loop.dispatcher.execute_batch.await_args.args[0][0]["item_name"] == "Alchemist's Fire"
