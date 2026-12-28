"""Damage to an unlinked token must reach the token's own actor, never the world actor it was made from.

Live: update_hp on Actor.bandit left a 100 HP bandit untouched. The engine wrote to the 11 HP world actor, and at a
path ("hp.value") that no dnd5e actor has, so Foundry refused even that.

These run the shipped page scripts and playwright_ops.js in node against a small stand-in for Foundry's documents.
"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from actions.dispatcher import ActionDispatcher
from foundry.chat_listener import ChatListener
from foundry.client import FoundryClient

node = shutil.which("node")
pytestmark = pytest.mark.skipif(not node, reason="node not available")
_OPS = (Path(__file__).parent.parent / "foundry" / "playwright_ops.js").read_text().strip().rstrip(";")

BASE = "Actor.bandit"
OWN = "Scene.s.Token.{}.Actor.bandit"
HP = "system.attributes.hp.value"

_PAGE = """
globalThis.window = globalThis;
const get = (o, path) => path.split('.').reduce((v, k) => v?.[k], o);
globalThis.foundry = {utils: {getProperty: get}};
const {sheets, tokens} = STATE;
const doc = uuid => sheets[uuid] && ({uuid, name: sheets[uuid].name,
  system: {attributes: {hp: {value: sheets[uuid].hp, max: sheets[uuid].max_hp}}},
  update: async d => { for (const [k, v] of Object.entries(d)) {
    if (k !== 'system.attributes.hp.value') throw new Error('unexpected path ' + k);
    sheets[uuid].hp = v; } }});
globalThis.fromUuid = async uuid => doc(uuid) ?? null;
globalThis.game = {scenes: {active: {id: 's', tokens: {contents:
  tokens.map(t => ({id: t.id, name: t.name, actorId: t.actorId, hidden: !!t.hidden, actor: doc(t.uuid)}))}}}};
