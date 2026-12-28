"""Player combat narration cannot imply a defeat the live result disproves.

Dragonlance rehearsal 2026-12-27 (playtest/reports/dragonlance-20261227-1956):
Biti's damage roll reduced the Bandit from 78 to 70 HP, yet the narration had
his legs give out, dropped his weapon, folded onto the stone and lay still.
The recap kept 70 HP and survival — only the narration (chat + TTS) lied.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from combat.loop import _withhold_unconfirmed_narration
from foundry.chat_listener import ChatListener
from foundry.narration_guard import (
    confirmed_survivor,
    guard_actions,
    guard_narration_text,
    implies_defeat,
    result_hp_after,
)

FALSE_DEFEAT = "His legs give out. He drops his weapon, folds onto the stone, and lies still."
# Biti's player-reported damage: the Bandit takes 8, 78 -> 70 HP, still up.
SURVIVED = [{"type": "update_hp", "actor_uuid": "Actor.bandit", "damage": 8,
             "hp_before": 78, "success": True}]


# ---------------------------------------------------------------------------
# Survival is read from the live result, never guessed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("result,expected", [
    ({"type": "attack_with_item", "success": True, "hit": True, "targetHpAfter": 70}, 70.0),
    ({"type": "attack_with_item", "success": True, "hit": True, "targetHpBefore": 78, "damageTotal": 8}, 70.0),
    ({"type": "update_hp", "success": True, "hp_before": 78, "damage": 8}, 70.0),
    ({"type": "update_hp", "success": True, "hp_before": 78, "damage": -5}, 83.0),  # healing
    ({"type": "update_hp", "success": True, "hp_before": 5, "damage": 8}, 0.0),     # clamped kill
    ({"type": "update_hp", "success": True, "hp_after": 70, "damage": 8}, 70.0),
    ({"type": "update_hp", "success": True, "damage": 8}, None),                    # HP unknown
    ({"type": "update_hp", "success": False, "hp_before": 78, "damage": 8}, None),  # failed write
    ({"type": "attack_with_item", "success": True, "hit": False, "targetHpAfter": 78}, None),
    ({"type": "roll", "success": True}, None),
    ("not a result", None),
])
def test_hp_after_comes_only_from_confirmed_results(result, expected):
    assert result_hp_after(result) == expected


def test_survivor_requires_hp_above_zero():
    assert confirmed_survivor(SURVIVED)
    assert not confirmed_survivor([dict(SURVIVED[0], hp_before=8)])   # 8 - 8 = 0: down
    assert not confirmed_survivor([dict(SURVIVED[0], hp_before=5)])   # overkill: down
    assert not confirmed_survivor([])
    assert not confirmed_survivor([{"type": "update_hp", "success": True, "damage": 8}])


# ---------------------------------------------------------------------------
# Defeat language, including the exact rehearsal phrasing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    FALSE_DEFEAT,
    "His legs give out.",
    "He drops his weapon.",
    "She folds onto the stone.",
    "The bandit lies still.",
    "He collapses, lifeless.",
    "The bandit is down.",
    "Her knees buckle and she falls to the ground.",
    "He goes limp.",
    "The bandit is defeated.",
    "He will trouble you no more.",
])
def test_defeat_language_is_recognised(text):
    assert implies_defeat(text)


@pytest.mark.parametrize("text", [
    "Rovina drops into a crouch and gathers light.",
    "The bolt tears into the Bandit's shoulder.",
    "He staggers back, still standing, sword raised.",
    "The room falls silent.",
    "",
])
def test_intent_and_survival_language_is_not_defeat(text):
    assert not implies_defeat(text)


# ---------------------------------------------------------------------------
# The guard itself
# ---------------------------------------------------------------------------

def test_rehearsal_phrase_is_stripped_from_survivor_narration():
    text = f"The bolt tears into the Bandit's shoulder. {FALSE_DEFEAT}"
    cleaned = guard_narration_text(text, SURVIVED)
    assert cleaned == "The bolt tears into the Bandit's shoulder."
    assert not implies_defeat(cleaned)


def test_all_defeat_text_becomes_a_plain_still_standing_line():
    cleaned = guard_narration_text(FALSE_DEFEAT, SURVIVED)
    assert cleaned == "The target is still standing."
    assert "70" not in cleaned and "78" not in cleaned  # survival only, no HP numbers


def test_named_survivor_is_named_in_the_fallback():
    hit = [{"type": "attack_with_item", "success": True, "hit": True,
            "targetName": "Bandit", "targetHpBefore": 78, "targetHpAfter": 70}]
    assert guard_narration_text("The bandit falls.", hit) == "**Bandit** is still standing."


def test_down_or_unknown_targets_keep_their_narration():
    down = [{"type": "attack_with_item", "success": True, "hit": True, "targetHpAfter": 0}]
    assert guard_narration_text("The bandit falls.", down) == "The bandit falls."
    assert guard_narration_text(FALSE_DEFEAT, []) == FALSE_DEFEAT
    assert guard_narration_text(FALSE_DEFEAT, [{"type": "roll", "success": True}]) == FALSE_DEFEAT


def test_guard_actions_sanitises_narrate_and_speak_without_mutating():
    actions = [
        {"type": "narrate", "text": FALSE_DEFEAT},
        {"type": "speak", "npc_name": "Rovina", "text": "He's down, I killed him!"},
        {"type": "update_hp", "actor_uuid": "Actor.bandit", "damage": 8},
    ]
    guarded = guard_actions(actions, SURVIVED)
    assert guarded[0]["text"] == "The target is still standing."
    assert not implies_defeat(guarded[1]["text"])
    assert guarded[2] is actions[2]
    assert actions[0]["text"] == FALSE_DEFEAT  # original untouched for logging/retry


def test_npc_turn_withholds_the_rehearsal_phrase_before_dice():
    attack = {"type": "attack_with_item", "attacker_uuid": "Actor.r",
              "item_name": "Arcane Burst", "target_token_id": "tok9"}
    actions = [{"type": "narrate", "text": FALSE_DEFEAT}, attack]
    assert _withhold_unconfirmed_narration(actions) == [attack]


# ---------------------------------------------------------------------------
# Player turn: draft withheld, confirmed narration guarded before dispatch
# ---------------------------------------------------------------------------

def _player_turn(followup_text):
    llm = MagicMock()
    llm._conversation_history = []
    llm.generate = AsyncMock(return_value={"actions": [{"type": "narrate", "text": followup_text}]})

    async def stream(**kwargs):
        llm.request = kwargs
        text = json.dumps({"actions": [
            {"type": "narrate", "text": FALSE_DEFEAT},
            {"type": "update_hp", "actor_uuid": "Actor.bandit", "damage": 8},
        ]})
        yield text
        llm._conversation_history.extend([
            {"role": "user", "content": kwargs["user_message"]},
            {"role": "assistant", "content": text},
        ])

    llm.generate_stream = stream
    listener = ChatListener(MagicMock(), llm, MagicMock(), MagicMock(), AsyncMock())
    listener.state_tracker.state.player_actors = {"Biti": "p"}
    listener.db.get_active_session_info.return_value = {"session_id": "s"}
    listener._event_store = AsyncMock()
    listener._referee.adjudicate_batch = AsyncMock(side_effect=lambda batch: [
        SimpleNamespace(approved=True, action=a) for a in batch])
    listener.dispatcher.execute_batch = AsyncMock(side_effect=lambda batch: [
        {"type": a["type"], "success": True,
         **({"hp_before": 78, "damage": a.get("damage")} if a["type"] == "update_hp" else {})}
        for a in batch])
    listener._place_referenced_combatants = AsyncMock()
    return listener


@pytest.mark.asyncio
async def test_player_damage_narration_cannot_imply_defeat_at_70_hp():
    listener = _player_turn(f"The crossbow bolt slams home. {FALSE_DEFEAT}")
    actions, _ = await listener._process_player_input("8 damage", "Biti", "", "")

    sent = [a for c in listener.dispatcher.execute_batch.await_args_list for a in c.args[0]]
    # The pre-result draft ("legs give out...") was never dispatched: update_hp
    # resolves first, then exactly one guarded narration follows it.
    assert [a["type"] for a in sent] == ["update_hp", "narrate"]
    assert sent[-1]["text"] == "The crossbow bolt slams home."
    assert not implies_defeat(sent[-1]["text"])
    assert [a["type"] for a in actions] == ["update_hp", "narrate"]
    # The follow-up prompt itself carries the survival rule and the live HP.
    prompt = listener.llm.generate.await_args.kwargs["user_message"]
    assert "survived" in prompt and "hp_before" in prompt
    # History remembers the guarded text, not the false defeat.
    assert FALSE_DEFEAT not in str(listener.llm._conversation_history)


@pytest.mark.asyncio
async def test_audio_gets_the_same_guarded_text_as_chat():
    """execute_narrate posts one text to chat and spawns TTS from that text."""
    from actions.executors import execute_narrate

    guarded = guard_actions([{"type": "narrate", "text": FALSE_DEFEAT}], SURVIVED)[0]["text"]
    foundry = MagicMock()
    foundry.chat_message = AsyncMock(return_value={"ok": True})
    foundry._get_speaker_name = MagicMock(return_value="GM")
    with patch("actions.executors.tts_playback") as mock_tts, \
            patch("actions.executors.spawn") as mock_spawn:
        mock_tts.is_active.return_value = True
        await execute_narrate(guarded, foundry)

    chat_text = foundry.chat_message.call_args[0][0]
    audio_text = mock_tts.narrate.call_args[0][0]
    assert chat_text == audio_text == "The target is still standing."
    assert not implies_defeat(audio_text)
    mock_spawn.assert_called_once()


@pytest.mark.parametrize("before,after", [(None, 70), (78, 0), (5, 70)])
def test_confirmed_token_write_beats_missing_or_stale_pre_read(before, after):
    result = dict(SURVIVED[0], hp_before=before, result={"success": True, "results": [
        {"attribute": "system.attributes.hp.value", "newValue": after},
    ]})
    assert result_hp_after(result) == after
    assert confirmed_survivor([result]) == (after > 0)


def test_last_confirmed_hit_controls_survival():
    lethal = dict(SURVIVED[0], hp_before=70, damage=70)
    assert guard_narration_text("The Bandit falls.", [*SURVIVED, lethal]) == "The Bandit falls."
    failed = dict(lethal, result={"success": False})
    assert confirmed_survivor([*SURVIVED, failed])


def test_successive_item_hits_use_final_token_hp():
    hit = {"type": "attack_with_item", "target_token_id": "t", "targetHpAfter": 4}
    assert not confirmed_survivor([hit, dict(hit, targetHpAfter=0)])
    assert confirmed_survivor([hit, dict(hit, target_token_id="other", targetHpAfter=0)])


def test_mixed_volley_and_temp_hp():
    assert result_hp_after({"result": {"hit": False, "targetHpAfter": 78}}) is None
    assert result_hp_after({"type": "update_hp", "hp_before": 5, "damage": 8,
                            "result": {"results": [{"attribute": "system.attributes.hp.temp"}]}}) == 5
    results = [{"targetName": "Goblin", "targetHpAfter": 0}, {"targetName": "Bandit", "targetHpAfter": 70}]
    assert guard_narration_text("Goblin dies. Bandit is dead.", results) == "Goblin dies."
    assert not confirmed_survivor([{"damage": -5, "hp_before": 2}])
    assert implies_defeat("He's down!")
    assert not implies_defeat("The bolt falls short.")


@pytest.mark.asyncio
async def test_rejected_damage_is_visible_to_followup():
    listener = _player_turn("The result is uncertain.")
    listener._referee.adjudicate_batch.side_effect = lambda batch: [
        SimpleNamespace(approved=False, action=a, reason="Missing token") for a in batch]
    await listener._process_player_input("8 damage", "Biti", "", "")
    assert "Missing token" in listener.llm.generate.call_args.kwargs["user_message"]


def test_mixed_foundry_hp_writes_retain_defeat():
    results = [{"type": "update_hp", "actor_uuid": name, "result": {"targetName": name, "results": [
        {"attribute": "system.attributes.hp.value", "newValue": hp}]}} for name, hp in [("Goblin", 0), ("Bandit", 12)]]
    assert guard_narration_text("The goblin dies. The bandit dies.", results) == "The goblin dies."


def test_confirmed_prone_allows_falling_but_not_death():
    hit = {"type": "update_hp", "actor_uuid": "Actor.b", "targetName": "Bandit", "hp_after": 12}
    prone = {"type": "apply_condition", "actor_uuid": "Actor.b", "condition": "prone", "success": True}
    fall = "The Bandit falls to the ground."
    assert guard_narration_text(fall, [hit, prone]) == fall
    assert guard_narration_text(fall + " He dies.", [hit, prone]) == fall
    assert guard_narration_text("The Bandit falls to the ground and dies.", [hit, prone]) == "**Bandit** is still alive."
    for changed in (dict(actor_uuid="Actor.a"), dict(success=False), dict(result={"success": False})):
        assert guard_narration_text(fall, [hit, {**prone, **changed}]) != fall
    assert guard_narration_text(fall, [hit, prone, dict(prone, type="remove_condition")]) != fall
