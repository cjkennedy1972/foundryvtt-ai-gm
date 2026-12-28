"""A player's combat message acts only for that player's character.

Rehearsal 2026-12-27: "I Dodge and hold my ground. End turn." from Grazen dispatched a bandit's successful attack on
Grazen, and Biti's Dodge a mage's Fire Bolt on Biti, both stamped player_turn, before those NPCs took their own turns.
Neither Dodge was applied: nothing told the model how, and nothing noticed that it had not.
"""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from combat.loop import CombatLoop
from config import settings
from foundry import scripts
from foundry.chat_listener import ChatListener, _declares_dodge
from tts import playback

GRAZEN = {"id": "tg", "name": "Grazen", "actorUuid": "Actor.grazen"}
BITI = {"id": "tb", "name": "Biti", "actorUuid": "Actor.biti"}
BANDIT = {"hp": 11, "id": "t1", "name": "Bandit", "actorUuid": "Scene.s.Token.t1.Actor.ddbBandit5194915"}
BANDIT_2 = {"id": "t2", "name": "Bandit", "actorUuid": "Scene.s.Token.t2.Actor.ddbBandit5194915"}
MAGE = {"hp": 81, "id": "tm", "name": "Mage", "actorUuid": "Actor.ddbMage4831023II"}
DODGE = {"type": "apply_condition", "actor_uuid": "Actor.grazen", "condition": "dodging", "duration": "1 round"}
DODGE_TEXT = "I Dodge and hold my ground. End turn."


def attack(attacker, target="tg", item="Scimitar"):
    return {"type": "attack_with_item", "attacker_uuid": attacker, "item_name": item, "target_token_id": target}


def opportunity(attacker, target="Actor.grazen"):
    return {"type": "opportunity_attack", "attacker_uuid": attacker, "target_uuid": target}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setattr(playback, "stop_playback", AsyncMock())
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 60)
    fight = SimpleNamespace(
        spent_npc_reactions=set(), shielded_npcs=set(), awaiting_pc=GRAZEN, is_running=True, turn_key=(1, 0), advance_pc_turn=MagicMock(), reaction_window_open=False,
        reaction_declared=False, reaction_processed=asyncio.Event(), _log_round_actions=MagicMock(),
        _pc_tokens=[GRAZEN, BITI], _npc_tokens=[BANDIT, BANDIT_2, MAGE])
    tracker = MagicMock()
    tracker.state = SimpleNamespace(mode="combat", player_actors={"Grazen": "u-g", "Biti": "u-b"}, campaign="")
    listener = ChatListener(MagicMock(), MagicMock(), MagicMock(), tracker, AsyncMock(), combat_loop=fight)
    listener.foundry.get_spell_slots = AsyncMock(return_value={"3": {"value": 1, "max": 1}})
    listener.foundry.get_actors = AsyncMock(return_value=[])
    listener.db.get_active_session_info.return_value = {"session_id": "s"}
    listener._event_store = AsyncMock()
    listener._running = True
    listener._is_player_message = AsyncMock(return_value=True)
    listener._turn_context = AsyncMock(return_value="")
    listener._place_referenced_combatants = AsyncMock()
    listener._reset_idle_timer = MagicMock()
    listener.failures = []          # action types that fail the first time they are dispatched
    listener.sent = []
    listener.outcomes = {}

    async def execute(batch):
        results = []
        for action in batch:
            listener.sent.append({k: v for k, v in action.items() if k != "source"})
            failed = action["type"] in listener.failures and not listener.failures.remove(action["type"])
            results.append({"type": action["type"], "success": not failed, **listener.outcomes.get(action["type"], {}), **({"error": "bad id"} if failed else {}),
                            "_audit": {"params": json.dumps({k: v for k, v in action.items() if k != "type"})}})
        return results

    listener.dispatcher.execute_batch = execute
    listener.llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": "Grazen braces."}]})

    def say(text, *actions, user="u-g", name="Grazen"):
        async def stream(**kwargs):
            listener.prompt = kwargs["extra_context"]
            yield json.dumps({"actions": [{"type": "narrate", "text": "The draft."}, *actions]})

        listener.llm.generate_stream = stream

        async def run():
            await listener.handle_message({"content": text, "speaker": {"alias": name}, "author": {"id": user}})
            listener._cancel_turn_end()

        listener.sent.clear()
        asyncio.run(run())
        return [a for a in listener.sent if a["type"] not in ("narrate", "speak")]

    listener.say, listener.fight = say, fight
    listener.said = lambda: [a["text"] for a in listener.sent if a["type"] in ("narrate", "speak")]
    return listener


