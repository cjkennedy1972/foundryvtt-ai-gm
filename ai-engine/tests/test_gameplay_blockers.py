"""Players keep their own dice, a solo hero survives defeat, undo never erases later damage, slow worlds reconnect."""

import asyncio
import json
import shutil
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import actions.executors as ex
from actions.dispatcher import ActionDispatcher
from combat.loop import CombatLoop
from config import settings
from foundry import playwright_transport as pt
from foundry import scripts
from foundry.client import FoundryClient
from foundry.playwright_transport import PlaywrightTransport

run = asyncio.run


# ── a failed lookup never rolls for a player ─────────────────────────────────

@pytest.fixture
def unreachable(monkeypatch):
    """The real client, with every page call failing."""
    monkeypatch.setattr(settings, "players_roll_own", True)
    ex.reset_action_caches()
    fc = FoundryClient()
    fc._send_with_retry = AsyncMock(side_effect=ConnectionError("timed out"))
    fc.request_saving_throw = AsyncMock(return_value={})
    fc.request_death_save = AsyncMock(return_value={})
    fc.request_skill_check = AsyncMock(return_value={})
    yield fc
    ex.reset_action_caches()


@pytest.mark.parametrize("call, roller", [
    (lambda fc: ex.execute_saving_throw("Actor.hero", "dex", 15, foundry=fc), "request_saving_throw"),
    (lambda fc: ex.execute_death_save("Actor.hero", foundry=fc), "request_death_save"),
    (lambda fc: ex.execute_skill_check("Actor.hero", "stealth", 15, foundry=fc), "request_skill_check"),
])
def test_nothing_is_rolled_when_foundry_cannot_say_who_is_a_player(unreachable, call, roller):
    result = run(call(unreachable))
    getattr(unreachable, roller).assert_not_awaited()
    assert result["success"] is False and "not rolling for them" in result["error"]


def test_area_saves_are_left_to_the_player_when_the_scene_cannot_be_read(unreachable):
    unreachable.get_scene_tokens = AsyncMock(return_value=[])          # what the client answers on failure
    _, rolled_for, deferred = run(ex._split_targets_by_ownership(["tok1"], unreachable))
    assert rolled_for == [] and deferred == ["tok1"]


# ── the solo death setback ───────────────────────────────────────────────────

def _tok(tid, disp, hp):
    return {"id": tid, "name": tid, "disposition": disp, "actorUuid": f"Actor.{tid}", "hp": hp}


def _fight(monkeypatch, *pcs, fallen=(), allies=()):
    monkeypatch.setattr(settings, "solo_death_setback", None)
    fc = AsyncMock()
    fc.execute_js.return_value = {"result": {"hp": 0, "isDead": True}}
    fc.apply_solo_death_setback.return_value = {"hp": 1}
    loop = CombatLoop(foundry=fc, llm=MagicMock(), dispatcher=MagicMock(), state_tracker=MagicMock(), db=AsyncMock())
    loop._pc_tokens = [_tok(p, 1, 5) for p in pcs]
    loop._dead_pc_tokens = {p: _tok(p, 1, 0) for p in fallen}
    loop._npc_tokens = [_tok("ogre", -1, 30)] + [_tok(a, 1, 9) for a in allies]
    live = [_tok(p, 1, 0) for p in (*pcs, *fallen)] + loop._npc_tokens
    loop._live_tokens = AsyncMock(return_value=live)
    return loop, fc


@pytest.mark.parametrize("allies", [(), ("guard",)])
def test_a_solo_heros_death_is_a_setback_and_ends_the_fight(monkeypatch, allies):
    loop, fc = _fight(monkeypatch, "hero", allies=allies)
    assert run(loop._check_combat_end()) is True
    fc.apply_solo_death_setback.assert_awaited_once_with("Actor.hero")
    assert loop._outcome == "defeat"


def test_the_last_of_a_party_to_die_is_not_a_solo_hero(monkeypatch):
    loop, fc = _fight(monkeypatch, "hero", fallen=("friend",))
    assert run(loop._check_combat_end()) is True
    fc.apply_solo_death_setback.assert_not_awaited()


def test_a_friend_healed_in_the_same_moment_means_the_hero_was_not_alone(monkeypatch):
    loop, fc = _fight(monkeypatch, "hero", fallen=("friend",))
    loop._live_tokens.return_value = [_tok("hero", 1, 0), _tok("friend", 1, 6), _tok("ogre", -1, 30)]
    assert run(loop._check_combat_end()) is False
    fc.apply_solo_death_setback.assert_not_awaited()
    assert [t["id"] for t in loop._pc_tokens] == ["friend"]


