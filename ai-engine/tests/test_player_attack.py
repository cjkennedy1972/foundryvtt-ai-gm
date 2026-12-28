"""A player's attack roll is settled by the engine from the target's live AC, never by the model.

Regressions from playtest/reports/dragonlance-20261227-1956.md: 15 vs AC 12 was narrated as a hit with no damage
prompt and the turn advanced; 11 vs AC 12 still took 7 HP that nobody rolled.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import settings
from foundry import player_attack as pa
from foundry.chat_listener import ChatListener

GRAZEN = {"id": "pc", "name": "Grazen", "actorUuid": "Actor.pc", "disposition": 1}
BANDIT = {"id": "b1", "name": "Bandit", "actorUuid": "Actor.bandit", "disposition": -1, "hp": 11}


def creature(id="b1", name="Bandit", ac=12, hp=11, hostile=True, targeted=False):
    return {"id": id, "uuid": f"Scene.s.Token.{id}", "name": name, "ac": ac, "hp": hp,
            "hostile": hostile, "targeted": targeted}


PC = creature("pc", "Grazen", 16, 20, hostile=False)


def table(creatures=None, quiet=8.0, monkeypatch=None):
    """A listener on Grazen's turn, with the real model-to-dispatch path and a scripted model."""
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", quiet)
    loop = SimpleNamespace(
        awaiting_pc=GRAZEN, is_running=True, turn_key=(2, 0), _encounter_id="e", advance_pc_turn=MagicMock(),
        reaction_window_open=False, reaction_declared=False, reaction_processed=asyncio.Event(),
        _pc_tokens=[GRAZEN], _npc_tokens=[BANDIT], spent_npc_reactions=set(), shielded_npcs=set(), _log_round_actions=MagicMock())
    tracker = MagicMock()
    tracker.state = SimpleNamespace(mode="combat", player_actors={"Grazen": "chris"})
    ll = ChatListener(foundry=MagicMock(), llm=MagicMock(), dispatcher=MagicMock(), state_tracker=tracker,
                      db=MagicMock(), combat_loop=loop)
    ll.foundry.execute_js = AsyncMock(return_value={"result": [PC, *(creatures or [creature()])]})
    ll.foundry.chat_message = AsyncMock(return_value={"success": True})
    ll.narrative_sink = SimpleNamespace(narration=AsyncMock())
    ll.llm._conversation_history = []
    ll.llm.generate = AsyncMock(return_value={"actions": []})
    ll._referee.adjudicate_batch = AsyncMock(
        side_effect=lambda actions: [SimpleNamespace(approved=True, action=a, reason="") for a in actions])
    ll.ran = []

    async def execute(actions):
        ll.ran.extend(actions)
        return [{"type": a["type"], "success": True} for a in actions]

    ll.dispatcher.execute_batch = AsyncMock(side_effect=execute)
    ll._record_exchange = AsyncMock()
    ll._record_actions = AsyncMock()
    ll._place_referenced_combatants = AsyncMock()
    ll._record_action_resolved_events = AsyncMock()
    ll._handle_generated_npcs = AsyncMock()
    ll._update_immersion_state = AsyncMock()
    ll._schedule_turn_end = MagicMock()
    ll.model = MagicMock()

    async def say(content, reply=()):
        async def stream(**kwargs):
            ll.model(**kwargs)
            yield json.dumps({"actions": list(reply)})

        ll.llm.generate_stream = stream
        ll.model.reset_mock()
        ll.ran.clear()
        ll._begin_combat_turn(content, [{"author": {"id": "chris"}}], True)
        await ll._process_combat_input(content, "Grazen", "S", "C")
        return [a["text"] for a in ll.ran if a["type"] == "narrate"]

    ll.say = say
    return ll, loop


FABRICATED = [{"type": "narrate", "text": "The blade bites deep."},
              {"type": "update_hp", "actor_uuid": "Bandit", "damage": 7}]
DECLARE = "I swing my sword at the Bandit. I'll roll attack and damage."


