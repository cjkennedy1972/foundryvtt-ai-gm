"""End a fight against mocked Foundry tokens, including the persistent XP write."""
import asyncio
import json
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from combat.loop import CombatLoop


def fight():
    foundry, llm, dispatcher, state, db = (AsyncMock() for _ in range(5))
    loop = CombatLoop(foundry, llm, dispatcher, state, db)
    state.get_snapshot = MagicMock(return_value="Board")
    state.clear_combat_snapshot = MagicMock()
    db.get_active_session_info.return_value = None
    llm.generate.return_value = {"actions": [{"type": "narrate", "text": "The gate stands open."},
                                              {"type": "generate_treasure", "cr": 30},
                                              {"type": "generate_treasure", "cr": 30},
                                              {"type": "update_hp", "amount": 55}]}
    loop._pc_tokens = [{"id": "p", "name": "Aria", "hp": 12, "actorUuid": "Actor.p", "disposition": 1}]
    loop._npc_tokens = [{"id": "g", "name": "Guard", "hp": 8, "xp": 50, "cr": 0.25, "disposition": -1}]
    loop._turn_order = ["p", "g"]
    loop._running = True
    foundry.get_scene_tokens.return_value = loop._pc_tokens + loop._npc_tokens
    foundry.execute_js.return_value = {"result": None}
    loop._round_log.append("R1: Aria struck the guard at the gate.")
    return loop


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["surrender", "flee"])
async def test_living_foe_can_exit_without_an_attack_or_a_death(decision, monkeypatch):
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))
    loop = fight()
    loop.llm.generate.side_effect = [
        {"exit": decision, "actions": [{"type": "attack_with_item"}]},
        RuntimeError("LLM down"),
    ]
    await loop._process_npc_turn(loop._npc_tokens[0])
    assert await loop._check_combat_end()
    await loop._end_combat()
    loop.dispatcher.execute_batch.assert_not_awaited()
    prompt = loop.llm.generate.await_args.kwargs["user_message"]
    assert decision in prompt and "at the gate" in prompt
    assert decision in loop.foundry.chat_message.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_defeat_no_xp_or_loot_and_no_forced_death():
    loop = fight()
    loop.foundry.get_scene_tokens.return_value = [dict(loop._pc_tokens[0], hp=0), *loop._npc_tokens]
    loop.foundry.execute_js.return_value = {"result": {"isStable": True}}
    assert await loop._check_combat_end()
    await loop._end_combat()
    prompt = loop.llm.generate.await_args.kwargs["user_message"]
    assert "defeat" in prompt and "death" in prompt and "at the gate" in prompt
    loop.dispatcher.execute_batch.assert_not_awaited()
    assert not any("updateDocuments" in c.args[0] for c in loop.foundry.execute_js.await_args_list)


@pytest.mark.asyncio
async def test_victory_remembers_all_rounds_awards_once_and_allows_one_real_loot_action():
    loop = fight()
    loop._npc_tokens.append({"id": "g2", "name": "Guard", "hp": 8, "xp": 100, "cr": 0.5})
    loop.foundry.get_scene_tokens.return_value = [*loop._pc_tokens, dict(loop._npc_tokens[0], hp=0), loop._npc_tokens[1]]
    assert not await loop._check_combat_end()
    loop.foundry.get_scene_tokens.return_value = [*loop._pc_tokens, dict(loop._npc_tokens[0], hp=0)]
    assert await loop._check_combat_end()
    loop.foundry.execute_js.return_value = {"result": {"share": 150, "names": ["Aria"]}}
    loop.dispatcher.execute_batch.return_value = [{
        "type": "generate_treasure", "success": True,
        "treasure": {"gold": 21, "gems": [{"name": "Jasper"}], "magical_items": [{"name": "Moonblade"}]},
    }]
    await asyncio.gather(loop._end_combat(), loop._end_combat())
    loop.llm.generate.assert_awaited_once()
    prompt = loop.llm.generate.await_args.kwargs["user_message"]
    assert "victory" in prompt and "Guard" in prompt and "at the gate" in prompt
    assert "gate stands open" in loop.llm.remember_combat.await_args.args[0]
    assert sum("updateDocuments" in c.args[0] for c in loop.foundry.execute_js.await_args_list) == 1
    chat = " ".join(c.args[0] for c in loop.foundry.chat_message.await_args_list)
    assert "gate stands open" in chat and "150 XP" in chat and "Aria" in chat
    assert "21 gp" in chat and "Jasper" in chat and "Moonblade" in chat
    loop.dispatcher.execute_batch.assert_awaited_once_with([
        {"type": "generate_treasure", "cr": 0.5, "source": "model_turn"}])


