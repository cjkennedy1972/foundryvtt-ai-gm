"""Regression tests for combatant classification, reinforcements, and friendly-ally allegiance.

Rehearsal bug: Rovina, a friendly (disposition=1) unowned NPC, was classified as a PC
solely because disposition >= 0, blocking combat in _wait_for_pc_input for a player owner
who did not exist.
"""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from combat.foundry_state import TOKEN_STATE
from combat.loop import CombatLoop
from config import settings
from foundry.client import FoundryClient

node = shutil.which("node")
needs_node = pytest.mark.skipif(not node, reason="node not available")
OPS_JS = Path(__file__).resolve().parent.parent / "foundry" / "playwright_ops.js"


def _tok(tid, name, *, disp=1, hp=15, uuid=None, **extra):
    tok = {
        "id": tid,
        "name": name,
        "disposition": disp,
        "actorUuid": uuid or f"Actor.{tid}",
        "hp": hp,
        **extra,
    }
    return tok


def _loop():
    foundry = AsyncMock()
    foundry.get_world_info.return_value = {"modules": []}
    foundry.execute_js.return_value = {"result": None}
    foundry.get_multiattack_count.return_value = {"count": 1}
    llm = MagicMock()
    llm.generate = AsyncMock(return_value={"actions": []})
    llm.remember_combat = AsyncMock()
    dispatcher = MagicMock()
    dispatcher.execute_batch = AsyncMock(return_value=[])
    state = AsyncMock()
    state.get_snapshot = MagicMock(return_value="SNAP")
    state.clear_combat_snapshot = MagicMock()
    return CombatLoop(
        foundry=foundry,
        llm=llm,
        dispatcher=dispatcher,
        state_tracker=state,
        db=AsyncMock(),
    )


# ── Foundry token data ──────────────────────────────────────────────────────


@needs_node
def test_token_state_exports_actor_type_and_player_ownership():
    driver = """
const pcActor = {
  uuid: "Actor.pc1", type: "character", hasPlayerOwner: true,
  statuses: new Set(), system: {attributes: {hp: {value: 24, max: 24}}}
};
const allyActor = {
  uuid: "Actor.rovina", type: "npc", hasPlayerOwner: false,
  statuses: new Set(), system: {attributes: {hp: {value: 18, max: 18}}}
};
const game = {scenes: {active: {tokens: [
  {id: "t_pc", hidden: false, actor: pcActor},
  {id: "t_ally", hidden: false, actor: allyActor},
]}}};
console.log(JSON.stringify((() => { __BODY__ })()));
"""
    out = subprocess.check_output([node, "-e", driver.replace("__BODY__", TOKEN_STATE)], timeout=10)
    data = json.loads(out)
    assert data["t_pc"]["actorType"] == "character"
    assert data["t_pc"]["hasPlayerOwner"] is True
    assert data["t_ally"]["actorType"] == "npc"
    assert data["t_ally"]["hasPlayerOwner"] is False


@needs_node
def test_playwright_get_scene_attaches_actor_type_and_ownership_to_tokens():
    ops_source = OPS_JS.read_text(encoding="utf-8")
    driver = f"""
globalThis.window = {{}};
const tokenDocs = new Map([
  ["t_pc", {{actor: {{type: "character", hasPlayerOwner: true}}}}],
  ["t_rovina", {{actor: {{type: "npc", hasPlayerOwner: false}}}}],
  ["t_prop", {{actor: null}}],
]);
const scene = {{
  name: "Vogler",
  tokens: tokenDocs,
  toObject: () => ({{
    name: "Vogler",
    tokens: [
      {{_id: "t_pc", name: "Grazen", disposition: 1}},
      {{_id: "t_rovina", name: "Rovina", disposition: 1}},
      {{_id: "t_prop", name: "Crate", disposition: 0}},
    ],
  }}),
}};
globalThis.game = {{scenes: {{active: scene, contents: [scene], find: () => scene}}}};
const init = ({ops_source});
init();
const result = window.__aigmOps.getScene({{name: "Vogler"}});
console.log(JSON.stringify(result.tokens));
"""
    out = subprocess.check_output([node, "-e", driver], timeout=10)
    tokens = {t["_id"]: t for t in json.loads(out)}
    assert tokens["t_pc"]["actorType"] == "character"
    assert tokens["t_pc"]["hasPlayerOwner"] is True
    assert tokens["t_rovina"]["actorType"] == "npc"
    assert tokens["t_rovina"]["hasPlayerOwner"] is False
    assert "actorType" not in tokens["t_prop"]
    assert "hasPlayerOwner" not in tokens["t_prop"]


def test_get_scene_tokens_preserves_actor_type_and_ownership_when_present():
    client = FoundryClient()
    client._send = AsyncMock(return_value={"tokens": [
        {"_id": "t1", "name": "Rovina", "disposition": 1, "actorType": "npc", "hasPlayerOwner": False},
        {"_id": "t2", "name": "Grazen", "disposition": 1, "actor_type": "character", "has_player_owner": True},
        {"_id": "t3", "name": "Goblin", "disposition": -1},
    ]})
    tokens = asyncio.run(client.get_scene_tokens("Vogler"))
    assert tokens[0]["actorType"] == "npc" and tokens[0]["hasPlayerOwner"] is False
    assert tokens[1]["actorType"] == "character" and tokens[1]["hasPlayerOwner"] is True
    assert "actorType" not in tokens[2] and "hasPlayerOwner" not in tokens[2]


# ── Combat start & turn dispatch classification ─────────────────────────────


