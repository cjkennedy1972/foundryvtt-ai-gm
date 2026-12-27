"""Runs playwright_ops.js under node with a stubbed Foundry, for behaviour the Python fakes cannot see."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry.client import FoundryClient

node = shutil.which("node")
pytestmark = pytest.mark.skipif(not node, reason="node not available")
_OPS = (Path(__file__).parent.parent / "foundry" / "playwright_ops.js").read_text()

_STUB = """
globalThis.window = globalThis;
globalThis.CONST = {FOG_EXPLORATION_MODES: {DISABLED: 0, INDIVIDUAL: 1, SHARED: 2}};
globalThis.foundry = {utils: {setProperty: (o, path, v) => {
  const keys = path.split('.'), last = keys.pop();
  for (const k of keys) o = o[k] ??= {};
  o[last] = v;
}}};
"""


def _run(body: str):
    js = f"{_STUB}\n({_OPS.strip().rstrip(';')})();\n(async () => {{ {body} }})().then(r => console.log(JSON.stringify(r)));"
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_scene_lighting_fields_are_written_where_v14_keeps_them():
    saved = _run("""
      let saved; const scene = {id: 's', name: 'Crypt', toObject: () => ({}), update: async d => { saved = d; }};
      globalThis.game = {scenes: {find: f => [scene].find(f), get: () => scene}};
      await window.__aigmOps.updateScene({name: 'Crypt',
        data: {darkness: 0.7, globalLight: false, fogExploration: false, tokenVision: true}});
      return saved;""")
    assert saved == {
        "tokenVision": True, "fog": {"mode": 0},
        "environment": {"darknessLevel": 0.7, "globalLight": {"enabled": False}},
    }


@pytest.mark.parametrize("text,expected", [("3 rounds", {"value": 3, "units": "rounds"}),
                                           ("1 minute", {"value": 1, "units": "minutes"}),
                                           ("until removed", None)])
def test_add_effect_toggles_the_status_once_and_applies_a_readable_duration(text, expected):
    toggles, duration = _run(f"""
      let duration = null; const toggles = [];
      const actor = {{uuid: 'Actor.a', name: 'A', effects: [], toggleStatusEffect: async (id, o) => {{
        toggles.push([id, o]);
        actor.effects.push({{id: 'e', name: id, statuses: new Set([id]), update: async d => {{ duration = d.duration; }}}});
      }}}};
      globalThis.CONFIG = {{statusEffects: [{{id: 'poisoned'}}]}};
      globalThis.fromUuid = async () => actor;
      await window.__aigmOps.addEffect({{uuid: 'Actor.a', statusId: 'poisoned', duration: {json.dumps(text)}}});
      return [toggles, duration];""")
    assert toggles == [["poisoned", {"active": True}]]
    assert duration == expected


def test_a_dodge_lasts_until_the_next_turn_and_replaces_only_an_expired_one():
    log = _run("""
      const log = []; let n = 0;
      const actor = {uuid: 'Actor.a', name: 'A', effects: [],
        deleteEmbeddedDocuments: async (_, ids) => {
          log.push(['delete', ids]); actor.effects = actor.effects.filter(e => !ids.includes(e.id)); },
        toggleStatusEffect: async id => { const e = {id: `e${++n}`, statuses: new Set([id]), duration: {}};
          e.update = async d => { log.push(['duration', d.duration]); Object.assign(e.duration, d.duration); };
          actor.effects.push(e); }};
      globalThis.CONFIG = {statusEffects: [{id: 'dodging'}]};
      globalThis.fromUuid = async () => actor;
      const dodge = () => window.__aigmOps.addEffect({uuid: 'Actor.a', statusId: 'dodging', duration: '1 round'});
      await dodge();
      await dodge().catch(e => log.push(['refused']));
      actor.effects[0].duration.expired = true;
      await dodge();
      actor.effects.push({id: "other", duration: {expired: true}, statuses: new Set(["dodging", "blessed"])});
      await dodge().catch(e => log.push(["refused"]));
      return log;""")
    lasts = ["duration", {"value": 1, "units": "rounds", "expiry": "turnStart"}]
    assert log == [lasts, ["refused"], ["delete", ["e1"]], lasts, ["refused"]]


def _move_token_script():
    client, sent = FoundryClient(), []

    async def execute_js(code):
        sent.append(code)
        return {"result": {"ok": True}}

    client.execute_js = execute_js
    asyncio.run(client.move_token("t1", 300, 400))
    return f"await (async () => {{ {sent[0]} }})();"


@pytest.mark.parametrize("path", ["script", "op"])
@pytest.mark.parametrize("level,expected", [("gone", "ground"), ("upper", "upper")])
def test_a_token_on_a_level_the_scene_lacks_can_still_move(path, level, expected):
    move = _move_token_script() if path == "script" else (
        "await window.__aigmOps.moveToken({tokenId: 't1', x: 300, y: 400, animate: false});")
    moved = _run(f"""
      const levels = new Map([['ground', {{}}], ['upper', {{}}]]);
      const tok = {{id: 't1', name: 'Hero', _source: {{x: 0, y: 0, level: {json.dumps(level)}}}, update: async d => {{
        if (!levels.has(d.level ?? tok._source.level)) throw new Error('level must exist');
        Object.assign(tok._source, d);
      }}}};
      const tokens = [tok]; tokens.get = id => tokens.find(t => t.id === id);
      const scene = {{id: 's', grid: {{size: 100}}, levels, initialLevel: {{id: 'ground'}}, tokens}};
      globalThis.game = {{scenes: {{active: scene}}}};
      globalThis.canvas = {{scene, grid: {{}}, dimensions: {{sceneRect: {{x: 0, y: 0, width: 1000, height: 1000}}}}}};
      {move}
      return tok._source;""")
    assert moved == {"x": 300, "y": 400, "level": expected}
