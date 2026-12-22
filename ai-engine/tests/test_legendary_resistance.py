"""Legendary Resistance on the saves the engine rolls itself.

midi-qol's saves are covered by foundry-module/tests/aigm-tts/legendary-resistance.test.mjs.
"""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from actions import executors as ex
from foundry import scripts
from foundry.client import FoundryClient
from foundry.playwright_transport import HANDLERS

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _run(body, *, left=3, hp=100, save=4, damage=0, level=3, effects=(), on_save="half"):
    """Run a save script against one legendary creature; returns (its result, everything it did)."""
    js = f"""
const did = {{updates: [], applied: null, chat: ''}};
const boss = {{
  name: 'Lord Soth',
  system: {{resources: {{legres: {{value: {left}, max: 3}}}}, attributes: {{hp: {{value: {hp}}}}}}},
  rollSavingThrow: async () => [{{total: {save}}}],
  update: async u => {{ did.updates.push(u); }},
  calculateDamage: (parts, {{multiplier}}) => ({{amount: Math.floor(parts[0].value * multiplier)}}),
  applyDamage: async (d, o) => {{ did.applied = Array.isArray(d) ? Math.floor(d[0].value * o.multiplier) : d; }},
}};
const activity = {{
  type: 'save', save: {{ability: new Set(['wis']), dc: {{value: 15}}}}, effects: {json.dumps(list(effects))},
  damage: {{onSave: {json.dumps(on_save)}, parts: {json.dumps([1] if damage else [])}}},
  rollDamage: async () => [{{total: {damage}, options: {{type: 'fire'}}}}],
}};
const caster = {{name: 'Mage', items: [{{name: 'Spell', type: 'spell', system: {{level: {level}, activities: {{contents: [activity]}}}}}}]}};
globalThis.fromUuid = async () => caster;
globalThis.canvas = {{tokens: {{placeables: [{{id: 't1', name: 'Soth', actor: boss}}]}}}};
globalThis.Roll = class {{ async evaluate() {{ return {{total: {damage}}}; }} }};
globalThis.ChatMessage = {{create: async m => {{ did.chat = m.content; }}}};
(async () => {{ {body} }})().then(r => console.log(JSON.stringify([r, did])));
"""
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
    result, did = json.loads(out.stdout)
    return result["results"][0], did


def _item():
    return scripts.resolve_item_save("Actor.m", "Spell", ["t1"], ["t1"])


def _trap(formula="8d6"):
    return scripts.resolve_environmental_save("dexterity", 15, formula, True, ["t1"], ["t1"])


@needs_node
def test_a_lasting_effect_is_resisted_and_announced():
    r, did = _run(_item(), left=2, effects=[{}])
    assert r["success"] is True and r["resisted"] is True
    assert did["updates"] == [{"system.resources.legres.spent": 2}]
    assert "saved with Legendary Resistance" in did["chat"]


@needs_node
@pytest.mark.parametrize("script", [_item, _trap])
@pytest.mark.parametrize("damage, resisted, applied", [(48, False, 48), (50, True, 25)])
def test_damage_is_resisted_only_when_it_spares_a_quarter_of_its_hp(script, damage, resisted, applied):
    r, did = _run(script(), damage=damage)
    assert (r["resisted"], r["damageDealt"], did["applied"]) == (resisted, applied, applied)
    assert len(did["updates"]) == int(resisted)


@needs_node
@pytest.mark.parametrize("case", [
    {"left": 0, "effects": [{}]},              # none left
    {"hp": 0, "effects": [{}]},                # already down
    {"level": 0, "effects": [{}], "damage": 6},  # a cantrip's rider
    {"effects": [{"onSave": True}], "damage": 6},  # the effect lands either way
    {"save": 20, "effects": [{}]},             # the save was made
])
def test_no_use_is_wasted(case):
    r, did = _run(_item(), **case)
    assert r["resisted"] is False and did["updates"] == []


@needs_node
def test_a_trap_with_no_damage_is_about_something_lasting():
    r, _ = _run(_trap(None))
    assert r["resisted"] is True


def _bare_save(total, used):
    """Runs the real client and the transport's own reply handlers; only the Foundry page is faked."""
    page = AsyncMock()
    page.evaluate.return_value = {"actorUuid": "Actor.s", "ability": "wis", "total": total}
    f = FoundryClient()
    f._pw = AsyncMock()
    f._pw.send = lambda msg_type, **params: HANDLERS[msg_type](SimpleNamespace(_page=page), params)
    f.spend_legendary_resistance = AsyncMock(return_value={"ok": True, "used": used, "name": "Lord Soth"})
    f.chat_message = AsyncMock()
    with patch.object(ex, "_player_actor_name_strict", AsyncMock(return_value=None)):
        return asyncio.run(ex.execute_saving_throw("Actor.s", "wisdom", 15, foundry=f)), f


def test_a_bare_failed_save_is_resisted_and_the_table_is_told():
    out, f = _bare_save(9, used=True)
    assert out["legendary_resistance"] is True
    assert "Lord Soth" in f.chat_message.await_args.args[0]


def test_a_bare_save_that_was_made_or_cannot_be_resisted_is_left_alone():
    out, f = _bare_save(15, used=True)
    assert "legendary_resistance" not in out
    f.spend_legendary_resistance.assert_not_awaited()
    out, f = _bare_save(9, used=False)
    assert "legendary_resistance" not in out
    f.chat_message.assert_not_awaited()