@pytest.mark.parametrize("token,expected", [
    (_tok("pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True), True),
    (_tok("pc_case", "Grazen", disp=1, actorType="Character", hasPlayerOwner=True), True),
    (_tok("rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False), False),
    (_tok("dmpc", "UnownedHero", disp=1, actorType="character", hasPlayerOwner=False), False),
    (_tok("pet", "OwnedAllyNpc", disp=1, actorType="npc", hasPlayerOwner=True), True),
    (_tok("neutral", "Guard", disp=0, actorType="npc", hasPlayerOwner=False), False),
    (_tok("foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False), False),
    (_tok("charmed", "HostilePC", disp=-1, actorType="character", hasPlayerOwner=True), False),
    # Partial or null Foundry actor metadata must positively confirm actor type and player ownership.
    (_tok("partial_type_only", "UnverifiedChar", disp=1, actorType="character"), False),
    (_tok("partial_owner_only", "UnverifiedOwned", disp=1, hasPlayerOwner=True), False),
    (_tok("null_owner", "NullOwner", disp=1, actorType="character", hasPlayerOwner=None), False),
    (_tok("null_type", "NullType", disp=1, actorType=None, hasPlayerOwner=True), False),
    (_tok("both_null", "NullMeta", disp=1, actorType=None, hasPlayerOwner=None), False),
    (_tok("non_bool_owner", "StrOwner", disp=1, actorType="character", hasPlayerOwner="true"), False),
    (_tok("nested_npc", "NestedNpc", disp=1, actor={"type": "npc", "hasPlayerOwner": False}), False),
    (_tok("nested_pc", "NestedPc", disp=1, actor={"type": "character", "hasPlayerOwner": True}), True),
    # Legacy/synthetic tokens lacking all actor metadata keys keep disposition >= 0 fallback.
    (_tok("legacy_pc", "LegacyPC", disp=1), True),
    (_tok("legacy_foe", "LegacyFoe", disp=-1), False),
])
def test_is_player_controlled_matrix(token, expected):
    assert CombatLoop._is_player_controlled(token) is expected


def test_is_player_controlled_requires_explicit_metadata_when_requested():
    legacy = _tok("legacy_rovina", "Rovina", disp=1)
    assert CombatLoop._is_player_controlled(legacy, require_explicit_metadata=False) is True
    assert CombatLoop._is_player_controlled(legacy, require_explicit_metadata=True) is False


@pytest.mark.asyncio
async def test_start_combat_classifies_rovina_as_ai_ally_from_live_foundry_state():
    loop = _loop()
    loop._process_turns = AsyncMock()
    loop._fetch_initiative_order = AsyncMock(return_value=["t_rovina", "t_pc", "t_foe"])

    def fake_js(script):
        if "attributes?.hp" in script:
            return {"result": {
                "t_pc": {"actorUuid": "Actor.pc", "actorType": "character", "hasPlayerOwner": True, "hp": 25, "maxHp": 25},
                "t_rovina": {"actorUuid": "Actor.rovina", "actorType": "npc", "hasPlayerOwner": False, "hp": 18, "maxHp": 18},
                "t_foe": {"actorUuid": "Actor.foe", "actorType": "npc", "hasPlayerOwner": False, "hp": 14, "maxHp": 14},
            }}
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = fake_js
    raw_tokens = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1},
        {"id": "t_rovina", "name": "Rovina", "disposition": 1},
        {"id": "t_foe", "name": "Baaz", "disposition": -1},
    ]

    await loop.start_combat_loop(raw_tokens)

    assert [t["id"] for t in loop._pc_tokens] == ["t_pc"]
    assert [t["id"] for t in loop._npc_tokens] == ["t_rovina", "t_foe"]
    rovina = next(t for t in loop._npc_tokens if t["id"] == "t_rovina")
    assert rovina["disposition"] == 1  # friendly allegiance preserved
    init_msg = next(c.args[0] for c in loop.foundry.chat_message.await_args_list if "INITIATIVE" in c.args[0])
    assert "🛡️ Rovina" in init_msg
    assert "👤 Grazen" in init_msg
    assert "⚔️ Baaz" in init_msg


@pytest.mark.asyncio
async def test_friendly_unowned_npc_runs_ai_turn_without_blocking_for_player_input(monkeypatch):
    monkeypatch.setattr(settings, "combat_turn_gap_seconds", 0)
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]
    loop._turn_order = ["t_rovina", "t_pc"]
    loop._running = True

    seen = []

    async def npc_turn(token):
        seen.append(("npc", token["id"]))
        assert loop.awaiting_pc is None

    async def pc_turn(token):
        seen.append(("pc", token["id"]))
        loop._running = False

    loop._process_npc_turn = AsyncMock(side_effect=npc_turn)
    loop._wait_for_pc_input = AsyncMock(side_effect=pc_turn)
    loop._maybe_death_save = AsyncMock(return_value=False)
    loop._maybe_legendary_actions = AsyncMock()
    loop._check_combat_end = AsyncMock(return_value=False)
    loop._announce_current_turn = AsyncMock()
    loop._sync_foundry_combat_turn = AsyncMock()

    await loop._process_turns()

    assert seen == [("npc", "t_rovina"), ("pc", "t_pc")]


# ── Reinforcements (_admit_arrivals) ────────────────────────────────────────


@pytest.mark.asyncio
async def test_friendly_unowned_npc_reinforcement_joins_ai_controlled_side_with_friendly_allegiance():
    loop = _loop()
    loop._running = True
    loop._pc_tokens = [_tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True)]
    loop._npc_tokens = [_tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False)]
    loop._turn_order = ["t_pc", "t_foe"]

    loop.foundry.get_scene_tokens.return_value = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1},
        {"id": "t_foe", "name": "Baaz", "disposition": -1},
        {"id": "t_rovina", "name": "Rovina", "disposition": 1},
        {"id": "t_late_pc", "name": "Kael", "disposition": 1},
        {"id": "t_new_foe", "name": "Draconian", "disposition": -1},
    ]

    def fake_js(script):
        if "attributes?.hp" in script:
            return {"result": {
                "t_pc": {"actorType": "character", "hasPlayerOwner": True, "hp": 25},
                "t_foe": {"actorType": "npc", "hasPlayerOwner": False, "hp": 14},
                "t_rovina": {"actorType": "npc", "hasPlayerOwner": False, "hp": 18},
                "t_late_pc": {"actorType": "character", "hasPlayerOwner": True, "hp": 20},
                "t_new_foe": {"actorType": "npc", "hasPlayerOwner": False, "hp": 16},
            }}
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = fake_js
    assert loop.add_arrivals(["t_rovina", "t_late_pc", "t_new_foe"])
    await loop._admit_arrivals()

    assert [t["id"] for t in loop._pc_tokens] == ["t_pc", "t_late_pc"]
    assert [t["id"] for t in loop._npc_tokens] == ["t_foe", "t_rovina", "t_new_foe"]
    rovina = next(t for t in loop._npc_tokens if t["id"] == "t_rovina")
    assert rovina["disposition"] == 1
    assert loop._turn_order == ["t_pc", "t_foe", "t_rovina", "t_late_pc", "t_new_foe"]