def hp_writes(ll):
    return [a for a in ll.ran if a["type"] == "update_hp"]


@pytest.mark.asyncio
async def test_hit_prompts_for_damage_and_holds_the_turn(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE, [{"type": "narrate", "text": "You close in."}])
    said = await ll.say("Grazen rolled 15 for 1d20 + 5.", FABRICATED)
    assert said == ["Grazen's attack hits **Bandit**. Grazen, roll damage now."]
    ll.model.assert_not_called()
    assert not hp_writes(ll)
    assert ll._pending_roll_turn == ll._turn_identity()
    ll._schedule_turn_end.assert_not_called()
    loop.advance_pc_turn.assert_not_called()

    await ll.say("Grazen rolled 8 for 1d8 + 3.", [{"type": "update_hp", "actor_uuid": "Scene.s.Token.b1", "damage": 8}])
    assert "Scene.s.Token.b1" in ll.model.call_args.kwargs["extra_context"]
    assert [a["damage"] for a in hp_writes(ll)] == [8]
    ll._schedule_turn_end.assert_called_once_with(8.0)


@pytest.mark.asyncio
async def test_miss_applies_no_damage_even_when_the_damage_die_follows(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE)
    # The stale exploration check from the report must not turn the attack into a Perception success.
    said = await ll.say("Grazen rolled 11 for Hand Crossbow attack (requested check: Perception (private DC 10)).", FABRICATED)
    assert said == ["Grazen's attack misses **Bandit**."]
    assert not hp_writes(ll)
    ll._schedule_turn_end.assert_called_once_with(8.0)

    said = await ll.say("Grazen rolled 7 for 1d6 + 3.", FABRICATED)
    assert "does not apply" in said[0] and not hp_writes(ll)
    ll.model.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["Can I roll attack and damage?", "I attack the bandit."])