def test_a_party_with_the_setback_switched_on_fights_on(monkeypatch):
    loop, fc = _fight(monkeypatch, "hero", "friend")
    monkeypatch.setattr(settings, "solo_death_setback", True)
    loop._live_tokens.return_value = [_tok("hero", 1, 0), _tok("friend", 1, 6), _tok("ogre", -1, 30)]
    assert run(loop._check_combat_end()) is False
    fc.apply_solo_death_setback.assert_awaited_once_with("Actor.hero")
    assert {t["id"] for t in loop._pc_tokens} == {"hero", "friend"}


# ── undo ─────────────────────────────────────────────────────────────────────

class _Table:
    """A Foundry stand-in: HP by actor uuid, and scripted answers for the attack and save scripts."""

    def __init__(self, **hp):
        self.hp = {f"Actor.{k}": v for k, v in hp.items()}
        self.fc = fc = MagicMock(is_connected=True)
        fc.get_actors = AsyncMock(side_effect=lambda **k: [
            {"uuid": u, "name": u, "hp": v, "max_hp": 40, "has_player_owner": False} for u, v in self.hp.items()])
        fc.get_scene_creatures = AsyncMock(return_value=[])
        fc.get_scene_tokens = AsyncMock(side_effect=lambda: [{"id": u[6:], "actorUuid": u} for u in self.hp])
        fc.decrease_attribute = AsyncMock(side_effect=lambda p, n, u: self._change(u, -n))
        fc.increase_attribute = AsyncMock(side_effect=lambda p, n, u: self._change(u, n))
        fc.chat_message = AsyncMock()
        ex.reset_action_caches()
        self.d = ActionDispatcher(fc)

    def _change(self, uuid, by):
        self.hp[uuid] = max(0, min(40, self.hp[uuid] + by))
        return {"success": True}

    def _hit(self, who, damage):
        before = self.hp[f"Actor.{who}"]
        self._change(f"Actor.{who}", -damage)
        return before, self.hp[f"Actor.{who}"]

    def update(self, who, damage):
        return run(self.d.execute({"type": "update_hp", "actor_uuid": f"Actor.{who}", "damage": damage}))

    def attack(self, who, damage, kind="attack_with_item"):
        async def js(code):
            if "rollAttack" not in code:
                return {"result": ["Claw"]}                             # get_attack_items
            before, after = self._hit(who, damage)
            return {"result": {"ok": True, "hit": True, "attackTotal": 20, "targetAc": 10, "damageTotal": damage,
                               "targetUuid": f"Actor.{who}", "targetHpBefore": before, "targetHpAfter": after}}
        self.fc.execute_js = AsyncMock(side_effect=js)
        extra = {"item_name": "Claw", "target_token_id": who} if kind == "attack_with_item" else {
            "target_uuid": f"Actor.{who}"}
        res = run(self.d.execute({"type": kind, "attacker_uuid": "Actor.ogre", **extra}))
        assert res["success"], res

    def trap(self, damage, *who):
        async def js(code):
            rows = []
            for w in who:
                before, after = self._hit(w, damage)
                rows.append({"tokenId": w, "targetName": w, "success": False, "damageDealt": damage,
                             "targetUuid": f"Actor.{w}", "targetHpBefore": before, "targetHpAfter": after})
            return {"result": {"ok": True, "ability": "dex", "dc": 15, "results": rows}}
        self.fc.execute_js = AsyncMock(side_effect=js)
        res = run(self.d.execute({"type": "environmental_save", "ability": "dex", "dc": 15,
                                  "target_token_ids": list(who), "damage_formula": "2d6"}))
        assert res["success"], res

    def undo(self):
        return run(self.d.undo_last())


@pytest.mark.parametrize("kind", ["attack_with_item", "opportunity_attack"])
def test_undo_takes_back_the_latest_attack_first(kind):
    t = _Table(a=20, ogre=30)
    t.update("a", 5)
    t.attack("a", 10, kind)
    assert t.undo()["success"] and t.hp["Actor.a"] == 15
    assert t.undo()["success"] and t.hp["Actor.a"] == 20