# ── Friendly allegiance & anti-friendly-fire ────────────────────────────────


@pytest.mark.asyncio
async def test_friendly_ally_turn_context_and_friendly_fire_guard(monkeypatch):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr(settings, "llm_combat_timeout", 5)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))

    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True, x=0, y=0)
    rovina = _tok("t_rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False, x=5, y=0)
    other_ally = _tok("t_ally2", "Becklin", disp=1, actorType="npc", hasPlayerOwner=False, x=10, y=0)
    foe = _tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False, x=20, y=0)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, other_ally, foe]
    loop._turn_order = ["t_pc", "t_rovina", "t_ally2", "t_foe"]

    loop.foundry.get_multiattack_count.return_value = {"count": 3}
    # LLM erroneously tries to attack the PC and another ally alongside a valid hostile attack.
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_ally2"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_foe"},
        {"type": "use_save_item", "caster_uuid": "Actor.t_rovina", "item_name": "Wave", "target_token_ids": ["t_pc", "t_foe"]},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}, {"success": True}]

    await loop._process_npc_turn(rovina)

    ctx = loop.llm.generate.await_args.kwargs["extra_context"]
    assert "Friendly ally of the party" in ctx
    assert "[🟢 PC] Grazen" in ctx
    assert "[🟢 ALLY] Rovina" in ctx
    assert "[🟢 ALLY] Becklin" in ctx
    assert "[🔴 NPC] Baaz" in ctx

    sent = loop.dispatcher.execute_batch.await_args.args[0]
    # The save is a second action, so the turn ends with the attack.
    assert [(a["type"], a["target_token_id"]) for a in sent] == [("attack_with_item", "t_foe")]

    # Alone, the save keeps only its hostile target.
    loop.llm.generate.return_value = {"actions": [
        {"type": "use_save_item", "caster_uuid": "Actor.t_rovina", "item_name": "Wave", "target_token_ids": ["t_pc", "t_foe"]}]}
    await loop._process_npc_turn(rovina)
    sent = loop.dispatcher.execute_batch.await_args.args[0]
    assert [(a["type"], a["target_token_ids"]) for a in sent] == [("use_save_item", ["t_foe"])]


@pytest.mark.asyncio
async def test_friendly_ally_deterministic_fallback_targets_hostiles_never_players():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True, x=0, y=0)
    rovina = _tok("t_rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False, x=1, y=0)
    foe = _tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False, x=100, y=0)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]
    loop.foundry.execute_js.return_value = {"result": ["Spear"]}

    # Even though PC is distance 1 and Baaz is distance 99, Rovina must target Baaz.
    actions = await loop._deterministic_npc_actions(rovina)
    assert len(actions) == 1
    assert actions[0]["target_token_id"] == "t_foe"

    # With no hostiles left, Rovina holds position and never attacks the player.
    loop._npc_tokens = [rovina]
    assert await loop._deterministic_npc_actions(rovina) == []


# ── Combat end & XP with friendly allies ────────────────────────────────────


@pytest.mark.asyncio
async def test_victory_triggers_when_last_hostile_falls_even_if_friendly_ally_stands():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, actorType="npc", hasPlayerOwner=False, xp=100)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, actorType="npc", hasPlayerOwner=False, xp=200)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]

    loop.foundry.get_scene_tokens.return_value = [pc, rovina, {**foe, "hp": 0}]
    ended = await loop._check_combat_end()

    assert ended is True
    assert loop._outcome == "victory"
    assert list(loop._defeated) == ["t_foe"]


@pytest.mark.asyncio
async def test_fallen_friendly_ally_does_not_award_enemy_xp_or_end_combat():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, actorType="npc", hasPlayerOwner=False, xp=100)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, actorType="npc", hasPlayerOwner=False, xp=200)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]

    loop.foundry.get_scene_tokens.return_value = [pc, {**rovina, "hp": 0}, foe]
    ended = await loop._check_combat_end()

    assert ended is False
    assert loop._defeated == {}
    assert [t["id"] for t in loop._npc_tokens] == ["t_foe"]


def test_ally_grapples_and_area_saves_respect_allegiance():
    loop = _loop()
    ally = _tok("r", "Rovina", disp=1, hp=18)
    loop._npc_tokens = [ally, _tok("enemy", "Baaz", disp=-1)]
    loop._pc_tokens = [_tok("p", "Grazen", disp=1, hp=25, actorUuid="Actor.pc")]
    grapple = {"type": "grapple", "target_token_id": "enemy"}
    save = {"type": "use_save_item", "target_token_ids": ["enemy"]}
    dodge = {"type": "dodge"}
    assert loop._filter_friendly_fire(ally, [
        {"type": "grapple", "target_uuid": "Actor.pc"},
        {"type": "grapple", "target_token_id": "grazen"},
        {"type": "use_save_item", "target_token_ids": ["p", "r"]},
        grapple, save, dodge,
    ]) == [grapple, save, dodge]


# ── Partial metadata refetch & failure safety ───────────────────────────────


