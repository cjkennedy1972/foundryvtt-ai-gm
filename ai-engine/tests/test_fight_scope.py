"""A fight takes in the creatures it involves, and a typed result answers the check asked for."""

from unittest.mock import AsyncMock

from foundry.chat_listener import _TYPED_ROLL
from tests.test_chat_listener_review_cov2 import make, run


def tok(i, x, **kw):
    return {"id": i, "x": x, "y": 0, "disposition": -1, "hidden": True, **kw}


TOKENS = [tok("pc", 0, disposition=1), tok("near", 300), tok("far", 4000), tok("parked", 9000, hidden=False)]
MAP = {"grid": {"size": 100}, "rect": {"x": 0, "y": 0, "width": 5000, "height": 500}, "party": [{"id": "pc", "x": 0, "y": 0}]}


def fight(combatants):
    ll = make()
    ll.foundry.get_scene_tokens = AsyncMock(return_value=TOKENS)
    ll.foundry.execute_js = AsyncMock(return_value={"result": {**MAP, "combatants": combatants}})
    return [t["id"] for t in run(ll._fight_tokens())]


def test_a_fight_is_foundrys_combatants_or_else_those_near_the_party():
    assert fight(["pc", "far"]) == ["pc", "far"]
    assert fight([]) == ["pc", "near"]


def test_only_a_bare_result_reads_as_a_typed_roll():
    for text in ("20", "I got a 14", "rolled 7!", "nat 20"):
        assert _TYPED_ROLL.fullmatch(text)
    for text in ("I take 2 steps", "20 gold for the sword", "attack"):
        assert not _TYPED_ROLL.fullmatch(text)
