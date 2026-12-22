"""Runs playwright_ops.js under node with a stubbed Foundry, for behaviour the Python fakes cannot see."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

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
