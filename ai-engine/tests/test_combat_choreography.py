"""Combat choreography: telegraphs without spoilers, wounds, boss phases,
outcome-synced visuals, and visible exits/arrivals.

The presenter must never invent a result: telegraphs describe a wind-up
only, effects play only for confirmed outcomes, and every Foundry failure
degrades to chat. No test here touches a live Foundry or an LLM.
"""

import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from combat.choreography import (
    CombatChoreographer, boss_phase, outcome_text, telegraph_text, wound_tier,
)

NAMES = {"p1": "Thalia", "n1": "Goblin", "b1": "Dragon"}


class FakeFoundry:
    """Records every write the choreographer attempts; can be made to fail."""

    def __init__(self, fail_js=False, fail_chat=False):
        self.chats = []
        self.js = []
        self.fail_js = fail_js
        self.fail_chat = fail_chat

    async def chat_message(self, text, speaker="", whisper=None):
        if self.fail_chat:
            raise RuntimeError("chat down")
        self.chats.append(text)
        return {}

    async def execute_js(self, js):
        self.js.append(js)
        if self.fail_js:
            raise RuntimeError("browser gone")
        return {"result": True}


def _choreo(modules=None, fail_js=False, live=True):
    foundry = FakeFoundry(fail_js=fail_js)
    return CombatChoreographer(foundry, modules or {}, live=live), foundry


# ---------------------------------------------------------------------------
# Telegraphs: visible intent, zero spoilers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("item", ["Scimitar", "Ray of Frost"])
def test_telegraph_attack_names_actor_and_target_without_outcome(item):
    text = telegraph_text("Goblin", {"type": "attack_with_item", "item_name": item,
                                     "target_token_id": "p1"}, NAMES)
    assert "Goblin" in text and "Thalia" in text and item not in text
    assert not re.search(r"\d+\s*(damage|dmg|hp|d6|d8)", text.lower())
    assert "hit" not in text.lower() and "miss" not in text.lower()


def test_telegraph_never_names_the_spell_being_cast():
    text = telegraph_text("Cultist", {"type": "cast_spell", "spell_name": "Fireball",
                                      "target_token_id": "p1"}, NAMES)
    assert "Fireball" not in text
    assert "casting" in text and "Thalia" in text


def test_telegraph_move_and_silent_types():
    assert "shifts position" in telegraph_text("Goblin", {"type": "move_token"}, NAMES)
    assert telegraph_text("Goblin", {"type": "narrate", "text": "It roars."}, NAMES) is None
    assert telegraph_text("Goblin", {"type": "update_hp", "amount": -5}, NAMES) is None


@pytest.mark.asyncio
async def test_telegraph_skips_hidden_actor_and_fires_no_visual():
    choreo, foundry = _choreo({"sequencer": {}})
    hidden = {"id": "n9", "name": "Assassin", "hidden": True}
    assert await choreo.telegraph(hidden, [{"type": "attack_with_item", "target_token_id": "p1"}], NAMES) == []
    visible = {"id": "n1", "name": "Goblin"}
    cues = await choreo.telegraph(visible, [{"type": "attack_with_item", "target_token_id": "p1"}], NAMES)
    assert len(cues) == 1 and foundry.chats == [cues[0].text]
    assert foundry.js == []  # no effect may play before its outcome exists


# ---------------------------------------------------------------------------
# Wounds and boss phases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("hp,max_hp,tier", [
    (40, 40, "unhurt"), (39, 40, "grazed"), (31, 40, "grazed"),
    (30, 40, "wounded"), (20, 40, "bloodied"), (11, 40, "bloodied"),
    (10, 40, "critical"), (1, 40, "critical"), (0, 40, "down"),
    (None, 40, None), (10, None, None), (10, 0, None),
])
def test_wound_tier_boundaries(hp, max_hp, tier):
    assert wound_tier(hp, max_hp) == tier


@pytest.mark.parametrize("hp,phase", [(90, 1), (67, 1), (66, 2), (34, 2), (33, 3), (5, 3), (0, None)])
def test_boss_phase_thresholds(hp, phase):
    assert boss_phase(hp, 100) == phase