@pytest.mark.asyncio
async def test_uncertain_xp_write_is_never_replayed_and_does_not_claim_award():
    loop = fight()
    loop.foundry.get_scene_tokens.return_value = [*loop._pc_tokens, dict(loop._npc_tokens[0], hp=0)]
    assert await loop._check_combat_end()
    loop.foundry.execute_js.side_effect = TimeoutError()
    loop.llm.generate.side_effect = RuntimeError()
    await loop._end_combat()
    await loop._end_combat()
    assert sum("updateDocuments" in c.args[0] for c in loop.foundry.execute_js.await_args_list) == 1
    text = loop.foundry.chat_message.await_args.args[0].lower()
    assert "victory" in text and "xp" not in text


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_xp_batches_unique_player_sheets_and_marks_each_in_the_same_write():
    from combat.foundry_state import award_xp

    body = award_xp("fight", ["p", "copy", "p2", "ally"], 151)
    driver = """
const pc = id => ({id, name: id, type: "character", hasPlayerOwner: true, flags: {},
                   system: {details: {xp: {value: 10}}}});
const a = pc("Aria"), b = pc("Bo"), ally = {...pc("Minion"), type:"npc"};
const actors = new Map([a,b,ally].map(a => [a.id, a]));
const tokens = new Map([["p", {actor:a}], ["copy", {actor:a}], ["p2", {actor:b}], ["ally", {actor:ally}]]);
const game = {combat:{id:"fight"}, scenes:{active:{tokens}}, actors};
let writes = 0;
const Actor = {updateDocuments: async changes => {
  writes++;
  for (const change of changes) {
    const a = actors.get(change._id);
    a.system.details.xp.value = change["system.details.xp.value"];
    a.flags.world = {aiGmXpEncounter: change["flags.world.aiGmXpEncounter"]};
  }
}};
async function award() { __BODY__ }
(async () => {
  await award(); await award();
  console.log(JSON.stringify([writes, ...[a,b,ally].map(a => a.system.details.xp.value)]));
})();
"""
    result = subprocess.check_output(["node", "-e", driver.replace("__BODY__", body)], timeout=10)
    assert json.loads(result) == [1, 85, 85, 10]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_scene_snapshot_uses_the_synthetic_actor_and_current_sheet_values():
    from combat.foundry_state import TOKEN_STATE

    driver = """
const actor = {uuid:"Scene.s.Token.g.Actor.a", statuses:new Set(["blinded"]),
   system:{attributes:{hp:{value:3,max:9}}, details:{xp:{value:50},cr:0.25}}};
const game = {scenes:{active:{tokens:[{id:"g", actor}]}}};
console.log(JSON.stringify((() => { __BODY__ })()));
"""
    output = subprocess.check_output(["node", "-e", driver.replace("__BODY__", TOKEN_STATE)], timeout=10)
    assert json.loads(output)["g"] == {"actorUuid": "Scene.s.Token.g.Actor.a", "boss": False, "hp": 3, "maxHp": 9,
                                       "conditions": ["blinded"], "xp": 50, "cr": 0.25}


@pytest.mark.asyncio
async def test_dispatch_timeout_cannot_replay_attack_as_a_fallback(monkeypatch):
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))
    loop = fight()
    loop.llm.generate.return_value = {"actions": [{"type": "attack_with_item"}]}
    loop.dispatcher.execute_batch.side_effect = [TimeoutError(), []]
    await loop._process_npc_turn(loop._npc_tokens[0])
    loop.dispatcher.execute_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_end_timeout_does_not_attempt_second_delete():
    loop = fight()
    loop.foundry.end_encounter.side_effect = TimeoutError()
    await loop._end_combat()
    assert not any("combat.delete()" in c.args[0] for c in loop.foundry.execute_js.await_args_list)