def test_undo_takes_back_area_damage_to_everyone_it_hurt():
    t = _Table(a=20, b=8, c=9)
    t.trap(10, "a", "b")
    assert t.hp == {"Actor.a": 10, "Actor.b": 0, "Actor.c": 9}
    assert t.undo()["success"]
    assert t.hp == {"Actor.a": 20, "Actor.b": 8, "Actor.c": 9}


def test_undo_refuses_when_hp_changed_since_and_then_offers_the_action_before():
    t = _Table(a=20, b=20)
    t.update("b", 3)
    t.trap(5, "a", "b")
    t.hp["Actor.b"] = 2                                                 # a player's own damage, unseen by the engine
    refused = t.undo()
    assert refused["success"] is False and "changed since" in refused["error"]
    assert t.hp == {"Actor.a": 15, "Actor.b": 2}                        # nobody was half-restored
    assert [e["type"] for e in t.d.undo.recent()] == ["update_hp"]


def test_an_attack_that_changed_no_hp_leaves_the_earlier_undo_alone():
    t = _Table(a=20, ogre=30)
    t.update("a", 5)
    t.attack("a", 0)
    assert [e["type"] for e in t.d.undo.recent()] == ["update_hp"]


def test_an_hp_change_nobody_could_read_back_is_not_offered_for_undo():
    t = _Table(a=20)
    t.fc.get_actors.side_effect = RuntimeError("page busy")
    assert t.update("a", 5)["success"] and t.d.undo.recent() == []


def test_the_values_foundry_reports_are_the_ones_undone():
    t = _Table(a=20)
    plain = t.fc.decrease_attribute.side_effect

    def dec(path, n, uuid):
        t.hp[uuid] = 18                                                 # changed between our read and our write
        plain(path, n, uuid)
        return {"success": True, "results": [{"oldValue": 18, "newValue": t.hp[uuid]}]}
    t.fc.decrease_attribute.side_effect = dec
    t.update("a", 5)
    assert t.undo()["success"] and t.hp["Actor.a"] == 18


def test_an_interrupted_area_undo_can_be_finished():
    t = _Table(a=20, b=20)
    t.trap(5, "a", "b")
    heal = t.fc.increase_attribute.side_effect
    t.fc.increase_attribute.side_effect = lambda p, n, u: {"success": False} if u == "Actor.b" else heal(p, n, u)
    assert t.undo()["success"] is False
    t.fc.increase_attribute.side_effect = heal
    assert t.undo()["success"] and t.hp == {"Actor.a": 20, "Actor.b": 20}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("script", [
    scripts.resolve_item_attack("Actor.o", "claw", "t1"),
    scripts.resolve_item_save("Actor.o", "claw", ["t1"], ["t1"]),
    scripts.resolve_environmental_save("dex", 15, "2d6", True, ["t1"], ["t1"]),
])
def test_damage_scripts_report_whose_hp_changed_and_how(script):
    stub = """
    const hp = {value: 20, max: 20};
    const target = {uuid: 'Scene.s.Token.t1.Actor.g', name: 'Gob', system: {attributes: {hp, ac: {value: 5}}},
      calculateDamage: () => ({amount: 7}), applyDamage: async () => { hp.value -= 7; }, rollSavingThrow: async () => [{total: 1}]};
    const act = type => ({type, save: {ability: ['dex'], dc: {value: 15}}, damage: {onSave: 'half', parts: [1]},
      rollAttack: async () => [{total: 18}], rollDamage: async () => [{total: 7, options: {}}]});
    const items = [{name: 'claw', type: 'weapon', system: {activities: {contents: [act('attack'), act('save')]}}}];
    globalThis.fromUuid = async () => ({name: 'Ogre', items});
    globalThis.canvas = {tokens: {placeables: [{id: 't1', name: 'Gob', actor: target, setTarget() {}}]}};
    globalThis.ChatMessage = {create: async () => {}};
    globalThis.Roll = class { async evaluate() { return {total: 7}; } };
    """
    js = f"{stub}(async () => {{ {script} }})().then(r => console.log(JSON.stringify(r)))"
    out = json.loads(subprocess.check_output(["node", "-e", js], text=True, timeout=30))
    row = out["results"][0] if "results" in out else out
    assert (row["targetUuid"], row["targetHpBefore"], row["targetHpAfter"]) == ("Scene.s.Token.t1.Actor.g", 20, 13)


# ── slow logins ──────────────────────────────────────────────────────────────

