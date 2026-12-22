"""Reinforcements arrive on the map, with an effect when the modules are there, and get turns in a running fight."""
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from actions.executors import ExecutionError, execute_bring_reinforcements, execute_place_token
from actions.schemas import BringReinforcementsAction
from combat.loop import CombatLoop
from immersion.arrivals import ARRIVALS, arrive

node = shutil.which("node")

STUB = """
const opt = %s, log = [], G = 100;
let next = 1;
const tokens = opt.tokens.map(t => ({width: 1, height: 1, ...t}));
const scene = {id: 's', tokens, createEmbeddedDocuments: async (type, data) => data.map(d => {
  const t = {...d, id: 'new' + next++}; tokens.push(t); return t; })};
const actor = {id: 'baaz', uuid: 'Actor.baaz', name: 'Baaz', hasPlayerOwner: false,
  prototypeToken: {width: 1, height: 1, actorLink: opt.linked, disposition: -1},
  getTokenDocument: async o => { const d = {actorId: 'baaz', width: 1, height: 1, ...o};
    return {updateSource: s => Object.assign(d, s), toObject: () => d}; }};
globalThis.canvas = {scene, level: {id: 'L1'}, dimensions: {sceneRect: {x: 25, y: 16, width: 1000, height: 1000}},
  grid: {size: G, getTopLeftPoint: p => ({x: Math.floor(p.x / G) * G, y: Math.floor(p.y / G) * G}),
    getCenterPoint: p => ({x: Math.floor(p.x / G) * G + G / 2, y: Math.floor(p.y / G) * G + G / 2})}};
// A wall along x = opt.wall that nothing moves through.
globalThis.CONFIG = {Canvas: {polygonBackends: {move: {testCollision: (a, b) =>
  opt.wall != null && (a.x < opt.wall) !== (b.x < opt.wall)}}}};
globalThis.game = {scenes: {active: scene}, modules: new Map([['portal-lib', {active: opt.portal !== 'off'}]]),
  actors: Object.assign([actor], {get: id => id === 'baaz' ? actor : undefined})};
globalThis.setTimeout = f => f();
globalThis.Portal = class {
  addCreature(uuid, o) { this.token = o.updateData.token; return this; }
  setLocation(at) { this.at = at; return this; }
  async spawn() { log.push('portal'); if (opt.portal === 'throws') throw new Error('no room');
    return scene.createEmbeddedDocuments('Token', [{actorId: 'baaz', width: 1, height: 1, ...this.token, x: this.at.x - G / 2, y: this.at.y - G / 2}]); }
};
if (opt.effects) {
  globalThis.Sequencer = {Database: {entryExists: () => true}};
  globalThis.Sequence = class { constructor() { return new Proxy({}, {get: (_, k) => (...a) => {
    if (k === 'file') log.push(a[0]); return k === 'play' ? Promise.resolve() : new Sequence(); }}); } };
}
"""