async def test_gm_request_makes_a_bare_d20_the_attack(content, monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(content, [{"type": "narrate", "text": "Yes. Roll your attack and damage."}])
    assert "hits" in (await ll.say("Grazen rolled 12 for 1d20 + 5."))[0]


@pytest.mark.asyncio
async def test_a_requested_check_is_not_mistaken_for_the_attack(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE, [{"type": "narrate", "text": "First, make a Dexterity save."}])
    await ll.say("Grazen rolled 15 for 1d20 + 5.", [])
    ll.model.assert_called_once()
    ll.foundry.execute_js.assert_not_awaited()


@pytest.mark.asyncio
async def test_declaring_a_roll_cannot_already_cost_the_target_hp(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE, FABRICATED)
    assert not hp_writes(ll)


@pytest.mark.asyncio
async def test_attack_and_damage_in_one_message(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say("22 to hit, 8 damage", [{"type": "update_hp", "actor_uuid": "Bandit", "damage": 8}])
    assert len(hp_writes(ll)) == 1
    ll._schedule_turn_end.assert_called_once()
    assert await ll.say("9 to hit, 8 damage", FABRICATED) == ["Grazen's attack misses **Bandit**."]
    assert not hp_writes(ll)


@pytest.mark.asyncio
async def test_the_rest_of_the_message_still_reaches_the_model(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    move = {"type": "move_token", "token_id": "pc", "x": 1, "y": 1}
    await ll.say("I got 15 to hit the bandit, then I step back. Done", [move, *FABRICATED[1:]])
    assert [a["type"] for a in ll.ran] == ["narrate", "move_token"]
    loop.advance_pc_turn.assert_not_called()      # the hit still owes its damage
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
    await ll.say("6 damage, done", [{"type": "update_hp", "actor_uuid": "Bandit", "damage": 6}])
    assert "damage for the previous hit" in ll.model.call_args.kwargs["user_message"]
    loop.advance_pc_turn.assert_called_once()


@pytest.mark.asyncio
async def test_unknown_ac_asks_the_player_and_never_invents_damage(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    ll.foundry.execute_js = AsyncMock(side_effect=RuntimeError("offline"))
    await ll.say("Grazen rolled 15 for Longsword attack.", FABRICATED)
    assert not hp_writes(ll)
    assert ll.foundry.chat_message.await_args.kwargs["whisper"] == ["chris"]
    assert ll._pending_roll_turn == ll._turn_identity()


@pytest.mark.asyncio
async def test_late_ruling_does_not_touch_the_next_turn(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)

    async def slow(_):
        loop.turn_key = (2, 1)
        return {"result": [PC, creature()]}

    ll.foundry.execute_js = slow
    assert await ll.say("Grazen rolled 15 for Longsword attack.") == []
    assert ll._pending_damage_turn is None and not ll._schedule_turn_end.called


@pytest.mark.parametrize("text,due,expected", [
    ("Grazen rolled 15 for 1d20 + 5. Grazen rolled 8 for 1d8 + 3.", True, (15, None, True)),
    ("Grazen rolled 20 (natural 20) for Dexterity save. Grazen rolled 11 for Longsword attack.", True, (11, None, False)),
    ("Biti rolled 11 for Hand Crossbow attack.", False, (11, None, False)),
    ("Biti rolled 24 (natural 20) for 1d20 + 4.", True, (24, 20, False)),
    ("Biti rolled 15 for Shortbow attack. Biti rolled 6 for Shortbow damage.", False, (15, None, True)),
    ("Biti rolled 9 for Sneak Attack damage.", True, None),
    ("Biti rolled 9 for 1d8 + 3.", True, None),
    ("Biti rolled 14 for Dexterity save.", True, None),
    ("15 (requested check: Roll attack and damage)", True, (15, None, False)),
    ("15", False, None), ("nat 20", True, (20, 20, False)), ("nat 12", True, None),
    ("I roll my attack: 18", False, (18, None, False)), ("I attack 2 bandits", False, None),
    ("I have +5 to hit", False, None), ("I'll roll my 2 attacks next time. Done.", True, None),
])
def test_reading_the_attack_roll(text, due, expected):
    assert pa.read_attack(text, due) == expected


@pytest.mark.parametrize("said,creatures,ids", [
    (["I shoot the bandit"], [creature(), creature("c", "Bandit Captain", 15)], ["b1"]),
    (["I shoot the bandit captain"], [creature(), creature("c", "Bandit Captain", 15)], ["c"]),
    (["I shoot the captain"], [creature(), creature("c", "Bandit Captain", 15)], ["c"]),
    (["I attack the bandit", "Rovina, cover me!"], [creature(), creature("r", "Rovina", hostile=False)], ["b1"]),
    (["I attack the bandit"], [creature(), creature("b2", targeted=True)], ["b2"]),
    (["I attack the bandit"], [creature(), creature("b2")], ["b1", "b2"]),
    (["I attack"], [creature(hp=0), creature("w", "Wolf")], ["w"]),
    (["I attack"], [creature(), creature("w", "Wolf")], []),
])
def test_picking_the_target(said, creatures, ids):
    assert [c["id"] for c in pa.pick_targets([PC, *creatures], said, GRAZEN)] == ids


@pytest.mark.parametrize("total,natural,acs,expected", [
    (12, None, [12], True), (11, None, [12], False), (5, 20, [30], True), (30, 1, [5], False),
    (13, None, [12, 12], True), (13, None, [12, 15], None), (13, None, [None], None), (13, None, [], None)])
def test_hit_rule(total, natural, acs, expected):
    assert pa.hits(pa.Attack(total, natural, False), [creature(ac=ac) for ac in acs]) is expected


@pytest.mark.asyncio
async def test_miss_survives_delivery_and_callback_failures(monkeypatch):
    ll, loop = table(quiet=0, monkeypatch=monkeypatch)
    ll._dispatch_narration_now = AsyncMock(side_effect=ConnectionError())
    ll._on_results_callback = AsyncMock(side_effect=TimeoutError())
    ll.llm._conversation_history = None
    await ll.say("Grazen rolled 11 for Hand Crossbow attack.", FABRICATED)
    ll._on_results_callback.assert_awaited_once_with([])
    ll._record_exchange.assert_awaited_once()
    loop.advance_pc_turn.assert_called_once()
    assert not hp_writes(ll)


@pytest.mark.asyncio
async def test_miss_blocks_typed_damage(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say("Grazen rolled 11 for Hand Crossbow attack.")
    assert "does not apply" in (await ll.say("7 piercing damage", FABRICATED))[0]
    await ll.say("7", FABRICATED)
    assert not hp_writes(ll)
    assert ll._missed_turn is None


@pytest.mark.asyncio
async def test_missing_scene_does_not_imply_a_miss():
    with pytest.raises(RuntimeError, match="creatures"):
        await pa.live_creatures(SimpleNamespace(execute_js=AsyncMock(return_value={})), "chris")
    aimed = creature(targeted=True)
    assert pa.pick_targets([PC, aimed, creature("b2")], ["I shoot"], PC) == [aimed]


@pytest.mark.asyncio
async def test_non_owner_done_acknowledges_reaction_only(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    loop.reaction_declared = True
    await ll._process_combat_input("Done", "Biti", "", "", owner=False)
    assert loop.reaction_processed.is_set()
    loop.advance_pc_turn.assert_not_called()


@pytest.mark.asyncio
async def test_missing_session_does_not_restore_stale_history(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    ll._memory = AsyncMock()
    ll.db.get_active_session_info = AsyncMock(side_effect=[ConnectionError(), None])
    assert not await ll._played_before()
    await ll._restore_history()
    ll._memory.recent_messages.assert_not_awaited()


def test_survival_requires_numeric_hp_and_preserves_neutral_prose():
    from foundry.narration_guard import guard_narration_text, result_hp_after

    result = {"type": "update_hp", "result": {"results": [{"attribute": "other"}]}, "hp_after": True}
    assert result_hp_after(result) is None
    result["hp_after"] = 6
    line = "The Bandit staggers.  The blade glints."
    assert guard_narration_text(line, [result]) == line


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["I attack the bandit. I rolled 11.", "I swing at the Bandit - 11",
                                     "Attacking the bandit, rolled 11 for 1d20 + 5."])
async def test_inline_miss_blocks_damage(message, monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    assert "misses" in (await ll.say(message, FABRICATED))[0]
    assert not hp_writes(ll)


@pytest.mark.asyncio
async def test_ambiguous_then_unconfirmed_damage(monkeypatch):
    second = creature("b2")
    ll, _ = table([creature(), second], monkeypatch=monkeypatch)
    assert "Target one" in (await ll.say("I attack the Bandit. I rolled 15."))[0]
    assert ll._pending_damage_turn is None
    second["targeted"] = True
    await ll.say("15")
    await ll.say("7")
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
    assert ll._attack_hit[1]["id"] == "b2"


@pytest.mark.asyncio
async def test_typed_attack_clears_prompt_and_preserves_intervening_save(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    loop.awaiting_pc = dict(GRAZEN, name="Knight", actorName="Grazen")
    assert ll._owns_current_turn({"author": "chris"})
    ll._pending_checks["chris"] = "Roll your attack and damage."
    await ll.say("15 to hit")
    assert "chris" not in ll._pending_checks
    await ll.say("Grazen rolled 8 for 1d20 + 2 (requested check: dex saving throw (private DC 13)).")
    assert ll.foundry.execute_js.await_count == 1
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
    await ll.say("I got 8 damage", [{"type": "update_hp", "actor_uuid": "Scene.s.Token.b1", "damage": 8}])
    assert "Scene.s.Token.b1" in ll.model.call_args.kwargs["extra_context"]
    assert len(hp_writes(ll)) == 1


def test_damage_card_kind_and_other_players_prompt(monkeypatch):
    from foundry.chat_listener import _roll_asked_for

    ll, _ = table(monkeypatch=monkeypatch)
    card = ll._describe_rolls({"flavor": "Sneak Attack", "flags": {"dnd5e": {"roll": {"type": "damage"}}},
                               "rolls": [{"formula": "1d6", "type": "piercing", "total": 5}]}, "Biti")
    for text in [card, "Biti rolled 5 for 1D8.", "Biti rolled 5 for d8."]:
        assert pa.only_damage(text)
        assert not pa.read_attack(text, True)
    assert _roll_asked_for([{"text": "Go ahead and roll, Grazen. Biti, make a Perception check."}],
                           [{"type": "skill_check", "deferred_to_player": True, "player_name": "Biti"}],
                           "Grazen", "chris", ["Grazen", "Biti"]) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Longsword attack", "1d20 + 5"])
async def test_multiple_strikes_reach_turn_processor_together(monkeypatch, label):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE)
    message = f"Grazen rolled 11 for {label}. Grazen rolled 21 for {label}."
    await ll.say(message, [{"type": "narrate", "text": "The second blow hits. Roll damage."}])
    assert message in ll.model.call_args.kwargs["user_message"]
    assert ll._pending_roll_turn == ll._turn_identity()
    assert ll._missed_turn is None


@pytest.mark.asyncio
async def test_miss_preserves_jump_check_without_rerolling_attack(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    check = "Acrobatics check to jump the gap"
    await ll.say("11 to hit the Bandit, then I jump the gap.", [
        {"type": "roll", "speaker": "Grazen", "flavor": flavor, "formula": "1d20"}
        for flavor in ("Longsword attack", "Longsword damage", check)])
    assert [a["flavor"] for a in ll.ran if a["type"] == "roll"] == [check]


@pytest.mark.asyncio
async def test_dodge_blocks_attack_card_and_followup_damage(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    ll._dodged_turn = (ll._turn_identity(), "pc")
    ll._bonus_activity = AsyncMock(return_value=False)
    said = await ll.say("Grazen rolled 15 for Longsword attack.", FABRICATED)
    assert "Dodge" in said[0] and ll._pending_damage_turn is None
    ll.foundry.execute_js.assert_not_awaited()
    await ll.say("Grazen rolled 7 for 1d8 + 2.", FABRICATED)
    assert not hp_writes(ll)
    ll._bonus_activity.return_value = True
    said = await ll.say("Grazen rolled 15 for Spiritual Weapon attack.")
    ll._bonus_activity.assert_awaited_with("Actor.pc", "spiritual weapon", activity="attack")
    assert "roll damage" in said[0]


@pytest.mark.asyncio
async def test_movement_distance_does_not_pay_pending_damage(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    await ll.say("Grazen rolled 15 for Longsword attack.")
    await ll.say("I move 30 feet. Done.", FABRICATED)
    assert "damage for the previous hit" not in ll.model.call_args.kwargs["user_message"]
    assert not hp_writes(ll)
    loop.advance_pc_turn.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Strength saving throw against Pushing Attack save", "Athletics check against Attack"])
async def test_save_naming_attack_preserves_pending_strike(monkeypatch, label):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say(DECLARE)
    message = f"Grazen rolled 14 for {label}."
    assert pa.read_attack(message, False) is None
    await ll.say(message)
    ll.model.assert_called_once()
    ll.foundry.execute_js.assert_not_awaited()
    assert ll._pending_attack_turn == ll._turn_identity()
    assert ll._pending_damage_turn is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
async def test_attack_and_save_both_resolve(monkeypatch, first):
    ll, _ = table(monkeypatch=monkeypatch)
    attack = "Grazen rolled 15 for Longsword attack."
    save = "Grazen rolled 10 for Dexterity save."
    said = await ll.say(f"{attack} {save}" if first else f"{save} {attack}")
    assert "roll damage" in said[0]
    assert save in ll.model.call_args.kwargs["user_message"]
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")


@pytest.mark.parametrize("formula", ["1d8 + 3 damage", "damage: 2d6+4", "d8 - 1 slashing damage"])
def test_weapon_formula_is_not_rolled_damage(formula):
    assert pa.read_attack(f"15 to hit; my weapon does {formula}.", False) == pa.Attack(15, None, False)


@pytest.mark.asyncio
async def test_new_target_after_hit_in_same_turn(monkeypatch):
    bandit = creature(ac=18)
    ll, _ = table([creature("g", "Goblin"), bandit], monkeypatch=monkeypatch)
    await ll.say("I attack the Goblin. I'll roll attack and damage.")
    assert "Goblin" in (await ll.say("Grazen rolled 15 for Longsword attack."))[0]
    await ll.say("7 damage", [{"type": "update_hp", "actor_uuid": "Scene.s.Token.g", "damage": 7}])
    bandit["targeted"] = True
    assert "misses **Bandit**" in (await ll.say("Grazen rolled 15 for Longsword attack."))[0]


@pytest.mark.parametrize("due", [False, True])
def test_typed_natural_and_damage_reports(due):
    assert pa.read_attack("I rolled 25 to hit (natural 20).", due) == pa.Attack(25, 20, False)
    assert pa.read_attack("I rolled 14 to hit (natural 1).", due) == pa.Attack(14, 1, False)
    assert pa.read_attack("I rolled 7 piercing damage.", due) is None


@pytest.mark.asyncio
async def test_missed_attack_rejects_typed_damage(monkeypatch):
    ll, _ = table(monkeypatch=monkeypatch)
    await ll.say("11 to hit")
    said = await ll.say("I rolled 7 piercing damage.", FABRICATED)
    assert "does not apply" in said[0]
    ll.model.assert_not_called()
    assert not hp_writes(ll)


@pytest.mark.parametrize("declared", [False, True])
def test_item_label_is_not_a_target(declared):
    bandit = creature(targeted=not declared)
    words = ["I attack the Bandit."] if declared else []
    words.append("Grazen rolled 15 for Giant Slayer attack.")
    assert pa.pick_targets([bandit, creature("g", "Hill Giant")], words, GRAZEN) == [bandit]


@pytest.mark.asyncio
async def test_direct_attack_allows_one_shield_until_npc_turn(monkeypatch):
    ll, loop = table([dict(creature(), shield=True, actorUuid="Actor.bandit")], monkeypatch=monkeypatch)
    card = "Grazen rolled 15 for Longsword attack."
    assert "misses" in (await ll.say(card))[0]
    assert [a["type"] for a in ll.ran] == ["cast_spell", "narrate"]
    assert loop.spent_npc_reactions == loop.shielded_npcs == {"b1"}
    assert ll._pending_damage_turn is None
    assert "misses" in (await ll.say(card))[0]
    assert [a["type"] for a in ll.ran] == ["narrate"]
    assert "hits" in (await ll.say("Grazen rolled 17 for Longsword attack."))[0]


@pytest.mark.asyncio
async def test_failed_shield_does_not_change_hit(monkeypatch):
    ll, loop = table([dict(creature(), shield=True, actorUuid="Actor.bandit")], monkeypatch=monkeypatch)
    ll._dispatch_player_batch = AsyncMock(side_effect=lambda a: (a, [{"type": "cast_spell", "success": False}]))
    assert "roll damage" in (await ll.say("Grazen rolled 15 for Longsword attack."))[0]
    assert not loop.spent_npc_reactions and not loop.shielded_npcs


@pytest.mark.asyncio
async def test_typed_damage_sentence_before_done(monkeypatch):
    ll, loop = table(monkeypatch=monkeypatch)
    await ll.say("I attack the Bandit. I rolled 15 to hit.")
    await ll.say("I rolled 7 piercing damage. Done.", [
        {"type": "update_hp", "actor_uuid": "Bandit", "damage": 7}])
    assert len(hp_writes(ll)) == 1
    loop.advance_pc_turn.assert_called_once()