def _live(tid, name, hp, max_hp, **extra):
    return {"id": tid, "name": name, "hp": hp, "maxHp": max_hp, **extra}


@pytest.mark.asyncio
async def test_wound_announced_once_per_tier_change():
    choreo, foundry = _choreo()
    tok = _live("n1", "Goblin", 40, 40)
    assert await choreo.observe_hp([tok]) == []          # first sight: baseline only
    tok = _live("n1", "Goblin", 18, 40)
    cues = await choreo.observe_hp([tok])
    assert len(cues) == 1 and "bloodied" in cues[0].text and "Goblin" in cues[0].text
    assert await choreo.observe_hp([tok]) == []          # unchanged tier: silent
    cues = await choreo.observe_hp([_live("n1", "Goblin", 30, 40)])
    assert len(cues) == 1 and "wounded" in cues[0].text  # healing shows too


@pytest.mark.asyncio
async def test_boss_phases_announced_once_nonboss_never():
    choreo, _ = _choreo()
    boss = _live("b1", "Dragon", 100, 100, boss=True)
    await choreo.observe_hp([boss])
    cues = await choreo.observe_hp([_live("b1", "Dragon", 60, 100, boss=True)])
    assert [c.kind for c in cues] == ["wound", "boss_phase"]
    assert "fight changes" in cues[1].text
    assert await choreo.observe_hp([_live("b1", "Dragon", 55, 100, boss=True)]) == []
    cues = await choreo.observe_hp([_live("b1", "Dragon", 20, 100, boss=True)])
    assert any(c.kind == "boss_phase" and "desperate" in c.text for c in cues)

    mook, _ = _choreo()
    await mook.observe_hp([_live("n1", "Goblin", 40, 40)])
    cues = await mook.observe_hp([_live("n1", "Goblin", 10, 40)])
    assert cues and all(c.kind == "wound" for c in cues)


@pytest.mark.asyncio
async def test_observe_hp_skips_unknown_max_and_hidden():
    choreo, foundry = _choreo()
    assert await choreo.observe_hp([{"id": "x", "name": "Mystery", "hp": 3}]) == []
    assert await choreo.observe_hp([_live("h", "Lurker", 1, 40, hidden=True)]) == []
    assert foundry.chats == []


# ---------------------------------------------------------------------------
# Outcomes: visuals only follow confirmed results
# ---------------------------------------------------------------------------

ATTACK = {"type": "attack_with_item", "item_name": "Scimitar", "target_token_id": "p1"}


@pytest.mark.asyncio
async def test_outcome_hit_plays_effect_miss_and_failure_do_not():
    choreo, foundry = _choreo({"sequencer": {}})
    cues = await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": True, "damageTotal": 12}],
                                 NAMES, {"p1": 40})
    assert "connects" in cues[0].text and "12 damage" in cues[0].text and "Thalia" in cues[0].text
    assert len(foundry.js) == 1 and "Sequencer" in foundry.js[0] and "searchFor" in foundry.js[0]

    choreo, foundry = _choreo({"sequencer": {}})
    cues = await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": False}], NAMES)
    assert "swings wide" in cues[0].text and foundry.js == []

    choreo, foundry = _choreo({"sequencer": {}})
    cues = await choreo.outcomes("Goblin", [ATTACK], [{"success": False, "error": "no target"}], NAMES)
    assert "fails to take hold" in cues[0].text and foundry.js == []


def test_outcome_ignores_narration_and_unconfirmed_shapes():
    assert outcome_text("Goblin", {"type": "narrate"}, {"success": True}, NAMES) is None
    assert outcome_text("Goblin", ATTACK, {"damage": 9}, NAMES) is not None  # damage alone still confirms
    assert outcome_text("Goblin", ATTACK, "not-a-result", NAMES) is None