async def _arrive(count=1, arrival="portal", x=500, y=500, name="baaz", disposition=None, **opt):
    """Run the real script under node; returns (result, calls made, the tokens on the scene)."""
    f = SimpleNamespace(execute_js=AsyncMock(return_value={"result": {}}))
    await arrive(f, name=name, uuid=None, count=count, x=x, y=y, arrival=arrival, disposition=disposition)
    stub = STUB % json.dumps({"tokens": [], "linked": False, "portal": "on", "effects": True, **opt})
    js = (f"{stub}\n(async () => {{ {f.execute_js.await_args.args[0]} }})()"
          ".then(r => console.log(JSON.stringify([r, log, tokens])));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(not node, reason="node not available")


@needs_node
@pytest.mark.asyncio
async def test_portal_places_each_creature_after_the_effect():
    result, log, tokens = await _arrive(count=3)
    assert log == [ARRIVALS["portal"]["file"], "portal", "portal", "portal"]
    assert result == {"actor": "Baaz", "token_ids": ["new1", "new2", "new3"], "disposition": -1, "effect": True}
    assert all(t["hidden"] is False and t["disposition"] == -1 for t in tokens)


@needs_node
@pytest.mark.asyncio
@pytest.mark.parametrize("portal", ["off", "throws"])
async def test_creatures_still_arrive_on_free_squares_without_portal(portal):
    result, log, tokens = await _arrive(count=8, portal=portal, effects=False, disposition=1,
                                        tokens=[{"id": "pc", "x": 500, "y": 500}])
    spots = {(t["x"], t["y"]) for t in tokens}
    assert len(result["token_ids"]) == 8 and len(spots) == 9 and result["effect"] is False
    assert all(x % 100 == 0 and y % 100 == 0 for x, y in spots)           # on the grid, though the map edge is not
    assert all(t["level"] == "L1" and t["disposition"] == 1 for t in tokens[1:])


@needs_node
@pytest.mark.asyncio
@pytest.mark.parametrize("portal", ["on", "off"])
async def test_nobody_lands_behind_a_wall_or_on_someone(portal):
    _, _, tokens = await _arrive(count=8, portal=portal, wall=600, tokens=[{"id": "ogre", "x": 400, "y": 400, "width": 2,
                                                                            "height": 2}])
    new = tokens[1:]
    assert len({(t["x"], t["y"]) for t in new}) == 8 and all(t["x"] < 600 for t in new)
    assert not any(400 <= t["x"] < 600 and 400 <= t["y"] < 600 for t in new)


@needs_node
@pytest.mark.asyncio
async def test_a_point_off_the_map_is_pulled_back_onto_it():
    _, _, tokens = await _arrive(x=99999, y=0, portal="off")
    assert (tokens[0]["x"], tokens[0]["y"]) == (800, 100)          # the corner square itself hangs over the edge


@needs_node
@pytest.mark.asyncio
async def test_walking_in_plays_no_effect():
    result, log, _ = await _arrive(arrival="walk")
    assert log == ["portal"] and result["effect"] is False


@needs_node
@pytest.mark.asyncio
async def test_a_unique_character_is_never_doubled():
    assert len((await _arrive(count=5, linked=True))[0]["token_ids"]) == 1
    result, log, _ = await _arrive(linked=True, tokens=[{"id": "t", "actorId": "baaz", "x": 0, "y": 0}])
    assert "already on the map" in result["error"] and log == []


@needs_node
@pytest.mark.asyncio
async def test_an_unknown_actor_is_an_error():
    assert "no actor called 'Nobody'" in (await _arrive(name="Nobody"))[0]["error"]


def test_schema_limits():
    ok = BringReinforcementsAction(actor_name="Baaz", x=1, y=1)
    assert (ok.count, ok.arrival, ok.disposition) == (1, "portal", None)
    for bad in ({"count": 9}, {"arrival": "confetti"}, {"actor_name": None}):
        with pytest.raises(ValidationError):
            BringReinforcementsAction(**{"actor_name": "Baaz", "x": 1, "y": 1, **bad})


def test_every_arrival_the_schema_allows_is_defined():
    allowed = BringReinforcementsAction.model_json_schema()["properties"]["arrival"]["enum"]
    assert set(allowed) == set(ARRIVALS)


# ── Joining the fight ───────────────────────────────────────────────────────

def _tok(tid, disp, hp=10):
    return {"id": tid, "name": tid, "disposition": disp, "actorUuid": "", "hp": hp}


def _loop(running=True):
    state = AsyncMock()
    state.clear_combat_snapshot = MagicMock()
    loop = CombatLoop(foundry=AsyncMock(), llm=MagicMock(), dispatcher=MagicMock(), state_tracker=state, db=AsyncMock())
    loop.foundry.execute_js.return_value = {"result": {"ok": True}}
    loop._running = running
    loop._pc_tokens, loop._npc_tokens = [_tok("pc", 1)], [_tok("foe", -1)]
    loop._turn_order = ["pc", "foe"]
    return loop


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition,running,joined", [(-1, True, True), (1, True, True), (0, True, False),
                                                        (-1, False, False)])
async def test_reinforcements_queue_for_the_running_fight(disposition, running, joined):
    loop = _loop(running)
    f = SimpleNamespace(execute_js=AsyncMock(return_value={"result": {
        "actor": "Baaz", "token_ids": ["a", "b"], "disposition": disposition, "effect": True}}))
    out = await execute_bring_reinforcements(1, 1, actor_name="Baaz", count=2, foundry=f,
                                             app_state=SimpleNamespace(combat_loop=loop))
    assert out["joined_fight"] is joined and loop._arrivals == (["a", "b"] if joined else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"result": {"error": "no room"}}, {"error": "timeout"}, None])