@pytest.mark.parametrize("npc_attack", [
    attack("Actor.ddbBandit5194915"),
    attack("Scene.s.Token.t1.Actor.ddbBandit5194915"),
    attack("ddbbandit5194915"), attack("t1"), attack("Bandit"),
    attack("Actor.ddbMage4831023II", item="Fire Bolt"),
    attack("Scene.s.Token.gone.Actor.grazen"),
    attack("Actor.biti"), attack("Actor.unknown"), attack(None),
    opportunity("Actor.ddbMage4831023II"),
    {"type": "cast_spell", "actor_uuid": "Actor.ddbMage4831023II", "spell_name": "Fire Bolt", "spell_level": 0},
    {"type": "use_save_item", "caster_uuid": "Actor.ddbMage4831023II", "item_name": "Fireball", "target_token_ids": ["tg"]},
    {"type": "grapple", "grappler_uuid": "t2", "target_uuid": "Actor.grazen"},
    {"type": "roll", "formula": "1d20+4", "speaker": "Bandit", "flavor": "Scimitar attack"},
])
def test_dodge_applies_and_nobody_else_attacks(table, npc_attack):
    harm = {"type": "update_hp", "actor_uuid": "Actor.grazen", "damage": 7}
    assert table.say(DODGE_TEXT, npc_attack, harm) == [DODGE]
    assert table.said() == ["Grazen braces."]      # not the draft, which described the refused attack
    asked = table.llm.generate.await_args.kwargs["user_message"]
    assert "No NPC attacked" in asked and "dodging" in asked and "attack_with_item" not in asked
    table.fight.advance_pc_turn.assert_called_once()


def test_the_second_players_dodge_is_theirs(table):
    table.fight.awaiting_pc = BITI
    sent = table.say("I Dodge. End turn", attack("Actor.ddbMage4831023II", "tb", "Fire Bolt"), user="u-b", name="Biti")
    assert sent == [{**DODGE, "actor_uuid": "Actor.biti"}]


@pytest.mark.parametrize("attacker", ["Actor.grazen", "grazen", "tg", "Grazen", "Scene.s.Token.tg.Actor.grazen"])
def test_the_acting_characters_own_attack_goes_through(table, attacker):
    own = attack(attacker, "t1", "Axe")
    hit = {"type": "update_hp", "actor_uuid": BANDIT["actorUuid"], "damage": 5}
    assert table.say("I attack the bandit", own, hit) == [own, hit]


def test_two_tokens_of_one_actor_are_told_apart(table):
    """An enemy copy of a character shares its base actor id."""
    table.fight._npc_tokens = [{"id": "t9", "name": "Grazen", "actorUuid": "Scene.s.Token.t9.Actor.grazen"}]
    own = attack("Actor.grazen", "t9")
    assert table.say("I attack my double", own, attack("Scene.s.Token.t9.Actor.grazen"), attack("Grazen")) == [own]


def test_a_retry_cannot_bring_the_attack_back(table):
    table.failures = ["move_token"]
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    table.llm.generate.return_value = {"actions": [
        {**move, "x": 3}, attack("Actor.ddbBandit5194915"), attack("Actor.biti", "t1"), DODGE,
        {"type": "narrate", "text": "The bandit cuts you."}]}
    assert table.say(DODGE_TEXT, move) == [DODGE, move, {**move, "x": 3}]
    assert "The bandit cuts you." not in table.said()


def test_a_failed_dodge_can_be_retried_once(table):
    table.failures = ["apply_condition"]
    table.llm.generate.return_value = {"actions": [{**DODGE, "actor_uuid": "Grazen", "duration": "1 minute"}, DODGE]}
    assert table.say(DODGE_TEXT) == [DODGE, DODGE]


@pytest.mark.parametrize("text,moved,allowed", [
    ("I back away from the bandit", True, True), ("I hold", False, False),
    ("I Disengage and back away", True, False),
])
def test_an_npc_gets_one_opportunity_attack_only_when_the_character_leaves(table, text, moved, allowed):
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    chance = opportunity(BANDIT["actorUuid"])
    sent = table.say(text, *([move] if moved else []), chance, chance, opportunity("Actor.biti"),
                     opportunity(MAGE["actorUuid"], "Actor.biti"))
    assert sent == [*([move] if moved else []), *([chance] if allowed else [])]