"""


class Table:
    """A FoundryClient whose page is node, over sheets and tokens that persist between calls."""

    def __init__(self, *tokens, **sheets):
        self.sheets = {BASE: {"name": "Bandit", "hp": 11, "max_hp": 11},
                       "Actor.hero": {"name": "Hero", "hp": 20, "max_hp": 20}, **sheets}
        self.tokens = []
        for tid, hp in tokens:
            self.sheets[OWN.format(tid)] = {"name": "Bandit", "hp": hp, "max_hp": 100}
            self.tokens.append({"id": tid, "name": "Bandit", "actorId": "bandit", "uuid": OWN.format(tid)})
        self.tokens.append({"id": "tHero", "name": "Hero", "actorId": "hero", "uuid": "Actor.hero"})
        self.writes, self.lose_reply = [], False
        self.client = FoundryClient.__new__(FoundryClient)
        self.client._ai_name = None
        self.client._send = self._send
        self.client.get_actors = self._actors
        self.dispatcher = ActionDispatcher(self.client)

    async def _actors(self, **_):
        return [{"uuid": u, "name": s["name"], "hp": s["hp"], "max_hp": s["max_hp"]}
                for u, s in self.sheets.items() if u.startswith("Actor.")]

    async def _send(self, kind, _timeout=None, **p):
        if kind == "execute-js":
            call = f"(async () => {{ {p['script']} }})()"
        else:
            call = f"window.__aigmOps.{kind}Attribute({json.dumps(p)})"
            self.writes.append((p["uuid"], p["attribute"], p["amount"]))
        js = (f"const STATE = {json.dumps({'sheets': self.sheets, 'tokens': self.tokens})};{_PAGE}\n({_OPS})();\n"
              f"{call}.then(r => console.log(JSON.stringify([r ?? null, sheets])));")
        out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise RuntimeError(out.stderr[-300:])
        result, self.sheets = json.loads(out.stdout)
        if kind == "execute-js":
            return {"result": result}
        if self.lose_reply:
            raise ConnectionError("reply lost")
        return result

    def hit(self, ref, damage=3):
        return asyncio.run(self.dispatcher.execute({"type": "update_hp", "actor_uuid": ref, "damage": damage}))

    def hp(self, tid=None):
        return self.sheets[OWN.format(tid) if tid else BASE]["hp"]


@pytest.mark.parametrize("ref", [BASE, "bandit", "Bandit", "tA", "Scene.s.Token.tA", OWN.format("tA")])
def test_damage_reaches_the_only_bandit_on_the_map_however_it_is_named(ref):
    table = Table(("tA", 100))
    out = table.hit(ref)
    assert out["success"] is True and out["actor_uuid"] == OWN.format("tA") and out["hp_before"] == 100
    assert table.writes == [(OWN.format("tA"), HP, 3)]
    assert (table.hp("tA"), table.hp()) == (97, 11)


@pytest.mark.parametrize("ref", [BASE, "Bandit"])
def test_two_bandits_are_never_guessed_between(ref):
    table = Table(("tA", 100), ("tB", 40))
    out = table.hit(ref)
    assert out["success"] is False and table.writes == []
    assert "Ambiguous" in out["error"] and "tA (Bandit, HP 100/100)" in out["error"] and "tB (Bandit, HP 40/100)" in out["error"]
    assert table.hit("tB")["success"] is True
    assert (table.hp("tA"), table.hp("tB"), table.hp()) == (100, 37, 11)


def test_a_token_that_is_gone_does_not_pass_its_damage_to_the_world_actor():
    table = Table(("tA", 100))
    out = table.hit(OWN.format("tGone"))
    assert out["success"] is False and "No token on this map" in out["error"] and table.writes == []


def test_nothing_is_written_when_the_map_cannot_be_read():
    table = Table(("tA", 100))
    table.client.get_scene_creatures = AsyncMock(side_effect=ConnectionError("down"))
    assert table.hit(BASE)["success"] is False and table.writes == []


def test_a_linked_character_and_one_off_the_map_still_use_the_world_actor():
    table = Table(**{"Actor.mage": {"name": "Mage", "hp": 9, "max_hp": 9}})
    assert table.hit("Hero")["success"] and table.sheets["Actor.hero"]["hp"] == 17
    assert table.hit("Actor.mage")["success"] and table.sheets["Actor.mage"]["hp"] == 6


def test_a_name_shared_by_two_actors_off_the_map_is_refused():
    table = Table(**{"Actor.m1": {"name": "Mage", "hp": 9, "max_hp": 9}, "Actor.m2": {"name": "Mage", "hp": 9, "max_hp": 9}})
    out = table.hit("Mage")
    assert out["success"] is False and "Ambiguous" in out["error"]
    assert table.sheets["Actor.m1"]["hp"] == table.sheets["Actor.m2"]["hp"] == 9


def test_a_lost_reply_is_checked_on_the_token_and_not_applied_twice():
    table = Table(("tA", 100))
    table.lose_reply = True
    out = table.hit(BASE)
    assert out["success"] is True and out["verified_after_lost_reply"] is True
    assert (out["hp_before"], out["hp_after"], len(table.writes), table.hp("tA")) == (100, 97, 1, 97)


def test_a_killing_blow_stops_at_zero_and_undo_restores_the_token():
    table = Table(("tA", 5))
    assert table.hit(BASE, 20)["success"] and table.hp("tA") == 0
    assert asyncio.run(table.dispatcher.undo_last())["success"]
    assert (table.hp("tA"), table.hp()) == (5, 11)


def _listener(table):
    listener = ChatListener(foundry=table.client, llm=MagicMock(), dispatcher=table.dispatcher,
                            state_tracker=MagicMock(), db=MagicMock())
    listener._campaign_loader = None
    listener.state_tracker.get_encounter_context.return_value = ""
    listener.state_tracker.state.player_actors = {}
    return listener


def test_the_model_is_shown_each_tokens_own_uuid_and_hp():
    table = Table(("tA", 100), ("tB", 40))
    table.client.get_scene_tokens = AsyncMock(return_value=[
        {"id": t, "name": "Bandit", "actorUuid": "bandit", "x": 1, "y": 1, "disposition": -1} for t in ("tA", "tB")])
    text = "\n".join(b.text for b in asyncio.run(_listener(table)._get_npc_context()))
    assert f"[uuid: {OWN.format('tA')}] (HP: 100/100) [token_id: tA]" in text
    assert f"[uuid: {OWN.format('tB')}] (HP: 40/100) [token_id: tB]" in text
    assert "11/11" not in text


@pytest.mark.parametrize("again", [BASE, "Bandit", "tA", OWN.format("tA")])
def test_a_retry_that_renames_a_target_already_hit_does_not_hit_it_twice(again):
    table = Table(("tA", 100))
    listener = _listener(table)
    landed = table.hit(BASE)
    failed = {"type": "move_token", "success": False, "error": "Entity not found"}
    listener.llm.generate = AsyncMock(return_value={"actions": [{"type": "update_hp", "actor_uuid": again, "damage": 3}]})
    asyncio.run(listener._notify_llm_of_failures([landed, failed]))
    listener.llm.generate.assert_awaited_once()
    assert table.hp("tA") == 97 and len(table.writes) == 1


@pytest.mark.parametrize("lost", [False, True])
def test_healing_caps_at_token_max_even_after_lost_reply(lost):
    table = Table(("tA", 98))
    table.lose_reply = lost
    assert table.hit(BASE, -10)["success"]
    assert (table.hp("tA"), table.hp()) == (100, 11)
    assert len(table.writes) == 1


def test_mixed_retry_preserves_distinct_exhaustion_targets():
    table = Table(("tA", 100))
    listener = _listener(table)
    token = OWN.format("tA")
    landed = table.hit(BASE)
    exhaustion = {"type": "set_exhaustion", "success": True,
                  "_audit": {"params": json.dumps({"actor_uuid": BASE, "level": 1})}}
    failed = {"type": "move_token", "success": False, "error": "Entity not found"}
    listener.llm.generate = AsyncMock(return_value={"actions": [
        {"type": "update_hp", "actor_uuid": BASE, "damage": 3},
        {"type": "set_exhaustion", "actor_uuid": token, "level": 1},
    ]})
    listener._record_actions = AsyncMock()
    listener._dispatch_player_batch = AsyncMock(return_value=([], []))
    asyncio.run(listener._notify_llm_of_failures([landed, exhaustion, failed]))
    actions = listener._dispatch_player_batch.await_args.args[0]
    assert [(a["type"], a["actor_uuid"]) for a in actions] == [("set_exhaustion", token)]


@pytest.mark.parametrize("ref", [
    "Scene.previous.Token.tA", "Scene.previous.Token.tA.Actor.bandit",
    "Scene.s.Token.tA.Actor.replaced", "Scene.previous.Token.heroToken",
])
def test_stale_scene_or_actor_cannot_damage_a_reused_token_id(ref):
    table = Table(("tA", 100))
    table.tokens.append({"id": "heroToken", "actorId": "hero", "uuid": "Actor.hero", "name": "Hero"})
    assert not table.hit(ref)["success"]
    assert table.writes == []


def test_current_scene_token_uuid_can_target_a_linked_actor():
    table = Table()
    table.tokens.append({"id": "heroToken", "actorId": "hero", "uuid": "Actor.hero", "name": "Hero"})
    assert table.hit("Scene.s.Token.heroToken")["success"]
    assert table.sheets["Actor.hero"]["hp"] == 17