@pytest.mark.asyncio
async def test_start_combat_refetches_partial_metadata_and_classifies_accurately():
    loop = _loop()
    loop._process_turns = AsyncMock()
    loop._fetch_initiative_order = AsyncMock(return_value=["t_pc", "t_pet", "t_foe"])
    token_state_calls = 0

    def fake_js(script):
        nonlocal token_state_calls
        if "attributes?.hp" in script:
            token_state_calls += 1
            return {"result": {
                "t_pc": {"actorUuid": "Actor.pc", "actorType": "character", "hasPlayerOwner": True, "hp": 25},
                "t_pet": {"actorUuid": "Actor.pet", "actorType": "npc", "hasPlayerOwner": True, "hp": 12},
                "t_foe": {"actorUuid": "Actor.foe", "actorType": "npc", "hasPlayerOwner": False, "hp": 14},
            }}
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = fake_js
    # Tokens already have HP AND partial metadata (missing the other key).
    partial_tokens = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1, "hp": 25, "actorType": "character"},
        {"id": "t_pet", "name": "Owl", "disposition": 1, "hp": 12, "hasPlayerOwner": True},
        {"id": "t_foe", "name": "Baaz", "disposition": -1, "hp": 14, "actorType": "npc", "hasPlayerOwner": False},
    ]

    await loop.start_combat_loop(partial_tokens)

    assert token_state_calls == 1
    assert [t["id"] for t in loop._pc_tokens] == ["t_pc", "t_pet"]
    assert [t["id"] for t in loop._npc_tokens] == ["t_foe"]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_hp", [False, True])
async def test_start_combat_prevents_rovina_waiting_when_token_state_fails(monkeypatch, with_hp):
    monkeypatch.setattr(settings, "combat_turn_gap_seconds", 0)
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    loop = _loop()
    loop._fetch_initiative_order = AsyncMock(return_value=["t_rovina", "t_foe"])

    def failing_js(script):
        if "attributes?.hp" in script:
            raise RuntimeError("relay timeout")
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = failing_js
    loop.foundry.get_actors = AsyncMock(side_effect=RuntimeError("actors unavailable"))

    raw_tokens = [
        {"id": "t_rovina", "name": "Rovina", "disposition": 1, **({"hp": 18} if with_hp else {})},
        {"id": "t_foe", "name": "Baaz", "disposition": -1, **({"hp": 14} if with_hp else {})},
    ]

    raw_tokens.append(_tok("pc", "Grazen"))
    loop._process_turns = AsyncMock()
    with pytest.raises(ValueError, match="Grazen.*cannot verify"):
        await loop.start_combat_loop(raw_tokens)
    loop._process_turns.assert_not_awaited()
    assert not loop.is_running


@pytest.mark.asyncio
async def test_start_combat_falls_back_to_get_actors_when_token_state_fails():
    loop = _loop()
    loop._process_turns = AsyncMock()
    loop._fetch_initiative_order = AsyncMock(return_value=["t_pc", "t_rovina", "t_foe"])

    def failing_js(script):
        if "attributes?.hp" in script:
            raise RuntimeError("TOKEN_STATE failed")
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = failing_js
    loop.foundry.get_actors = AsyncMock(return_value=[
        {"uuid": "Actor.pc", "name": "Grazen", "type": "character", "has_player_owner": True},
        {"uuid": "Actor.rovina", "name": "Rovina", "type": "npc", "has_player_owner": False},
        {"uuid": "Actor.foe", "name": "Baaz", "type": "npc", "has_player_owner": False},
    ])

    raw_tokens = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1, "actorUuid": "Actor.pc", "hp": 25},
        {"id": "t_rovina", "name": "Rovina", "disposition": 1, "actorUuid": "Actor.rovina", "hp": 18},
        {"id": "t_foe", "name": "Baaz", "disposition": -1, "actorUuid": "Actor.foe", "hp": 14},
    ]

    await loop.start_combat_loop(raw_tokens)

    assert [t["id"] for t in loop._pc_tokens] == ["t_pc"]
    assert [t["id"] for t in loop._npc_tokens] == ["t_rovina", "t_foe"]


@pytest.mark.asyncio
async def test_start_combat_does_not_classify_missing_metadata_token_as_pc_in_foundry_scene():
    loop = _loop()
    loop._process_turns = AsyncMock()
    loop._fetch_initiative_order = AsyncMock(return_value=["t_pc", "t_prop", "t_foe"])

    def fake_js(script):
        if "attributes?.hp" in script:
            return {"result": {
                "t_pc": {"actorUuid": "Actor.pc", "actorType": "character", "hasPlayerOwner": True, "hp": 25},
                "t_prop": {"actorUuid": "Actor.prop", "hp": 10},  # Foundry actor entry missing type/owner
                "t_foe": {"actorUuid": "Actor.foe", "actorType": "npc", "hasPlayerOwner": False, "hp": 14},
            }}
        return {"result": {"ok": True}}

    loop.foundry.execute_js.side_effect = fake_js
    loop.foundry.get_actors = AsyncMock(return_value=[])
    raw_tokens = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1},
        {"id": "t_prop", "name": "Rovina", "disposition": 1},
        {"id": "t_foe", "name": "Baaz", "disposition": -1},
    ]

    with pytest.raises(ValueError, match="Rovina.*cannot verify"):
        await loop.start_combat_loop(raw_tokens)


@pytest.mark.asyncio
async def test_admit_arrivals_prevents_rovina_waiting_on_token_state_failure():
    loop = _loop()
    loop._running = True
    loop._pc_tokens = [_tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True)]
    loop._npc_tokens = [_tok("t_foe", "Baaz", disp=-1, actorType="npc", hasPlayerOwner=False)]
    loop._turn_order = ["t_pc", "t_foe"]

    loop.foundry.get_scene_tokens.return_value = [
        {"id": "t_pc", "name": "Grazen", "disposition": 1, "hp": 25},
        {"id": "t_foe", "name": "Baaz", "disposition": -1, "hp": 14},
        {"id": "t_rovina", "name": "Rovina", "disposition": 1, "hp": 18},
    ]
    loop.foundry.execute_js.side_effect = lambda s: (
        (_ for _ in ()).throw(RuntimeError("TOKEN_STATE down"))
        if "attributes?.hp" in s
        else {"result": {"ok": True}}
    )
    loop.foundry.get_actors = AsyncMock(return_value=[])

    assert loop.add_arrivals(["t_rovina"])
    await loop._admit_arrivals()

    assert [t["id"] for t in loop._pc_tokens] == ["t_pc"]
    assert [t["id"] for t in loop._npc_tokens] == ["t_foe"]
    assert loop._arrivals == ["t_rovina"]