def test_an_npc_may_answer_with_a_reaction_spell(table):
    shield = {"type": "cast_spell", "actor_uuid": "Actor.ddbMage4831023II", "spell_name": "Shield", "spell_level": 1}
    own = attack("Actor.grazen", "tm")
    assert table.say("I attack the mage", own, shield) == [own, shield]


def test_a_reaction_belongs_to_the_player_who_declared_it(table):
    table.fight.awaiting_pc, table.fight.reaction_window_open = None, True
    own = [attack("Actor.biti", "t1"), opportunity("Actor.biti", "t1"),
           {"type": "cast_spell", "actor_uuid": "Actor.biti", "spell_name": "Hellish Rebuke", "spell_level": 1}]
    sent = table.say("I strike back as my reaction", *own, attack("Actor.grazen", "t1"), attack("t1", "tb"),
                     user="u-b", name="Biti")
    assert sent == own


def test_dodge_out_of_turn_or_by_an_unknown_author_does_nothing(table):
    assert table.say("I Dodge", DODGE, user="u-b", name="Biti") == []
    assert table.say("I Dodge", DODGE, attack("Actor.grazen", "t1"), user="u-x", name="Grazen") == []


def test_dodge_happens_once_a_turn_and_costs_the_action(table):
    assert table.say("I Dodge", {**DODGE, "duration": None}, DODGE, attack("Actor.grazen", "t1")) == [DODGE]
    assert table.say("I Dodge. End turn", DODGE) == []
    table.fight.turn_key = (2, 0)
    assert table.say("I Dodge. End turn") == [DODGE]


def test_the_models_own_dodge_counts_when_the_wording_was_unusual(table):
    model = {**DODGE, "condition": "Dodging", "duration": None}
    assert table.say("I keep my shield up and avoid every blow", model) == [DODGE]
    assert table.say("I wait", {**DODGE, "actor_uuid": "Actor.ddbMage4831023II"}) == []


def test_a_dodge_is_not_applied_on_a_later_turn(table):
    """The model can answer after the turn timed out."""
    context = table._turn_context

    async def slow(_):
        table.fight.turn_key = (1, 1)
        return await context(_)

    table._turn_context = slow
    assert table.say(DODGE_TEXT) == []


def test_the_model_is_told_whose_turn_it_is_only_in_a_fight(table):
    table.say("I wait")
    assert "never attack, cast or roll for them" in table.prompt and '"dodging"' in table.prompt
    table.state_tracker.state.mode = "exploration"
    table._exploration = None
    ambush = attack("Actor.ddbBandit5194915")
    assert table.say("I Dodge", ambush) == [ambush]
    assert "Combat is running" not in table.prompt


def test_an_npc_goal_woken_by_a_player_turn_cannot_attack_mid_fight(table, monkeypatch):
    npc = SimpleNamespace(npc_name="Bandit", goals=[SimpleNamespace(status="pending", priority=1, matches=lambda e: True)])
    table._npc_registry = SimpleNamespace(list_npcs=lambda: [npc])
    act = AsyncMock(return_value=[SimpleNamespace(action=attack("t1")), SimpleNamespace(action={"type": "speak", "text": "Yield!"})])
    monkeypatch.setattr("foundry.chat_listener.NPCAgent", lambda *a: SimpleNamespace(act=act))
    table._record_action_resolved_events = AsyncMock()
    asyncio.run(table._maybe_trigger_npc_agents("s", "", {}))
    assert [a["type"] for a in table.sent] == ["speak"]


@pytest.mark.parametrize("text", [
    DODGE_TEXT, "I dodge", "Dodge.", "Dodge and end turn", "I'll dodge this turn", "I’m going to dodge.",
    "I take the Dodge action. End turn.", "I move behind the crate and take the Dodge action", "I use my action to dodge",
    "Okay, I dodge, staying near Biti. I'm done", "I dodge. How many bandits are left?", 'I dodge. "Attack me!" I yell.',
])
def test_plain_dodge_declarations(text):
    assert _declares_dodge(text)