async def test_a_failed_arrival_is_reported_to_the_gm(reply):
    f = SimpleNamespace(execute_js=AsyncMock(return_value=reply))
    with pytest.raises(ExecutionError):
        await execute_bring_reinforcements(1, 1, actor_name="Baaz", foundry=f)


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition,hidden,queued", [(-1, False, ["n"]), (-1, True, []), (0, False, [])])
async def test_a_foe_placed_mid_fight_joins_but_a_hidden_foe_or_an_object_does_not(disposition, hidden, queued):
    loop = _loop()
    f = SimpleNamespace(place_token=AsyncMock(return_value={"data": [{"_id": "n"}]}))
    await execute_place_token("Baaz", 1, 1, disposition=disposition, hidden=hidden, foundry=f,
                              app_state=SimpleNamespace(combat_loop=loop))
    assert loop._arrivals == queued


@pytest.mark.asyncio
async def test_arrivals_take_the_end_of_the_turn_order_and_reach_the_tracker():
    loop = _loop()
    loop.foundry.get_scene_tokens.return_value = [_tok("pc", 1), _tok("foe", -1), _tok("new", -1), _tok("ally", 1)]
    assert loop.add_arrivals(["new", "ally", "new", "foe", "gone"])
    await loop._admit_arrivals()
    assert loop._turn_order == ["pc", "foe", "new", "ally"]
    assert [t["id"] for t in loop._npc_tokens] == ["foe", "new"] and [t["id"] for t in loop._pc_tokens] == ["pc", "ally"]
    assert '["pc", "foe", "new", "ally"]' in "".join(c.args[0] for c in loop.foundry.execute_js.await_args_list)
    assert loop._arrivals == []


@pytest.mark.asyncio
async def test_arrivals_wait_a_turn_when_foundry_does_not_answer():
    loop = _loop()
    loop.foundry.get_scene_tokens.side_effect = ConnectionError("down")
    loop.add_arrivals(["new"])
    await loop._admit_arrivals()
    assert loop._arrivals == ["new"] and loop._turn_order == ["pc", "foe"]


@pytest.mark.asyncio
async def test_arrivals_survive_a_failed_token_read_and_keep_the_fight_open():
    """The client answers a failed token read with [], while the HP read right after it can still succeed."""
    loop = _loop()
    loop.foundry.execute_js.side_effect = lambda js: {"result": {"pc": 10, "foe": 0, "new": 10}}
    loop.foundry.get_scene_tokens.return_value = []
    loop.add_arrivals(["new"])
    await loop._admit_arrivals()
    assert loop._arrivals == ["new"]
    loop.foundry.get_scene_tokens.return_value = [_tok("pc", 1), _tok("foe", -1), _tok("new", -1)]
    assert await loop._check_combat_end() is False      # the last foe is down, but another is on its way
    await loop._admit_arrivals()
    assert "new" in loop._turn_order and await loop._check_combat_end() is False


@pytest.mark.asyncio
async def test_reinforcements_keep_the_fight_going_when_the_last_foe_drops():
    """The new foe arrives on the turn that kills the last one, and must get its own turn before the fight ends."""
    loop = _loop()
    hp = {"foe": 10, "new": 10}
    # As Foundry really answers: the tokens carry no HP, which is read separately.
    loop.foundry.get_scene_tokens.side_effect = lambda: [
        {k: v for k, v in _tok(tid, 1 if tid == "pc" else -1).items() if k != "hp"} for tid in ("pc", *hp)]
    loop.foundry.execute_js.side_effect = lambda js: {
        "result": {"pc": 10, **hp} if "attributes?.hp" in js else {"ok": True}}
    acted = []

    async def pc_turn(token):
        acted.append(token["id"])
        hp["foe"] = 0
        loop.add_arrivals(["new"])

    async def npc_turn(token):
        acted.append(token["id"])
        hp["new"] = 0
    loop._wait_for_pc_input, loop._process_npc_turn = pc_turn, npc_turn
    loop._turn_gap = loop._maybe_legendary_actions = loop._announce_current_turn = AsyncMock()
    loop._maybe_death_save = AsyncMock(return_value=False)
    loop._end_combat = AsyncMock()
    await loop._process_turns()
    assert acted == ["pc", "new"]
    loop._end_combat.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"result": None}, {"error": "timeout"}, None])
async def test_a_fight_does_not_end_because_hp_could_not_be_read(reply):
    loop = _loop()
    loop.foundry.get_scene_tokens.return_value = [{"id": "pc", "disposition": 1}, {"id": "foe", "disposition": -1}]
    loop.foundry.execute_js.return_value = reply
    assert await loop._check_combat_end() is False
    loop.foundry.get_scene_tokens.return_value = []         # what the client gives when Foundry is down
    assert await loop._check_combat_end() is False
    assert [t["id"] for t in loop._npc_tokens] == ["foe"]