# ── Alias resolution, harmful actions, healing, and downed protection ───────


def test_friendly_fire_guard_resolves_casefold_uuid_tails_names_and_unlinked_actors():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.PcOne", actorType="character", hasPlayerOwner=True)
    german_ally = _tok("t_str", "Straße", disp=1, hp=18, uuid="", actorId="StrActor", actorType="npc", hasPlayerOwner=False)
    ally_guard = _tok(
        "t_ally_g", "Town Guard", disp=1, hp=16,
        uuid="Scene.s1.Token.t_ally_g.Actor.guardProto", actorId="guardProto",
        actorType="npc", hasPlayerOwner=False,
    )
    foe_guard = _tok(
        "t_foe_g", "Traitor Guard", disp=-1, hp=16,
        uuid="Scene.s1.Token.t_foe_g.Actor.guardProto", actorId="guardProto",
        actorType="npc", hasPlayerOwner=False,
    )
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, german_ally, ally_guard, foe_guard]

    blocked = [
        {"type": "attack_with_item", "target_token_id": "T_PC"},
        {"type": "attack_with_item", "target_token_id": "actor.pcone"},
        {"type": "attack_with_item", "target_token_id": "pcone"},
        {"type": "attack_with_item", "target_token_id": "PCONE"},
        {"type": "attack_with_item", "target_token_id": "Scene.other.Actor.PcOne"},
        {"type": "attack_with_item", "target_token_id": "  GRAZEN  "},
        {"type": "attack_with_item", "target_token_id": "STRASSE"},
        {"type": "attack_with_item", "target_token_id": "stractor"},
        {"type": "attack_with_item", "target_token_id": "Scene.s1.Token.t_ally_g.Actor.guardProto"},
        {"type": "attack_with_item", "target_token_id": "SCENE.S1.TOKEN.T_ALLY_G"},
        {"type": "attack_with_item", "target_token_id": "Token.t_ally_g"},
        # Ambiguous base actor shared by friendly & hostile unlinked tokens must fail safe.
        {"type": "attack_with_item", "target_token_id": "Actor.guardProto"},
        {"type": "attack_with_item", "target_token_id": "guardProto"},
        # Hybrid spoof with hostile token prefix but PC actor tail must still be blocked.
        {"type": "attack_with_item", "target_token_id": "Scene.s1.Token.t_foe_g.Actor.PcOne"},
    ]
    allowed = [
        {"type": "attack_with_item", "target_token_id": "t_foe_g"},
        {"type": "attack_with_item", "target_token_id": "Scene.s1.Token.t_foe_g.Actor.guardProto"},
        {"type": "attack_with_item", "target_token_id": "Scene.s1.Token.t_foe_g"},
        {"type": "attack_with_item", "target_token_id": "Traitor Guard"},
    ]

    assert loop._filter_friendly_fire(rovina, blocked + allowed) == allowed


def test_friendly_fire_guard_blocks_harmful_update_hp_env_save_and_conditions_while_allowing_healing():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc1", actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.baaz", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]

    heal_pc = {"type": "update_hp", "actor_uuid": "Actor.pc1", "damage": -8}
    temp_hp_pc = {"type": "update_hp", "actor_uuid": "pc1", "damage": -5, "hp_path": "hp.temp"}
    zero_hp = {"type": "update_hp", "actor_uuid": "Grazen", "damage": 0}
    dmg_foe = {"type": "update_hp", "actor_uuid": "Actor.baaz", "damage": 10}
    buff_pc = {"type": "apply_condition", "actor_uuid": "Actor.pc1", "condition": "blessed"}
    invis_pc = {"type": "apply_condition", "actor_uuid": "pc1", "condition": "Invisible"}
    debuff_foe = {"type": "apply_condition", "actor_uuid": "Actor.baaz", "condition": "poisoned"}
    recover_exh = {"type": "set_exhaustion", "actor_uuid": "Actor.pc1", "delta": -1}
    foe_exh = {"type": "set_exhaustion", "actor_uuid": "Actor.baaz", "delta": 1}

    actions = [
        # Blocked harmful actions on PC / ally
        {"type": "update_hp", "actor_uuid": "Actor.pc1", "damage": 8},
        {"type": "update_hp", "actor_uuid": "pc1", "damage": 5, "hp_path": "hp.temp"},
        {"type": "update_hp", "actor_uuid": "Grazen", "damage": 3},
        {"type": "environmental_save", "ability": "dexterity", "dc": 14, "target_token_ids": ["t_pc", "t_rovina"]},
        {"type": "apply_condition", "actor_uuid": "Actor.pc1", "condition": "Poisoned"},
        {"type": "apply_condition", "actor_uuid": "grazen", "condition": "frightened"},
        {"type": "apply_condition", "actor_uuid": "t_rovina", "condition": "heavily encumbered"},
        {"type": "set_exhaustion", "actor_uuid": "pc1", "delta": 1},
        # Partial strip on environmental_save keeps hostile
        {"type": "environmental_save", "ability": "constitution", "dc": 13, "target_token_ids": ["pc1", "t_foe"]},
        # Allowed healing, buffs, and hostile actions
        heal_pc, temp_hp_pc, zero_hp, dmg_foe, buff_pc, invis_pc, debuff_foe, recover_exh, foe_exh,
    ]

    result = loop._filter_friendly_fire(rovina, actions)
    assert result == [
        {"type": "environmental_save", "ability": "constitution", "dc": 13, "target_token_ids": ["t_foe"]},
        heal_pc, temp_hp_pc, zero_hp, dmg_foe, buff_pc, invis_pc, debuff_foe, recover_exh, foe_exh,
    ]