@pytest.mark.parametrize("text", [
    "", "Do I dodge?", "Can I take the Dodge action?", "I dodge the question", "I dodge behind the pillar",
    "I don't dodge", "I do not take the Dodge action", "I dodged last round", "If he swings, I dodge",
    "I dodge if he swings", "I dodge and attack the bandit", "I attack, then dodge", "I dodge and weave through them",
    "Dodge, Biti!", "Dodge!", '"I dodge!" is what a coward says', "I dodge. Never mind", "You should take the Dodge action",
    "I think you take the Dodge action", "I look for the dodgy merchant", "Biti dodges", "I cast Fire Bolt",
])
def test_other_uses_of_the_word_are_left_to_the_model(text):
    assert not _declares_dodge(text)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("statuses,expected", [
    (["dodging", "linked-hidden"], False), (["dodging", "hidden"], False), (["dodging", "hiding"], False),
    (["dodging", "blinded"], False), (["dodging", "invisible-attacker"], False),
    ([], False), (["dodging"], True), (["dodging", "incapacitated"], False), (["dodging", "grappled"], False)])
def test_attacks_on_a_dodging_character_have_disadvantage(statuses, expected):
    js = """
    let asked;
    const activity = {type: "attack", rollAttack: async c => { asked = c; return [{total: 1, isFumble: true}]; }};
    const actor = {name: "Bandit", items: [{name: "Scimitar", system: {activities: {contents: [activity]}}}]};
    const statuses = new Set(STATUSES);
    actor.statuses = new Set(statuses.has("invisible-attacker") ? ["invisible"] : []);
    if (statuses.has("hiding")) actor.statuses.add("hiding");
    if (statuses.has("hidden")) actor.token = {hidden: true};
    const target = {name: "Grazen", statuses, hasConditionEffect: () => statuses.has("grappled"),
                    system: {attributes: {ac: {value: 15}, hp: {value: 9}}}};
    const fromUuid = async () => actor, ChatMessage = {create: async () => {}};
    const canvas = {tokens: {placeables: [{id: "tg", actor: target, setTarget() {}}]}};
    canvas.tokens.placeables.push({actor, document: {hidden: statuses.has("linked-hidden")}});
    (async () => {SCRIPT})().then(() => console.log(asked.disadvantage));
    """.replace("STATUSES", json.dumps(statuses)).replace("SCRIPT", scripts.resolve_item_attack("Actor.b", "Scimitar", "tg"))
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=10)
    assert out.stdout.strip() == str(expected).lower(), out.stderr


