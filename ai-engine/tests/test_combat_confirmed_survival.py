"""NPC attack narration follows the confirmed result, never the model's guess.

Rovina's Arcane Burst hit a Bandit for 15 and left it at 85 of 100 HP. The model had
already written that the burst "drops him", and the recap then described a second bandit.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from combat.choreography import outcome_text
from combat.loop import CombatLoop, _withhold_unconfirmed_narration
from config import settings

ATTACK = {"type": "attack_with_item", "attacker_uuid": "Actor.rovina",
          "item_name": "Arcane Burst", "target_token_id": "tok9"}
HIT = {"type": "attack_with_item", "success": True, "hit": True, "damageTotal": 15,
       "targetName": "Bandit", "targetHpBefore": 100, "targetHpAfter": 85}


def say(text):
    return {"type": "narrate", "text": text}


@pytest.fixture
def loop(monkeypatch):
    monkeypatch.setattr(settings, "combat_reaction_window_seconds", 0)
    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))
    foundry, llm, dispatcher, state, db = (AsyncMock() for _ in range(5))
    foundry.execute_js.return_value = {"result": None}
    foundry.get_multiattack_count.return_value = {"count": 1}
    state.get_snapshot = MagicMock(return_value="Board")
    state.clear_combat_snapshot = MagicMock()
    db.get_active_session_info.return_value = None
    fight = CombatLoop(foundry, llm, dispatcher, state, db)
    fight._npc_tokens = [
        {"id": "rov", "name": "Rovina", "hp": 48, "disposition": 1, "actorUuid": "Actor.rovina"},
        {"id": "tok9", "name": "Bandit", "hp": 100, "maxHp": 100, "disposition": -1, "actorUuid": "Actor.b"},
    ]
    fight._turn_order = ["rov", "tok9"]
    return fight


def chat(loop):
    return "\n".join(c.args[0] for c in loop.foundry.chat_message.await_args_list)


@pytest.mark.asyncio
async def test_surviving_target_is_reported_up_and_the_false_defeat_never_posts(loop):
    loop.llm.generate.return_value = {"actions": [
        say("Rovina raises her staff."), ATTACK, say("The burst drops him where he stands.")]}
    loop.dispatcher.execute_batch.return_value = [{"success": True}, HIT]
    await loop._process_npc_turn(loop._npc_tokens[0])

    sent = loop.dispatcher.execute_batch.await_args.args[0]
    assert [a["type"] for a in sent] == ["narrate", "attack_with_item"]
    assert sent[0]["text"] == "Rovina raises her staff."
    assert "**Bandit** is still up." in chat(loop)
    assert "85" not in chat(loop) and "100" not in chat(loop)
    assert loop._round_log[-1].endswith("→ tok9 for 15 damage; target still up")


@pytest.mark.asyncio
async def test_legendary_action_withholds_the_guess_too(loop):
    loop.foundry.execute_js.return_value = {"result": {"value": 1}}
    loop.llm.generate.return_value = {"actions": [ATTACK, say("The bandit is slain.")]}
    await loop._maybe_legendary_actions({"id": "tok9", "name": "Bandit"})
    assert [a["type"] for a in loop.dispatcher.execute_batch.await_args.args[0]] == ["attack_with_item"]


@pytest.mark.asyncio
async def test_an_attack_the_guard_blocks_leaves_no_claimed_result(loop):
    loop._npc_tokens[1]["disposition"] = 1           # an ally: friendly fire
    loop.llm.generate.return_value = {"actions": [ATTACK, say("The burst drops him.")]}
    await loop._process_npc_turn(loop._npc_tokens[0])
    loop.dispatcher.execute_batch.assert_not_awaited()
    assert "drops him" not in chat(loop)


@pytest.mark.asyncio
async def test_recap_sees_one_named_bandit_who_survived_the_hit(loop):
    loop._log_round_actions("Rovina", [ATTACK], [HIT])
    loop._npc_tokens = loop._npc_tokens[:1]          # the bandit has since fled
    loop._outcome = "flee"
    loop.llm.generate.return_value = {"actions": [say("The road is quiet.")]}
    await loop._end_combat()
    prompt = loop.llm.generate.await_args.kwargs["user_message"]
    remembered = loop.llm.remember_combat.await_args.args[0]
    for text in (prompt, remembered):
        assert "→ Bandit for 15 damage; target still up" in text
        assert "tok9" not in text
        assert "85" not in text
    assert "add no others" in prompt


@pytest.mark.asyncio
async def test_recap_tells_same_named_foes_apart(loop):
    twin = {"id": "tok10", "name": "Bandit", "hp": 9, "disposition": -1}
    loop._npc_tokens.append(twin)
    loop._log_round_actions("Rovina", [ATTACK], [dict(HIT, targetHpAfter=0)])
    loop._defeated["tok9"] = loop._npc_tokens[1]
    loop._outcome = "victory"
    loop.llm.generate.return_value = {"actions": [say("Quiet.")]}
    await loop._end_combat()
    prompt = loop.llm.generate.await_args.kwargs["user_message"]
    assert "→ Bandit (tok9) for 15 damage; target down" in prompt
    assert "Defeated: Bandit (tok9)" in prompt


def test_cue_claims_survival_only_when_foundry_confirmed_it():
    def text(**hp):
        result = {k: v for k, v in HIT.items() if not k.startswith("targetHp")} | hp
        return outcome_text("Rovina", ATTACK, result, {"tok9": "Bandit"}).text

    assert "still up" in text(targetHpAfter=1)
    assert "still up" not in text(targetHpAfter=0)
    assert "still up" not in text()


@pytest.mark.parametrize("claim", [
    "The burst drops him.", "The bandit falls.", "Rovina kills the bandit.",
    "He collapses, lifeless.", "The bandit goes down.", "He will trouble you no more."])
def test_defeat_claimed_before_the_attack_is_withheld(claim):
    assert _withhold_unconfirmed_narration([say(claim), ATTACK]) == [ATTACK]


def test_intent_and_turns_without_dice_keep_their_narration():
    intent = [say("Rovina drops into a crouch and gathers light."), ATTACK]
    assert _withhold_unconfirmed_narration(intent) == intent
    quiet = [{"type": "move_token"}, say("She steps over the dead.")]
    assert _withhold_unconfirmed_narration(quiet) == quiet


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_kind,verb", [("flee", "flees"), ("surrender", "surrenders")])
async def test_exit_uses_same_label_as_hit(loop, exit_kind, verb):
    loop._log_round_actions("Rovina", [dict(ATTACK, target_token_id="Actor.b")], [dict(HIT, target_token_id="tok9")])
    loop.llm.generate.return_value = {"actions": [], "exit": exit_kind}
    await loop._process_npc_turn(loop._npc_tokens[1])
    report = loop._name_targets("\n".join(loop._round_log))
    assert "→ Bandit for 15 damage; target still up" in report
    assert f"Bandit {verb}." in report
    assert "tok9" not in report


def test_miss_cannot_imply_a_defeat(loop):
    loop._log_round_actions("Rovina", [ATTACK], [dict(HIT, hit=False, damageTotal=0, targetHpAfter=0)])
    assert loop._round_log[-1].endswith("and missed")


def test_no_guessed_defeat_in_dialogue():
    speech = {"type": "speak", "npc_name": "Rovina", "text": "He's down!"}
    assert _withhold_unconfirmed_narration([say("The bandit fell."), ATTACK, speech]) == [ATTACK]


@pytest.mark.asyncio
async def test_later_namesake_disambiguates_earlier_exit(loop):
    loop._log_round_actions("Rovina", [ATTACK], [HIT])
    loop.llm.generate.return_value = {"actions": [], "exit": "flee"}
    await loop._process_npc_turn(loop._npc_tokens[1])
    loop._names_seen["tok10"] = "Bandit"
    report = loop._build_round_log()
    assert "→ Bandit (tok9)" in report
    assert "Bandit (tok9) flees." in report


@pytest.mark.asyncio
async def test_legendary_speech_does_not_replace_attack(loop):
    loop.foundry.execute_js.return_value = {"result": {"value": 1}}
    intent = {"type": "speak", "text": "Stand back!"}
    loop.llm.generate.return_value = {"actions": [
        intent, {"type": "speak", "text": "He's down!"}, ATTACK, {"type": "whisper", "message": "He fell!"}]}
    await loop._maybe_legendary_actions({"id": "tok9", "name": "Bandit"})
    assert [a["type"] for a in loop.dispatcher.execute_batch.await_args.args[0]] == ["speak", "attack_with_item"]