def test_friendly_fire_guard_protects_downed_pcs_and_downed_allies_while_allowing_healing():
    loop = _loop()
    downed_pc = _tok("t_pc", "Grazen", disp=1, hp=0, uuid="Actor.pc1", actorType="character", hasPlayerOwner=True)
    downed_ally = _tok("t_becklin", "Becklin", disp=1, hp=0, uuid="Actor.becklin", actorType="npc", hasPlayerOwner=False)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.baaz", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = []
    loop._dead_pc_tokens = {"t_pc": downed_pc}
    loop._downed_friendly_tokens = {"t_becklin": downed_ally}
    loop._npc_tokens = [rovina, foe]

    heal_pc = {"type": "update_hp", "actor_uuid": "Actor.pc1", "damage": -7}
    heal_ally = {"type": "update_hp", "actor_uuid": "becklin", "damage": -6}
    stabilize_pc = {"type": "apply_condition", "actor_uuid": "Actor.pc1", "condition": "stable"}
    hit_foe = {"type": "attack_with_item", "target_token_id": "t_foe"}

    actions = [
        {"type": "attack_with_item", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "target_token_id": "t_becklin"},
        {"type": "grapple", "target_uuid": "pc1"},
        {"type": "update_hp", "actor_uuid": "Grazen", "damage": 4},
        {"type": "update_hp", "actor_uuid": "Actor.becklin", "damage": 4},
        {"type": "apply_condition", "actor_uuid": "t_pc", "condition": "prone"},
        {"type": "apply_condition", "actor_uuid": "Becklin", "condition": "poisoned"},
        {"type": "use_save_item", "target_token_ids": ["t_pc", "t_becklin", "t_foe"]},
        {"type": "environmental_save", "ability": "dexterity", "dc": 12, "target_token_ids": ["pc1", "becklin"]},
        heal_pc, heal_ally, stabilize_pc, hit_foe,
    ]

    result = loop._filter_friendly_fire(rovina, actions)
    assert result == [
        {"type": "use_save_item", "target_token_ids": ["t_foe"]},
        heal_pc, heal_ally, stabilize_pc, hit_foe,
    ]


# ── Downed friendly NPC tracking & initiative restoration ───────────────────


@pytest.mark.asyncio
async def test_downed_friendly_npc_is_tracked_pruned_and_restored_to_initiative_after_healing():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc", actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False, xp=100)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.foe", actorType="npc", hasPlayerOwner=False, xp=200)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]
    loop._turn_order = ["t_pc", "t_rovina", "t_foe"]

    # Rovina drops to 0 HP.
    loop.foundry.get_scene_tokens.return_value = [pc, {**rovina, "hp": 0}, foe]
    ended = await loop._check_combat_end()
    assert ended is False
    assert loop._defeated == {}
    assert [t["id"] for t in loop._npc_tokens] == ["t_foe"]
    assert "t_rovina" in loop._downed_friendly_tokens

    # Re-anchoring prunes downed Rovina out of active turn order.
    loop._reanchor_turn_index("t_foe", 2)
    assert loop._turn_order == ["t_pc", "t_foe"]

    # Still at 0 HP on next check -> stays tracked, stays out of active list.
    assert await loop._check_combat_end() is False
    assert "t_rovina" in loop._downed_friendly_tokens
    assert "t_rovina" not in loop._turn_order

    # Healing Word restores Rovina above 0 HP (even if live token omits metadata fields).
    healed_live = {"id": "t_rovina", "name": "Rovina", "hp": 8}
    loop.foundry.get_scene_tokens.return_value = [pc, healed_live, foe]
    assert await loop._check_combat_end() is False

    assert "t_rovina" not in loop._downed_friendly_tokens
    assert "t_rovina" in loop._turn_order
    restored = next(t for t in loop._npc_tokens if t["id"] == "t_rovina")
    assert restored["hp"] == 8
    assert restored["disposition"] == 1
    assert restored["actorUuid"] == "Actor.rovina"
    assert restored["actorType"] == "npc"
    assert restored["hasPlayerOwner"] is False


@pytest.mark.asyncio
async def test_downed_friendly_npc_rejoins_and_acts_in_process_turns(monkeypatch):
    monkeypatch.setattr(settings, "combat_turn_gap_seconds", 0)
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc", actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.foe", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe]
    loop._turn_order = ["t_foe", "t_rovina", "t_pc"]
    loop._running = True

    hp = {"t_pc": 25, "t_rovina": 18, "t_foe": 14}
    loop.foundry.get_scene_tokens.side_effect = lambda: [
        {**pc, "hp": hp["t_pc"]},
        {**rovina, "hp": hp["t_rovina"]},
        {**foe, "hp": hp["t_foe"]},
    ]

    acted = []

    async def npc_turn(token):
        acted.append(token["id"])
        if token["id"] == "t_foe" and len(acted) == 1:
            hp["t_rovina"] = 0  # Foe downs Rovina before her turn
        elif token["id"] == "t_rovina":
            loop._running = False  # Rovina acted again after being healed!

    async def pc_turn(token):
        acted.append(token["id"])
        hp["t_rovina"] = 9  # PC heals Rovina back up

    loop._process_npc_turn = AsyncMock(side_effect=npc_turn)
    loop._wait_for_pc_input = AsyncMock(side_effect=pc_turn)
    loop._maybe_death_save = AsyncMock(return_value=False)
    loop._maybe_legendary_actions = AsyncMock()
    loop._maybe_lair_actions = AsyncMock()
    loop._announce_current_turn = AsyncMock()
    loop._sync_foundry_combat_turn = AsyncMock()

    await loop._process_turns()

    # Round 1: foe downs Rovina (skipped/pruned), PC heals Rovina -> Rovina restored & acts!
    assert acted[:2] == ["t_foe", "t_pc"]
    assert "t_rovina" in acted
    assert "t_rovina" in loop._turn_order


