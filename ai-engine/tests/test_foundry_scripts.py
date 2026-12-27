"""Checks for foundry/scripts.py — named execute_js snippet builders (Phase 5)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from foundry import scripts


def test_get_active_modules_reads_game_modules_directly():
    js = scripts.get_active_modules()
    assert "game.modules.values()" in js
    assert "m.active" in js


def test_sync_combat_combatants_embeds_token_ids_in_order():
    js = scripts.sync_combat_combatants(["tok1", "tok2", "tok3"])
    assert '["tok1", "tok2", "tok3"]' in js or '["tok1","tok2","tok3"]' in js
    assert "Combat.create" in js
    assert "createEmbeddedDocuments('Combatant'" in js
    assert "deleteEmbeddedDocuments('Combatant'" in js
    # Initiative assigned by position so Foundry's own sort matches token_ids order
    assert "n - i" in js


def test_set_combat_turn_embeds_round_and_turn_as_ints():
    js = scripts.set_combat_turn(3, 1)
    assert "round: 3" in js
    assert "turn: 1" in js


def test_set_combat_turn_coerces_non_int_input():
    # Defensive: callers pass real ints, but int() coercion prevents JS
    # injection if that ever changes.
    js = scripts.set_combat_turn(3.0, 1.0)
    assert "round: 3" in js
    assert "turn: 1" in js


def test_resolve_item_attack_embeds_actor_item_and_target():
    js = scripts.resolve_item_attack("Actor.abc123", "Rusty Cutlass", "tok456")
    assert '"Actor.abc123"' in js
    assert '"rusty cutlass"' in js  # lowercased for case-insensitive match
    assert '"tok456"' in js
    assert "rollAttack" in js
    assert "rollDamage" in js
    assert "applyDamage" in js
    assert "ChatMessage.create" in js


def test_resolve_item_attack_does_not_use_midi_auto_chain():
    # The full attack->hit-check->damage->apply auto-chain doesn't complete
    # deterministically headless (live-verified) — hit/damage/apply must be
    # resolved directly, not via act.use()'s midiOptions auto-chain.
    js = scripts.resolve_item_attack("Actor.x", "Sword", "t1")
    assert "act.use(" not in js
    assert ".use({" not in js


def test_get_attack_items_filters_to_items_with_a_real_attack_activity():
    js = scripts.get_attack_items("Actor.abc123")
    assert '"Actor.abc123"' in js
    assert "a.type === 'attack'" in js


def test_get_spell_slots_reads_live_sheet_including_pact_magic():
    js = scripts.get_spell_slots("Actor.warlock123")
    assert '"Actor.warlock123"' in js
    assert "actor.system.spells" in js
    assert "spells.pact" in js  # Warlock Pact Magic — no static table has this right


def test_get_multiattack_count_extracts_only_attack_count_phrase():
    js = scripts.get_multiattack_count("Actor.dragon123")
    assert "makes?" in js
    assert "attacks?" in js
    assert "range, damage, DC" in js


def test_adjust_exhaustion_writes_numeric_attribute_not_a_toggle():
    js = scripts.adjust_exhaustion("Actor.beringar123", 1)
    assert '"Actor.beringar123"' in js
    assert "system.attributes?.exhaustion" in js
    assert "system.attributes.exhaustion': newLevel" in js
    assert "Math.max(0, Math.min(6," in js  # clamped 0-6


def test_adjust_exhaustion_accepts_negative_delta():
    js = scripts.adjust_exhaustion("Actor.beringar123", -2)
    assert "previousLevel + (-2)" in js


def test_get_concentration_conflict_checks_properties_and_active_effect():
    js = scripts.get_concentration_conflict("Actor.warlock123", "Hold Person")
    assert '"Actor.warlock123"' in js
    assert '"hold person"' in js  # lowercased for case-insensitive match
    assert "properties?.has?.('concentration')" in js
    assert "statuses?.has('concentrating')" in js


def test_get_legendary_resource_reads_live_sheet():
    js = scripts.get_legendary_resource("Actor.dragon123")
    assert '"Actor.dragon123"' in js
    assert "system.resources?.legact" in js


def test_reset_legendary_resource_noops_for_non_legendary_creatures():
    js = scripts.reset_legendary_resource("Actor.goblin1")
    assert "max > 0" in js  # only updates if the creature actually has legendary actions


def test_set_legendary_resource_embeds_value():
    js = scripts.set_legendary_resource("Actor.dragon123", 2)
    assert "system.resources.legact.spent': Math.clamp(max - 2, 0, max)" in js


def test_find_actors_needing_portraits_checks_both_flags():
    js = scripts.find_actors_needing_portraits()
    assert "needs_portrait" in js
    assert "auto_placeholder" in js
    assert "mystery-man" in js


def test_count_scene_placeables_escapes_scene_name():
    js = scripts.count_scene_placeables("The Crypt's Depths")
    assert '"The Crypt\'s Depths"' in js
    assert "s.walls.size" in js and "s.lights.size" in js and "s.sounds.size" in js


def test_teardown_by_flag_covers_all_collections():
    js = scripts.teardown_by_flag()
    for label in ["actors", "journal", "tables", "playlists", "scenes"]:
        assert f'"{label}"' in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_teardown_spares_the_users_maps_that_only_note_weather_or_ambience():
    stub = """
      const gone = [], col = (...docs) => Object.assign(docs, {documentClass: {deleteDocuments: async ids => gone.push(...ids)}});
      const scene = (id, flags) => ({id, flags});
      globalThis.game = {actors: col(), journal: col(), tables: col(), playlists: col(), scenes: col(
        scene('plain', {}), scene('rainy', {'ai-gm': {weather: 'rain'}}), scene('dry', {'ai-gm': {weather: null}}),
        scene('cave', {'ai-gm': {soundscape: 'cave', weather: 'fog'}}),
        scene('generated', {'ai-gm': {atmosphere: 'damp', soundscape: 'cave'}}))};
    """
    js = f"{stub}(async () => {{ {scripts.teardown_by_flag()} }})().then(() => console.log(gone.join()))"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert out.stdout.strip() == "generated", out.stderr


def test_teardown_by_uuid_map_embeds_json_payload():
    js = scripts.teardown_by_uuid_map({"Actor": ["Actor.abc123"], "Scene": ["Scene.xyz789"]})
    assert '"Actor.abc123"' in js
    assert '"Scene.xyz789"' in js
    assert "documentClass.deleteDocuments" in js


def test_get_active_effects_embeds_uuid():
    js = scripts.get_active_effects("Actor.beringar123")
    assert '"Actor.beringar123"' in js
    assert "e.disabled" in js


def test_get_active_effects_escapes_the_uuid():
    """This builder interpolated a bare value where the other 39 use json.dumps."""
    import json

    hostile = "Actor.x'); game.actors.forEach(a=>a.delete()); //"
    js = scripts.get_active_effects(hostile)

    # The whole payload must sit inside one JS string literal.
    assert f"fromUuid({json.dumps(hostile)})" in js
    # and must not appear as bare code in a single-quoted literal.
    assert f"fromUuid('{hostile}')" not in js


def test_get_initiative_order_reads_combat_turns():
    js = scripts.get_initiative_order()
    assert "game.combat" in js
    assert "t.token?.id" in js


def test_attack_damage_keeps_each_type_separate_and_doubles_dice_on_a_crit():
    js = scripts.resolve_item_attack("Actor.x", "Sword", "t1")
    assert "damageTotal / damageTypes.length" not in js  # an even split mis-hit resistances
    assert "isCritical: isCrit" in js
    assert "!attackRoll.isFumble" in js


def test_item_save_reads_the_computed_dc_and_rolls_the_targets_own_save():
    js = scripts.resolve_item_save("Actor.x", "Breath", ["t1"], ["t1"])
    assert "activity.save.ability[0]" not in js  # it is a Set, so [0] was undefined
    assert "[...activity.save.ability][0]" in js
    assert "activity.save.dc.value" in js
    assert "targetActor.rollSavingThrow({ability}" in js


def test_environmental_save_maps_a_full_ability_name_to_the_dnd5e_key():
    js = scripts.resolve_environmental_save("Dexterity", 12, "2d6", True, ["t1"], ["t1"])
    assert 'const ability = "dexterity".slice(0, 3);' in js


def test_contested_check_uses_the_systems_rolls():
    js = scripts.contested_check("Actor.a", "Actor.b")
    assert "Math.random" not in js
    assert "rollSkill({skill: 'ath'}" in js and "rollAbilityCheck({ability}" in js

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_discovery_and_missing_item_hint_include_every_attack_activity():
    js = """
    const item = (type, name, activity) => ({type, name, system: {activities: {contents: [{type: activity}]}}});
    const actor = {items: [item("feat", "Bite", "attack"), item("consumable", "Acid", "attack"),
                           item("spell", "Shield", "utility"), {type:"equipment", name:"Boots", system:{}}]};
    const fromUuid = async () => actor;
    const discover = async () => {""" + scripts.get_attack_items("Actor.x") + """};
    const missing = async () => {""" + scripts.resolve_item_attack("Actor.x", "Absent", "t") + """};
    (async () => {
      const initial = await discover(), hint = (await missing()).available;
      actor.items.push(item("weapon", "Spear", "attack"), item("spell", "Bolt", "attack"));
      console.log(JSON.stringify([initial, hint, await discover()]));
    })();
    """
    initial, hint, expanded = json.loads(subprocess.check_output(["node", "-e", js], timeout=10))
    assert initial == hint == ["Bite", "Acid"]
    assert expanded == ["Spear", "Bolt", "Bite", "Acid"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("initial, survives", [(100, True), (15, False)])
def test_attack_transcript_records_survival_without_revealing_hp(initial, survives):
    js = """
    const activity = {type: "attack", rollAttack: async () => [{total: 18}],
        rollDamage: async () => [{total: 15, options: {type: "force"}}]};
    const actor = {name: "Rovina", items: [{name: "Arcane Burst", system: {activities: {contents: [activity]}}}]};
    const hp = {value: INITIAL};
    const target = {name: "Bandit", system: {attributes: {hp, ac: {value: 12}}},
        calculateDamage: () => ({amount: 15}), applyDamage: async () => {hp.value -= 15;}};
    const fromUuid = async () => actor;
    const canvas = {tokens: {placeables: [{id: "t", actor: target, setTarget() {}}]}};
    const ChatMessage = {create: async ({content}) => console.log(content)};
    (async () => {SCRIPT})();
    """.replace("INITIAL", str(initial)).replace("SCRIPT", scripts.resolve_item_attack("Actor.x", "Arcane Burst", "t"))
    card = subprocess.check_output(["node", "-e", js], text=True, timeout=10)
    assert ("survives the hit" in card) is survives
    assert "85" not in card and "100" not in card


def test_combat_result_cards_mark_their_origin():
    for js in (
        scripts.resolve_item_attack("Actor.bandit", "Scimitar", "t1"),
        scripts.resolve_item_save("Actor.mage", "Breath", ["t1"], ["t1"]),
        scripts.resolve_environmental_save("Dexterity", 12, "2d6", True, ["t1"], ["t1"]),
    ):
        assert "ChatMessage.create({flags: {world: {aigmCombatResult: true}}" in js
