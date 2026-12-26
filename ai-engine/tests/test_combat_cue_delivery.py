import asyncio
from unittest.mock import AsyncMock

from combat.choreography import (
    CombatChoreographer,
    Cue,
    hp_fraction,
    wound_tier,
    boss_phase,
)


class Foundry:
    def __init__(self, response=None, error=False):
        self.chat_message = AsyncMock()
        self.execute_js = AsyncMock(return_value=response or {"result": True})
        if error:
            self.execute_js.side_effect = RuntimeError("unavailable")


def run(coro):
    return asyncio.run(coro)


def test_hp_bad_inputs_boundaries_and_phases():
    assert hp_fraction(None, 10) is None
    assert hp_fraction(1, 0) is None
    assert hp_fraction("bad", 10) is None
    assert hp_fraction(-3, 10) == 0
    assert [wound_tier(n, 100) for n in [0, 25, 50, 75, 99, 100]] == [
        "down",
        "critical",
        "bloodied",
        "wounded",
        "grazed",
        "unhurt",
    ]
    assert [boss_phase(n, 100) for n in [None, 0, 67, 66, 34, 33]] == [
        None,
        None,
        1,
        2,
        2,
        3,
    ]


def test_telegraph_outcomes_visual_fallback_and_error():
    f = Foundry({"result": False})
    c = CombatChoreographer(f, {"sequencer": {}, "autoanimations": {}})
    assert run(
        c.telegraph(
            {"id": "e", "name": "Drake"},
            [
                {
                    "type": "attack_with_item",
                    "item_name": "Fireball",
                    "target_token_id": "p",
                },
                {"type": "cast_spell"},
                {"type": "narrate"},
                "bad",
            ],
            {"p": "Aria"},
        )
    )[0].text.endswith("—")
    assert c.sent[0].via == "chat"
    assert "Fireball" not in c.sent[0].text
    assert c.sent[1].text
    assert run(c.telegraph({"hidden": True}, [], {})) == []
    assert run(
        c.outcomes(
            "Drake",
            [{"type": "attack", "target_token_id": "p"}],
            [{"damage": 12}],
            {"p": "Aria"},
            {"p": 40},
        )
    )[0].effect
    assert f.execute_js.await_count == 0  # autoanimations owns effects
    f2 = Foundry({"result": False})
    f2.execute_js.side_effect = [{"result": False}, {"result": True}]
    c2 = CombatChoreographer(f2, {"sequencer": {}})
    cue = run(c2.emit(Cue("outcome", "hit", target_id="p", effect="spark")))
    assert cue.via == "ping" and f2.execute_js.await_count == 2
    f3 = Foundry(error=True)
    assert (
        run(
            CombatChoreographer(f3).emit(
                Cue("outcome", "hit", target_id="p", effect="x")
            )
        ).via
        == "chat"
    )


def test_observe_hp_boss_wounds_exit_arrival_and_reset():
    f = Foundry()
    c = CombatChoreographer(f, {"bossbar": {}})
    token = {
        "id": "boss",
        "name": "Dragon",
        "boss": True,
        "data": {"attributes": {"hp": {"value": 100, "max": 100}}},
    }
    assert run(c.observe_hp([token])) == []
    token["data"]["attributes"]["hp"]["value"] = 60
    assert len(run(c.observe_hp([token]))) == 2
    token["data"]["attributes"]["hp"]["value"] = 20
    assert len(run(c.observe_hp([token]))) == 2
    assert run(c.observe_hp([{"id": "hidden", "hidden": True}])) == []
    assert run(c.exit_cue("guard", "surrender")).kind == "surrender"
    assert run(c.exit_cue("guard", "other")).kind == "flee"
    assert run(c.arrival_cue([{"name": "Scout"}])).text.endswith("joins the fight!")
    assert run(c.arrival_cue([{"hidden": True}])) is None
    c.reset()
    assert not c.sent and not c._wounds and not c._phases


def test_only_confirmed_actions_get_outcome_cues():
    c = CombatChoreographer(live=False)
    actions = [
        {"type": kind}
        for kind in (
            "grapple",
            "apply_condition",
            "place_token",
            "move_token",
            "attack",
        )
    ]
    lines = run(c.telegraph({"name": "Scout"}, actions, {}))
    assert any("grapple" in x.text for x in lines)
    assert any("hinder" in x.text for x in lines)
    assert any("answers" in x.text for x in lines)
    results = [{}, dict(condition="prone"), {}, dict(success=True), dict(hit=True)]
    cues = run(c.outcomes("Scout", actions + [None], results + [{}], {}))
    assert len(cues) == 3
    assert "prone" in cues[0].text and "repositions" in cues[1].text and cues[2].effect
    assert run(c.observe_hp([dict(id="n", hp="unknown", maxHp=12)])) == []


def test_chat_and_effect_failures_do_not_stop_combat():
    fc = Foundry({"result": False})
    fc.chat_message.side_effect = OSError()
    c = CombatChoreographer(fc)
    cue = run(c.emit(Cue("outcome", "hit", target_id="p", effect="spark")))
    assert cue.via == "chat" and c.sent == [cue]