# ── Filter before attack cap ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_friendly_fire_filtered_before_multiattack_cap(monkeypatch):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr(settings, "llm_combat_timeout", 5)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))

    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, actorType="npc", hasPlayerOwner=False)
    foe1 = _tok("t_foe1", "Baaz 1", disp=-1, actorType="npc", hasPlayerOwner=False)
    foe2 = _tok("t_foe2", "Baaz 2", disp=-1, actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, foe1, foe2]
    loop._turn_order = ["t_rovina", "t_pc", "t_foe1", "t_foe2"]

    # Attack cap is 1: illegal PC attack comes FIRST, valid hostile attacks come AFTER.
    loop.foundry.get_multiattack_count.return_value = {"count": 1}
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_foe1"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.t_rovina", "item_name": "Spear", "target_token_id": "t_foe2"},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}]

    await loop._process_npc_turn(rovina)

    sent = loop.dispatcher.execute_batch.await_args.args[0]
    assert len(sent) == 1
    assert sent[0]["target_token_id"] == "t_foe1"


@pytest.mark.asyncio
async def test_legendary_action_filters_friendly_fire_before_single_action_cap():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc", actorType="character", hasPlayerOwner=True)
    legend_ally = _tok("t_ally", "Silver Dragon", disp=1, hp=90, uuid="Actor.dragon", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.foe", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [legend_ally, foe]

    loop.foundry.execute_js.return_value = {"result": {"value": 3, "max": 3}}
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.dragon", "item_name": "Claw", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.dragon", "item_name": "Claw", "target_token_id": "t_foe"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.dragon", "item_name": "Tail", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}]

    await loop._maybe_legendary_actions(foe)

    sent = loop.dispatcher.execute_batch.await_args.args[0]
    assert len(sent) == 1
    assert sent[0]["item_name"] == "Claw" and sent[0]["target_token_id"] == "t_foe"


# ── No-PC fight end conditions ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_pc_fight_ends_in_defeat_when_last_friendly_ally_falls():
    loop = _loop()
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, actorType="npc", hasPlayerOwner=False)
    becklin = _tok("t_becklin", "Becklin", disp=1, hp=22, actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = []
    loop._npc_tokens = [rovina, becklin, foe]

    # First ally falls -> fight continues because Becklin still stands.
    loop.foundry.get_scene_tokens.return_value = [{**rovina, "hp": 0}, becklin, foe]
    assert await loop._check_combat_end() is False
    assert "t_rovina" in loop._downed_friendly_tokens

    # Last ally falls -> no-PC fight ends in defeat.
    loop.foundry.get_scene_tokens.return_value = [{**rovina, "hp": 0}, {**becklin, "hp": 0}, foe]
    assert await loop._check_combat_end() is True
    assert loop._outcome == "defeat"
    assert set(loop._downed_friendly_tokens) == {"t_rovina", "t_becklin"}


@pytest.mark.asyncio
async def test_no_pc_fight_ends_in_victory_when_last_hostile_falls():
    loop = _loop()
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, actorType="npc", hasPlayerOwner=False, xp=200)
    loop._pc_tokens = []
    loop._npc_tokens = [rovina, foe]

    loop.foundry.get_scene_tokens.return_value = [rovina, {**foe, "hp": 0}]
    assert await loop._check_combat_end() is True
    assert loop._outcome == "victory"
    assert list(loop._defeated) == ["t_foe"]


# ── Neutral NPC guard & degraded mode ───────────────────────────────────────


@pytest.mark.asyncio
async def test_neutral_npc_prompt_and_guard_block_harm_to_pcs_and_allies(monkeypatch):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr(settings, "llm_combat_timeout", 5)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))

    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc", actorType="character", hasPlayerOwner=True)
    downed_pc = _tok("t_pc2", "Kael", disp=1, hp=0, uuid="Actor.kael", actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, uuid="Actor.rovina", actorType="npc", hasPlayerOwner=False)
    neutral = _tok("t_guard", "Town Guard", disp=0, hp=16, uuid="Actor.guard", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.foe", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._dead_pc_tokens = {"t_pc2": downed_pc}
    loop._npc_tokens = [rovina, neutral, foe]
    loop._turn_order = ["t_guard", "t_pc", "t_rovina", "t_foe"]

    loop.foundry.get_multiattack_count.return_value = {"count": 1}
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.guard", "item_name": "Halberd", "target_token_id": "t_pc"},
        {"type": "update_hp", "actor_uuid": "Actor.rovina", "damage": 6},
        {"type": "apply_condition", "actor_uuid": "kael", "condition": "stunned"},
        {"type": "environmental_save", "ability": "dexterity", "dc": 12, "target_token_ids": ["t_pc", "t_foe"]},
        {"type": "attack_with_item", "attacker_uuid": "Actor.guard", "item_name": "Halberd", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}, {"success": True}]

    await loop._process_npc_turn(neutral)

    ctx = loop.llm.generate.await_args.kwargs["extra_context"]
    assert "Neutral combatant — never attack [🟢 PC] or [🟢 ALLY] combatants" in ctx
    assert "unprovoked" not in ctx
    assert "[🟡 NEUTRAL] Town Guard" in ctx

    sent = loop.dispatcher.execute_batch.await_args.args[0]
    # One action a turn: the save came first, so the attack is dropped.
    assert [(a["type"], a["target_token_ids"]) for a in sent] == [("environmental_save", ["t_foe"])]

    # Hostile NPCs are NOT restricted from attacking PCs or friendly allies.
    hostile_attack = {"type": "attack_with_item", "target_token_id": "t_pc"}
    assert loop._filter_friendly_fire(foe, [hostile_attack]) == [hostile_attack]


@pytest.mark.asyncio
async def test_neutral_npc_legendary_action_includes_allegiance_note_and_guard():
    loop = _loop()
    pc = _tok("t_pc", "Grazen", disp=1, hp=25, uuid="Actor.pc", actorType="character", hasPlayerOwner=True)
    neutral = _tok("t_warden", "Stone Warden", disp=0, hp=80, uuid="Actor.warden", actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, uuid="Actor.foe", actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [neutral, foe]

    loop.foundry.execute_js.return_value = {"result": {"value": 2, "max": 2}}
    loop.llm.generate.return_value = {"actions": [
        {"type": "attack_with_item", "attacker_uuid": "Actor.warden", "item_name": "Slam", "target_token_id": "t_pc"},
        {"type": "attack_with_item", "attacker_uuid": "Actor.warden", "item_name": "Slam", "target_token_id": "t_foe"},
    ]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}]

    await loop._maybe_legendary_actions(foe)

    ctx = loop.llm.generate.await_args.kwargs["extra_context"]
    assert "Neutral combatant — never attack [🟢 PC] or [🟢 ALLY] combatants" in ctx
    sent = loop.dispatcher.execute_batch.await_args.args[0]
    assert len(sent) == 1 and sent[0]["target_token_id"] == "t_foe"