def test_dodge_spends_action_across_messages_but_preserves_reactions(table):
    assert table.say("I Dodge") == [DODGE]
    strike = attack("Actor.grazen", "t1")
    assert table.say("I attack", strike) == []
    spell = {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Fireball", "spell_level": 3}
    assert table.say("I cast Fireball", spell) == []
    shield = {**spell, "spell_name": "Shield", "spell_level": 1}
    assert table.say("I cast Shield", shield) == [shield]
    table.fight.turn_key = (2, 0)
    assert table.say("I attack", strike) == [strike]


def test_blocked_attack_keeps_independent_buff(table):
    spell = {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Invisibility", "spell_level": 2}
    buff = {**DODGE, "condition": "invisible"}
    harm = {**DODGE, "condition": "poisoned"}
    assert table.say("I cast Invisibility", spell, buff, attack("t1"), harm) == [spell, buff]


def test_filtered_goal_remains_eligible(table, monkeypatch):
    goal = SimpleNamespace(status="pending", priority=1, matches=lambda e: True)
    npc = SimpleNamespace(npc_name="Bandit", goals=[goal])
    table._npc_registry = SimpleNamespace(list_npcs=lambda: [npc])
    actions = [attack("t1"), {"type": "update_hp", "damage": 7}, {"type": "narrate", "text": "Hit!"},
               {"type": "apply_condition", "condition": "prone"}, {"type": "roll", "formula": "1d20"}]
    act = AsyncMock(return_value=[SimpleNamespace(action=a) for a in actions])
    monkeypatch.setattr("foundry.chat_listener.NPCAgent", lambda *a: SimpleNamespace(act=act))
    table._record_action_resolved_events = AsyncMock()
    asyncio.run(table._maybe_trigger_npc_agents("s", "", {}))
    assert goal.status == "active"
    table._record_action_resolved_events.assert_not_awaited()
    table.state_tracker.state.mode = "exploration"
    asyncio.run(table._maybe_trigger_npc_agents("s", "", {}))
    assert goal.status == "done" and len(table.sent) == len(actions)


def test_spell_reactions_require_owner_or_targeted_enemy(table):
    shield = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Shield", "spell_level": 1}
    assert table.say("I wait", shield, {**shield, "actor_uuid": BITI["actorUuid"]}) == []
    own = attack("Actor.grazen", "tm")
    assert table.say("I attack", own, shield, shield) == [own, shield]
    assert table.say("I move", shield) == []


@pytest.mark.parametrize("speaker,flavor", [("Bandit", "Dexterity save"), ("Bandit", None), ("GM", "attack"), ("Bandit #1", "savage attack"),
                                            ("Rovina the Mage", "Fire Bolt")])
def test_unowned_rolls_do_not_bypass_turn_control(table, speaker, flavor):
    assert table.say("I wait", {"type": "roll", "speaker": speaker, "formula": "1d20", "flavor": flavor}) == []


def test_initiative_limits_hostile_reactions_across_messages(table):
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    chance = opportunity("t1")
    assert table.say("I move", move, chance) == [move, chance]
    assert table.say("I move again", move, chance) == [move]
    table.fight.turn_key = (1, 1)
    table.fight.awaiting_pc = BITI
    step = {**move, "token_id": "tb"}
    assert table.say("I move", step, opportunity("t1", "Actor.biti"), user="u-b", name="Biti") == [step]
    table.fight.awaiting_pc = GRAZEN
    table.fight.turn_key = (2, 0)
    assert table.say("I move", move, chance) == [move]
    start_npc_turn(table, BANDIT)
    assert table.say("I move", move, chance) == [move, chance]


@pytest.mark.parametrize("name,cost,accepted", [
    ("Healing Word", None, True), ("Misty Step", "bonus", True), ("Custom Step", "bonus", True),
    ("Fireball", "action", False), ("Healing Word", "action", False), ("Fireball", None, False),
])
def test_dodge_leaves_bonus_spell_available(table, name, cost, accepted):
    table.foundry.execute_js = AsyncMock(return_value={"result": cost})
    spell = {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": name, "spell_level": 1}
    assert table.say("I Dodge") == [DODGE]
    assert table.say("I cast " + name, spell) == ([spell] if accepted else [])


def test_spell_cost_lookup_failure_preserves_known_bonus_spell(table):
    table.foundry.execute_js = AsyncMock(side_effect=ConnectionError())
    assert asyncio.run(table._bonus_activity("Actor.grazen", "misty step"))


def test_counterspell_needs_a_spell_not_a_weapon_hit(table):
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Counterspell", "spell_level": 3}
    strike = attack("Actor.grazen", "tm")
    assert table.say("I attack", strike, response) == [strike]
    spell = {**response, "actor_uuid": "Actor.grazen", "spell_name": "Fireball"}
    assert table.say("I cast Fireball", spell, response, response) == [spell, response]


@pytest.mark.parametrize("name,damage,allowed", [
    ("Hellish Rebuke", 4, True), ("Absorb Elements", 4, False),
    ("Hellish Rebuke", -4, False), ("Feather Fall", 4, False)])
def test_damage_reactions_require_matching_trigger(table, name, damage, allowed):
    hit = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": damage}
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": name, "spell_level": 1}
    assert table.say("I deal damage", hit, response) == ([hit, response] if allowed else [hit])


@pytest.mark.parametrize("hp", [{"hp": -1}, {"currentHP": 0}, {"data": {"attributes": {"hp": {"value": 0}}}}])
def test_downed_npc_cannot_react(table, hp):
    table.fight._npc_tokens[0] = {**BANDIT, "hp": None, **hp}
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    assert table.say("I move", move, opportunity("t1")) == [move]


def start_npc_turn(table, npc):
    fight = CombatLoop(*(MagicMock() for _ in range(5)))
    fight.spent_npc_reactions = table.fight.spent_npc_reactions
    fight._running = True
    fight._turn_order = [npc["id"]]
    fight._npc_tokens = [npc]
    fight._announce_current_turn = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fight._process_turns())


def test_mage_refreshes_shield_between_two_players_without_refreshing_bandit(table):
    shield = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Shield", "spell_level": 1}
    strike = attack(GRAZEN["actorUuid"], "tm")
    assert table.say("I attack", strike, shield) == [strike, shield]
    table.fight.spent_npc_reactions.add("t1")
    start_npc_turn(table, MAGE)
    assert table.fight.spent_npc_reactions == {"t1"}
    table.fight.turn_key = (1, 2)
    table.fight.awaiting_pc = BITI
    strike = attack(BITI["actorUuid"], "tm")
    assert table.say("I attack", strike, shield, user="u-b", name="Biti") == [strike, shield]


def test_ambiguous_reaction_cannot_spend_either_bandits_reaction(table):
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    assert table.say("I move", move, opportunity("Bandit")) == [move]
    assert not table.fight.spent_npc_reactions


def test_blocked_attack_cannot_smuggle_malformed_hp_change(table):
    change = {"type": "update_hp", "actor_uuid": GRAZEN["actorUuid"], "damage": "unknown"}
    assert table.say("I wait", attack("t1"), change) == []


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("action", [attack("Actor.grazen", "t1"),
    {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Fireball", "spell_level": 3}])
def test_model_dodge_also_spends_action_in_same_batch(table, action, reverse):
    table.foundry.execute_js = AsyncMock(return_value={"result": "action"})
    batch = [DODGE, action]
    assert table.say("I keep my shield up and avoid every blow", *(batch[::-1] if reverse else batch)) == [DODGE]


@pytest.mark.parametrize("name,trigger", [
    ("Shield", attack("Actor.grazen", "tm")),
    ("Counterspell", {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Fireball", "spell_level": 3}),
    ("Hellish Rebuke", {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": 4})])
def test_reaction_preceding_trigger_requires_admitted_action(table, name, trigger):
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": name, "spell_level": 3}
    expected = [trigger, response] if name == "Hellish Rebuke" else [response, trigger]
    assert table.say("I strike", response, trigger) == expected


def test_invalid_damage_cannot_trigger_rebuke(table):
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    change = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": "unknown"}
    assert table.say("I strike", change, response) == [change]
    assert not table.fight.spent_npc_reactions


def test_missing_actor_cannot_authorize_bonus_spell(table):
    assert not asyncio.run(table._bonus_activity(None, "healing word"))


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("name,cost,allowed", [("custom step", "bonus", True), ("healing word", "action", False)])
def test_activity_cost_with_blank_spell_activation(table, name, cost, allowed):
    async def execute(script):
        js = """
        const fromUuid = async id => id === 'Actor.grazen' ? {items: [{type: 'spell', name: NAME,
            system: {activation: {type: ''}, activities: {contents: [{activation: {type: COST}}]}}}]} : null;
        (async () => {SCRIPT})().then(value => console.log(JSON.stringify(value)));
        """.replace("NAME", json.dumps(name)).replace("COST", json.dumps(cost)).replace("SCRIPT", script)
        return {"result": json.loads(subprocess.check_output(["node", "-e", js], text=True, timeout=10))}

    table.foundry.execute_js = execute
    assert asyncio.run(table._bonus_activity("grazen", name)) is allowed


@pytest.mark.parametrize("flavor,allowed", [
    ("Dexterity save", True), ("Athletics check", True), ("Acrobatics", True),
    ("Dexterity attack", False), ("attack check", False), ("damage", False), ("", False)])
def test_dodge_preserves_owned_incidental_rolls(table, flavor, allowed):
    roll = {"type": "roll", "formula": "1d20", "speaker": "Grazen", "flavor": flavor}
    expected = [roll] if allowed else []
    assert table.say("I Dodge", roll) == [DODGE, *expected]
    assert table.say("I cross the rubble", roll) == expected
    assert table.say("I cross the rubble", {**roll, "speaker": "Biti"}) == []


def test_failed_reaction_is_available_on_followup(table):
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    chance = opportunity("t1")
    table.failures = ["opportunity_attack"]
    assert table.say("I move", move, chance, chance) == [move, chance]
    assert not table.fight.spent_npc_reactions
    assert table.say("I move again", move, chance) == [move, chance]


def test_only_executed_or_uncertain_reactions_are_spent(table):
    strike = attack("Actor.grazen", "tm")
    shield = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Shield", "spell_level": 1}
    table._begin_combat_turn("I attack", [{"author": {"id": "u-g"}}], owner=True)
    for error in (None, "timed out"):
        batch = asyncio.run(table._only_this_players_combat([strike, shield]))
        assert batch == [strike, shield]
        assert not table.fight.spent_npc_reactions
        if not error:
            table._note_combat_costs([strike], [{"success": True}])
        else:
            table._note_combat_costs(batch, [{"success": True}, {"type": "cast_spell", "success": False, "error": error}])
    assert table.fight.spent_npc_reactions == {"tm"}


@pytest.mark.parametrize("damage", [True, "inf", "nan"])
def test_invalid_numeric_damage_cannot_provoke_rebuke(table, damage):
    hit = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": damage}
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    assert table.say("I strike", hit, response) == [hit]


@pytest.mark.parametrize("kind", ["attack", "spell", "save"])
def test_dodge_blocks_detached_enemy_harm_before_reactions(table, kind):
    assert table.say("I Dodge") == [DODGE]
    strike = {"attack": attack("Actor.grazen", "tm"),
              "spell": {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Fireball", "spell_level": 3},
              "save": {"type": "use_save_item", "caster_uuid": "Actor.grazen", "target_token_ids": ["tm"]}}[kind]
    hit = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": 6}
    harm = {**DODGE, "actor_uuid": "tm", "condition": "poisoned"}
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    assert table.say("I strike", hit, strike, harm, response) == []
    assert not table.fight.spent_npc_reactions


def test_rejected_attack_does_not_cancel_independent_enemy_damage(table):
    own = attack("Actor.grazen", "t1")
    hit = {"type": "update_hp", "actor_uuid": BANDIT["actorUuid"], "damage": 4}
    other = attack("Actor.biti", "tm")
    invalid = {**hit, "actor_uuid": MAGE["actorUuid"]}
    heal = {**invalid, "damage": -2}
    assert table.say("I strike", own, hit, other, invalid, heal) == [own, hit, heal]


@pytest.mark.parametrize("cost,allowed", [("bonus", True), ("action", False), (None, True)])
@pytest.mark.parametrize("cast_now", [True, False])
def test_spiritual_weapon_attack_after_dodge(table, cost, allowed, cast_now):
    table.foundry.execute_js = AsyncMock(return_value={"result": cost})
    assert table.say("I Dodge") == [DODGE]
    spell = {"type": "cast_spell", "actor_uuid": "Actor.grazen", "spell_name": "Spiritual Weapon", "spell_level": 2}
    strike = attack("Actor.grazen", "tm", "Spiritual Weapon")
    batch = [spell, strike] if cast_now else [strike]
    assert table.say("I use Spiritual Weapon", *batch) == (batch if allowed else [])


@pytest.mark.parametrize("caster,targets,ok", [
    ("tm", ["tg"], True), (MAGE["actorUuid"], ["tg"], True), ("t1", ["tg"], False),
    ("tm", ["tb"], False), ("tm", ["tg", "tb"], False)])
def test_rebuke_save_requires_matching_reaction_and_acting_target(table, caster, targets, ok):
    hit = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": 4}
    response = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    save = {"type": "use_save_item", "caster_uuid": caster, "item_name": "Hellish Rebuke", "target_token_ids": targets}
    assert table.say("I wait", save) == []
    assert table.say("I strike", save, hit, response, save) == [hit, response] + ([save] if ok else [])


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("cost,allowed", [("bonus", True), ("action", False)])
@pytest.mark.parametrize("activity", ["attack", "save"])
def test_activity_overrides_item_activation(table, cost, allowed, activity):
    async def execute(script):
        js = """
        const fromUuid = async () => ({items: [{type: 'feat', name: 'Quick Strike',
            system: {activation: {type: 'action'}, activities: {contents: [
                {type: 'utility', activation: {type: 'bonus'}}, {type: ACTIVITY, activation: {type: COST}}
            ]}}}]});
        (async () => {SCRIPT})().then(value => console.log(JSON.stringify(value)));
        """.replace("ACTIVITY", json.dumps(activity)).replace("COST", json.dumps(cost)).replace("SCRIPT", script)
        return {"result": json.loads(subprocess.check_output(["node", "-e", js], text=True, timeout=10))}

    table.foundry.execute_js = execute
    assert asyncio.run(table._bonus_activity("grazen", "quick", activity=activity)) is allowed


@pytest.mark.parametrize("reverse", [True, False])
def test_dodging_player_can_rebuke_opportunity_attacker(table, reverse):
    assert table.say("I Dodge") == [DODGE]
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    chance = opportunity("t1")
    spell = {"type": "cast_spell", "actor_uuid": GRAZEN["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    save = {"type": "use_save_item", "caster_uuid": "tg", "item_name": "Hellish Rebuke", "target_token_ids": ["t1"]}
    pair = [save, spell] if reverse else [spell, save]
    assert table.say("I move and rebuke the bandit", move, chance, *pair, save) == [move, chance, spell, save]


@pytest.mark.parametrize("target", ["tg", "tb", "missing"])
def test_player_rebuke_cannot_attach_unmatched_save_after_dodge(table, target):
    assert table.say("I Dodge") == [DODGE]
    spell = {"type": "cast_spell", "actor_uuid": GRAZEN["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    save = {"type": "use_save_item", "caster_uuid": "tg", "item_name": "Hellish Rebuke", "target_token_ids": ["t1"]}
    assert table.say("I wait", save) == []
    assert table.say("I rebuke", spell, {**save, "target_token_ids": [target]}) == [spell]


@pytest.mark.parametrize("failure", ["rejected", "cast_spell", "use_save_item", "move_token"])
def test_rebuke_save_requires_successful_cast_and_only_retries_failed_save(table, failure):
    hit = {"type": "update_hp", "actor_uuid": MAGE["actorUuid"], "damage": 4}
    spell = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    save = {"type": "use_save_item", "caster_uuid": MAGE["actorUuid"], "item_name": "Hellish Rebuke", "target_token_ids": ["tg"]}
    move = {"type": "move_token", "token_id": "tg", "x": 1, "y": 2}
    retry = {**save, "caster_uuid": "tm", "target_token_ids": ["Grazen"]}
    if failure == "rejected":
        table.foundry.get_spell_slots.return_value = {"1": {"value": 0, "max": 1}}
    else:
        table.failures = [failure]
    correction = [dict(spell), dict(retry)] if failure == "rejected" else [dict(retry)]
    table.llm.generate.return_value = {"actions": correction}
    table._begin_combat_turn("I strike then move", [{"author": {"id": "u-g"}}], owner=True)

    async def run():
        batch = await table._only_this_players_combat([hit, spell, save, move])
        rulings = await table._referee.adjudicate_batch(batch)
        dispatched, results = await table._dispatch_player_batch([r.action for r in rulings if r.approved])
        table._note_combat_costs(dispatched, results)
        rejected = [{"type": r.action["type"], "success": False, "error": r.reason} for r in rulings if not r.approved]
        await table._notify_llm_of_failures(rejected + results)
        table.llm.generate.assert_awaited_once()

    asyncio.run(run())
    sent = table.sent
    expected = {"rejected": [], "cast_spell": [], "use_save_item": [save, retry], "move_token": [save]}
    assert [a for a in sent if a["type"] == "use_save_item"] == expected[failure]
    assert ("tm" in table.fight.spent_npc_reactions) == (failure in ("use_save_item", "move_token"))


@pytest.mark.parametrize("cost,allowed", [("bonus", True), ("action", False), (None, False)])
def test_dodge_allows_owned_bonus_save_activity_only(table, cost, allowed):
    table.foundry.execute_js = AsyncMock(return_value={"result": cost})
    save = {"type": "use_save_item", "caster_uuid": GRAZEN["actorUuid"], "item_name": "Flaming Sphere",
            "target_token_ids": ["tm"]}
    assert table.say("I Dodge") == [DODGE]
    assert table.say("I ram the mage", save) == ([save] if allowed else [])
    assert table.say("I ram again", {**save, "caster_uuid": BITI["actorUuid"]}) == []
    assert table.say("I wait", {**save, "caster_uuid": MAGE["actorUuid"]}) == []


@pytest.mark.parametrize("outcome,triggered", [
    ({"hit": True, "damageTotal": 5, "target_token_id": "tm"}, True),
    ({"hit": False, "damageTotal": 0}, False),
    ({"hit": True, "damageTotal": 0}, False),
    ({"deferred_to_player": True}, False),
    ({"success": False, "hit": True, "damageTotal": 5}, False),
    ({"results": [{"tokenId": "tm", "success": True, "damageDealt": 2}]}, True),
    ({"results": [{"tokenId": "tm", "deferred": True}, {"tokenId": "t1", "damageDealt": 5}]}, False),
    ({"results": [{"tokenId": "tm", "damageDealt": 0}]}, False)])
def test_rebuke_requires_actual_activity_damage_to_caster(table, outcome, triggered):
    action = attack("Actor.grazen", "tm")
    if "results" in outcome:
        action = {"type": "use_save_item", "caster_uuid": "Actor.grazen", "item_name": "Burning Hands",
                  "target_token_ids": ["tm", "t1"]}
    table.outcomes[action["type"]] = outcome
    spell = {"type": "cast_spell", "actor_uuid": MAGE["actorUuid"], "spell_name": "Hellish Rebuke", "spell_level": 1}
    save = {"type": "use_save_item", "caster_uuid": "tm", "item_name": "Hellish Rebuke", "target_token_ids": ["tg"]}
    assert table.say("I strike", spell, save, action) == [action] + ([spell, save] if triggered else [])
    assert ("tm" in table.fight.spent_npc_reactions) == triggered
