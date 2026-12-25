"""A fight takes in the creatures it involves, and a typed result answers the check asked for."""

from unittest.mock import AsyncMock

from foundry.chat_listener import _TYPED_ROLL, _answers
from foundry.client import FoundryClient
from foundry.map_brief import fight_tokens
from foundry.stage import door_update_js
from tests.test_chat_listener_review_cov2 import make, run


def tok(i, x, **kw):
    return {"id": i, "x": x, "y": 0, "disposition": -1, "hidden": True, **kw}


TOKENS = [tok("pc", 0, disposition=1), tok("near", 300), tok("far", 4000), tok("parked", 9000, hidden=False)]
MAP = {"grid": {"size": 100}, "rect": {"x": 0, "y": 0, "width": 5000, "height": 500}, "party": [{"id": "pc", "x": 0, "y": 0}]}


def fight(combatants):
    ll = make()
    ll.foundry.get_scene_tokens = AsyncMock(return_value=TOKENS)
    ll.foundry.execute_js = AsyncMock(return_value={"result": {**MAP, "combatants": combatants}})
    return [t["id"] for t in run(fight_tokens(ll.foundry))]


def test_a_fight_is_foundrys_combatants_or_else_those_in_view():
    assert fight(["pc", "far"]) == ["pc", "far"]
    assert fight([]) == ["pc"]


def test_only_a_bare_result_reads_as_a_typed_roll():
    for text in ("20", "I got a 14", "rolled 7!", "nat 20"):
        assert _TYPED_ROLL.fullmatch(text)
    for text in ("I take 2 steps", "20 gold for the sword", "attack"):
        assert not _TYPED_ROLL.fullmatch(text)


def test_a_roll_answers_only_the_check_it_is_for():
    seen = "perception (private DC 14) for spotting the attack"
    assert _answers(seen, "skill", "perception") and _answers(seen, "", "")
    assert not _answers(seen, "attack", "") and not _answers(seen, "save", "dexterity")
    assert not _answers(seen, "skill", "stealth")
    assert _answers("dex saving throw (private DC 15)", "save", "dexterity")
    assert _answers("Longbow attack", "attack", "")


def test_a_typed_result_is_echoed_without_the_private_check():
    ll = make()
    ll.narrative_sink.narration = AsyncMock()
    run(ll._process_degraded_input("11 (requested check: perception (private DC 14) for secret pit)", "Aria"))
    said = ll.narrative_sink.narration.await_args.args[0]
    assert "11" in said and "DC" not in said and "pit" not in said


def test_starting_twice_hears_each_message_once():
    f = FoundryClient()
    ll = make()
    f.subscribe("chat-events", ll.handle_message)
    f.subscribe("chat-events", ll.handle_message)
    assert len(f._handlers["chat-events"]) == 1


def test_a_door_id_that_does_not_exist_opens_nothing():
    js = door_update_js("typo", "tok", "open")
    assert js.index("no door with id") < js.index("tokenId.toLowerCase")


def test_a_decoration_without_hit_points_does_not_stop_the_roster_being_read():
    from tests.test_combat_loop_review_cov2 import _loop
    loop = _loop()
    loop.foundry.execute_js = AsyncMock(return_value={"result": {"foe": {"hp": 0}, "chest": {"conditions": []}}})
    assert [t["id"] for t in run(loop._live_tokens([{"id": "foe"}, {"id": "chest"}]))] == ["foe"]


def test_a_save_a_monster_forces_is_remembered_for_the_player():
    from tests.test_combat_loop_review_cov2 import _loop
    loop, ll = _loop(), make()
    loop.on_result = ll._remember_check
    loop.dispatcher.execute_batch = AsyncMock(return_value=[
        {"type": "use_save_item", "success": True, "ability": "dex", "dc": 13, "item": "Breath", "deferred_players": ["Aria"]}])
    run(loop._dispatch([{}]))
    assert "dex saving throw (private DC 13)" in next(iter(ll._pending_checks.values()))


def test_typed_roll_during_pause_keeps_the_pending_check():
    ll = make()
    ll._running = False
    ll._is_player_message = AsyncMock(return_value=True)
    ll._pending_checks["user1"] = "perception"
    run(ll.handle_message({"author": {"id": "user1"}, "content": "18"}))
    ll._is_player_message.assert_awaited_once()
    assert ll._pending_checks == {"user1": "perception"}