@pytest.mark.asyncio
async def test_degraded_mode_friendly_and_neutral_npcs_target_only_hostiles():
    loop = _loop()
    loop._degraded_mode = True
    loop._is_budget_available = AsyncMock(return_value=False)

    pc = _tok("t_pc", "Grazen", disp=1, hp=25, x=0, y=0, actorType="character", hasPlayerOwner=True)
    rovina = _tok("t_rovina", "Rovina", disp=1, hp=18, x=1, y=0, actorType="npc", hasPlayerOwner=False)
    neutral = _tok("t_guard", "Town Guard", disp=0, hp=16, x=2, y=0, actorType="npc", hasPlayerOwner=False)
    foe = _tok("t_foe", "Baaz", disp=-1, hp=14, x=50, y=0, actorType="npc", hasPlayerOwner=False)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [rovina, neutral, foe]
    loop.foundry.execute_js.return_value = {"result": ["Spear"]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}]

    await loop._process_npc_turn(rovina)
    assert loop.dispatcher.execute_batch.await_args.args[0][0]["target_token_id"] == "t_foe"

    loop.dispatcher.execute_batch.reset_mock()
    await loop._process_npc_turn(neutral)
    assert loop.dispatcher.execute_batch.await_args.args[0][0]["target_token_id"] == "t_foe"

    # When no hostiles remain, neither friendly nor neutral NPC attacks PCs/allies in degraded mode.
    loop._npc_tokens = [rovina, neutral]
    loop.dispatcher.execute_batch.reset_mock()
    await loop._process_npc_turn(rovina)
    await loop._process_npc_turn(neutral)
    loop.dispatcher.execute_batch.assert_not_awaited()
    loop.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_actor_fallback_matches_unlinked_ids_and_rejects_ambiguous_names():
    loop = _loop()
    pc = {"uuid": "Actor.G", "id": "G", "name": "Grazen", "type": "character", "has_player_owner": True}
    npc = {"id": "R", "name": "Rovina", "type": "npc", "hasPlayerOwner": False}
    loop.foundry.get_actors = AsyncMock(return_value=[
        None, pc, npc, {"name": "Guard"}, {"name": "Guard"}, {"id": "prop"},
    ])
    complete = {"actor": {"type": "character", "hasPlayerOwner": True}}
    tokens = [complete, {"actorUuid": "Scene.s.Token.t.Actor.g"}, {"actorId": "R"},
              {"name": "GRAZEN", "actorType": "character"}, {"actor_uuid": None, "name": "Guard"},
              {"actorId": "missing"}, {"actorId": "prop"}, {"actorUuid": "Actor.R", "hasPlayerOwner": False},
              {"actor": {}, "actorUuid": "Actor.unknown"}]
    result = await loop._enrich_actor_metadata_from_actors(tokens)
    assert result[0] == complete
    assert result[1]["hasPlayerOwner"] and result[3]["hasPlayerOwner"]
    assert result[2]["hasPlayerOwner"] is False and result[7]["actorType"] == "npc"
    assert result[4:7] == tokens[4:7] and result[8] == tokens[8]


@pytest.mark.asyncio
async def test_legacy_actor_lookup_and_unavailable_fallback():
    loop = _loop()
    tokens = [{"actorId": "r"}]
    loop.foundry.get_actors = None
    assert await loop._enrich_actor_metadata_from_actors(tokens) == tokens

    async def legacy():
        return [{"id": "r", "type": "npc", "hasPlayerOwner": False}]

    loop.foundry.get_actors = legacy
    assert (await loop._enrich_actor_metadata_from_actors(tokens))[0]["actorType"] == "npc"
    loop.foundry.get_actors = AsyncMock(side_effect=[TypeError(), ConnectionError()])
    assert await loop._enrich_actor_metadata_from_actors(tokens) == tokens


def test_masked_actor_and_unresolved_targets_are_safe():
    loop = _loop()
    loop._pc_tokens = [_tok("p", "Masked Knight", actorName="Grazen")]
    loop._npc_tokens = [_tok("e", "Enemy", disp=-1, actorName="Baaz")]
    ally = _tok("r", "Rovina")
    actions = [{"type": "update_hp", "damage": 8, "actor_uuid": name}
               for name in ("Grazen", "Unknown", "Baaz", "Scene.s.Token.e")]
    assert loop._filter_friendly_fire(ally, actions) == actions[2:]


@pytest.mark.asyncio
@pytest.mark.parametrize("healed", [True, False])
async def test_last_stable_pc_can_be_rescued_by_standing_ally(healed):
    loop = _loop()
    pc = _tok("p", "Grazen", hp=0)
    ally = _tok("r", "Rovina", hp=12)
    foe = _tok("b", "Baaz", disp=-1)
    loop._pc_tokens = [pc]
    loop._npc_tokens = [ally, foe]
    loop.foundry.execute_js.return_value = {"result": {"isStable": True}}
    loop.foundry.get_scene_tokens.return_value = [pc, ally, foe]
    assert not await loop._check_combat_end()
    assert "p" in loop._dead_pc_tokens and not loop._pc_tokens
    loop.foundry.get_scene_tokens.return_value = [dict(pc, hp=4 if healed else 0), dict(ally, hp=0), foe]
    assert await loop._check_combat_end() is (not healed)
    if healed:
        assert [t["id"] for t in loop._pc_tokens] == ["p"]
    else:
        assert loop._outcome == "defeat"