@pytest.mark.asyncio
async def test_visual_falls_back_to_ping_then_chat_never_raises():
    # No Sequencer: core canvas ping carries the visual.
    choreo, foundry = _choreo({})
    await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": True, "damage": 4}], NAMES)
    assert len(foundry.js) == 1 and "canvas.ping" in foundry.js[0]

    # AutoAnimations already animates the roll: no second visual, chat remains.
    choreo, foundry = _choreo({"autoanimations": {}})
    cues = await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": True, "damage": 4}], NAMES)
    assert foundry.js == [] and cues[0].via == "autoanimations" and foundry.chats

    # A dead browser loses the visual, never the cue, and never raises.
    choreo, foundry = _choreo({"sequencer": {}}, fail_js=True)
    cues = await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": True, "damage": 4}], NAMES)
    assert cues[0].via == "chat" and foundry.chats == [cues[0].text]


@pytest.mark.asyncio
async def test_dry_run_records_without_touching_foundry():
    choreo, foundry = _choreo(live=False)
    await choreo.telegraph({"id": "n1", "name": "Goblin"}, [ATTACK], NAMES)
    await choreo.outcomes("Goblin", [ATTACK], [{"success": True, "hit": True, "damage": 4}], NAMES)
    assert foundry.chats == [] and foundry.js == []
    assert [c.kind for c in choreo.sent] == ["telegraph", "outcome"]


# ---------------------------------------------------------------------------
# Exits and arrivals are unmissable and distinct
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_surrender_and_retreat_read_differently():
    choreo, _ = _choreo()
    surrender = await choreo.exit_cue("Goblin", "surrender")
    flee = await choreo.exit_cue("Goblin", "flee")
    assert "surrenders" in surrender.text and "retreating" not in surrender.text
    assert "retreating" in flee.text and "surrenders" not in flee.text


@pytest.mark.asyncio
async def test_arrival_cue_names_every_arrival():
    choreo, foundry = _choreo()
    cue = await choreo.arrival_cue([{"name": "Ogre"}, {"name": "Shaman"}])
    assert "Reinforcements arrive" in cue.text and "Ogre" in cue.text and "Shaman" in cue.text
    assert await choreo.arrival_cue([]) is None


# ---------------------------------------------------------------------------
# Loop wiring: telegraph precedes the confirmed outcome in real chat order
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_loop_telegraphs_before_outcome_and_announces_exit(monkeypatch):
    from combat.loop import CombatLoop

    monkeypatch.setattr("combat.tactics.build_tactical_snapshot", AsyncMock(return_value=""))
    foundry, llm, dispatcher, state, db = (AsyncMock() for _ in range(5))
    state.get_snapshot = lambda: "Board"
    loop = CombatLoop(foundry, llm, dispatcher, state, db)
    loop._reaction_window = AsyncMock()
    loop._pc_tokens = [{"id": "p1", "name": "Thalia", "hp": 20, "maxHp": 40, "disposition": 1}]
    npc = {"id": "n1", "name": "Goblin", "actorUuid": "Actor.n1", "disposition": -1}
    loop._npc_tokens = [npc]
    llm.generate.return_value = {"actions": [dict(ATTACK)]}
    dispatcher.execute_batch.return_value = [{"success": True, "hit": True, "damageTotal": 12}]

    await loop._process_npc_turn(npc)
    chats = [c.args[0] for c in foundry.chat_message.await_args_list]
    telegraph_at = next(i for i, m in enumerate(chats) if "prepares to strike" in m)
    outcome_at = next(i for i, m in enumerate(chats) if "connects" in m)
    assert telegraph_at < outcome_at

    llm.generate.return_value = {"exit": "surrender", "actions": []}
    await loop._process_npc_turn(npc)
    assert "surrenders" in foundry.chat_message.await_args.args[0]


@pytest.mark.asyncio
async def test_resolved_target_drives_name_impact_and_effect():
    choreo, _ = _choreo({"sequencer": {}})
    result = {"success": True, "hit": True, "damageTotal": 15, "target_token_id": "p1"}
    cues = await choreo.outcomes("Goblin", [dict(ATTACK, target_token_id="Actor.alias")], [result], NAMES, {"p1": 100})
    assert cues[0].target_id == "p1"
    assert "Thalia" in cues[0].text and "heavy" in cues[0].text