class _World(PlaywrightTransport):
    """A transport whose login takes longer than one request may wait."""

    def __init__(self, login_s=0.15, fail=False):
        super().__init__()
        self.logins, self.login_s, self.fail = 0, login_s, fail

    async def _teardown(self):
        self._page = self._browser = None

    async def _connect_unlocked(self):
        self.logins += 1
        self._browser = MagicMock(is_connected=lambda: True)
        self._page = MagicMock(is_closed=lambda: False)                 # open, but still on the join screen
        self._page.evaluate = AsyncMock(side_effect=RuntimeError("not in the game yet"))
        await asyncio.sleep(self.login_s)
        if self.fail:
            await self._teardown()
            raise RuntimeError("world still loading")
        self._page.evaluate = AsyncMock(return_value="ok")
        self._verified_at = time.monotonic()
        self._notify(True)


def _client(world):
    client = FoundryClient()
    client._pw, world.on_state = world, client._on_playwright_state
    return client


def test_a_login_slower_than_the_request_limit_still_finishes():
    async def go():
        world = _World()
        client = _client(world)
        with pytest.raises(ConnectionError, match="timed out"):
            await client._send("execute-js", _timeout=0.05, script="1")
        with pytest.raises(ConnectionError, match="timed out"):         # joins the login instead of using its page
            await client._send("execute-js", _timeout=0.05, script="1")
        result = await client._send("execute-js", _timeout=1, script="1")
        assert result == {"result": "ok"} and world.logins == 1 and client.is_connected
        await world.close()
    run(go())


def test_a_relaunched_world_is_logged_into_once_and_in_the_background():
    async def go():
        world = _World(login_s=0)
        await world.connect()
        world.login_s = 0.15
        world._verified_at -= 3600
        world._page.evaluate = AsyncMock(return_value=False)            # back on the join screen
        client = _client(world)
        with pytest.raises(ConnectionError, match="timed out"):
            await client._send("execute-js", _timeout=0.05, script="1")
        assert await client._send("execute-js", _timeout=1, script="1") == {"result": "ok"}
        assert world.logins == 2
        await world.close()
    run(go())


def test_calls_that_all_notice_the_relaunch_share_one_login():
    async def go():
        world = _World(login_s=0)
        await world.connect()
        world._verified_at -= 3600
        slow = asyncio.Event()

        async def probe(script, arg=None):
            if probe.calls:
                await slow.wait()                                       # the second answer comes after the new login
            probe.calls += 1
            return False
        probe.calls = 0
        world._page.evaluate = probe
        first, second = (asyncio.create_task(world.send("execute-js", script="1")) for _ in range(2))
        assert await first == {"result": "ok"}
        slow.set()
        assert await second == {"result": "ok"}
        assert world.logins == 2
        await world.close()
    run(go())


def test_a_failed_relogin_is_retried_without_waiting_for_a_call(monkeypatch):
    monkeypatch.setattr(PlaywrightTransport, "_RECONNECT_DELAYS", (0.01, 0.01))

    async def go():
        world = _World(login_s=0)
        await world.connect()
        world._verified_at -= 3600
        world._page.evaluate = AsyncMock(return_value=False)
        world.fail = True
        with pytest.raises(ConnectionError, match="still loading"):
            await world.send("execute-js", script="1")
        world.fail = False
        await asyncio.sleep(0.1)
        assert world.connected
        await world.close()
    run(go())


def test_closing_during_a_login_stops_it_and_tells_whoever_is_waiting():
    async def go():
        world = _World(login_s=30)
        call = asyncio.create_task(world.send("execute-js", script="1"))
        await asyncio.sleep(0.01)
        await asyncio.wait_for(world.close(), 1)
        with pytest.raises(ConnectionError):
            await call
        assert not world.connected
    run(go())


def test_events_are_handled_after_a_login_nobody_waited_for(monkeypatch):
    async def go():
        monkeypatch.setattr(pt, "PlaywrightTransport", _World)
        client, seen = FoundryClient(), asyncio.Event()

        async def handler(_):
            seen.set()
        client.subscribe("chat-events", handler)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(client.connect(max_retries=1), 0.05)
        await asyncio.sleep(0.2)
        assert client.is_connected
        await client._on_playwright_event({"type": "chat-event", "data": {}})
        await asyncio.wait_for(seen.wait(), 1)
        await client.disconnect()
    run(go())
