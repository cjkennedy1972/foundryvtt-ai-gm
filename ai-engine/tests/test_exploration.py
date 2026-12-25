"""Walking around the map: rooms entered, dangers noticed or sprung, searches, and what is remembered."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from foundry.scripts import teardown_by_flag
from scene import exploration as ex
from tests.test_map_space import WALL_N, WALL_S, door, pc, world

run = asyncio.run


class Foundry:
    """Holds one map; keeps what is saved to it, as the real one would."""

    def __init__(self, data):
        self.data, self.saved, self.handlers, self.broken = data, [], {}, False

    def subscribe(self, channel, handler):
        self.handlers[channel] = handler

    async def execute_js(self, js):
        if "const {scene, flags" in js:
            if self.broken:
                raise ConnectionError("down")
            payload = json.JSONDecoder().raw_decode(js[js.index("= {") + 2:])[0]
            self.saved.append(payload)
            for path, value in payload["flags"].items():
                _, scope, kind, name = path.split(".")
                assert scope == "aigm-explored"
                self.data["explored"].setdefault(kind, {})[name] = value
            return {"result": True}
        if "s.dimensions" in js:
            return {"result": json.loads(json.dumps(self.data))}
        return {"result": None}

    def walk(self, x, y, who=0):
        self.data["party"][who].update(x=x, y=y)


def explorer(foundry, playing=True):
    return ex.Exploration(foundry, AsyncMock(return_value="s" if playing else None))


def test_entering_a_room_is_told_once_and_coming_back_differently():
    f = Foundry(world([pc(100, 200)], secrets=[]))
    e = explorer(f)

    async def play():
        assert not await e.look() and not e.pending             # where they stand to begin with is not news
        f.walk(600, 200)
        assert await e.look()
        first = e.take_beats()
        assert not await e.look() and e.take_beats() == ""       # nobody moved since
        f.walk(100, 200)
        await e.look()
        return first, e.take_beats()

    first, back = run(play())
    assert "Grazen entered K2: The Crypt for the first time." in first and "GM EYES ONLY" in first
    assert "Grazen came back to K1: Hall." in back
    assert f.data["explored"]["rooms"] == {"k1-hall": 2, "k2-the-crypt": 1}


def test_followers_and_fights_are_not_news_but_are_remembered():
    f = Foundry(world([pc(100, 200), pc(100, 300, id="b", name="Biti")], secrets=[]))
    e = explorer(f)

    async def play():
        await e.look()
        f.walk(600, 200)
        await e.look()
        e.take_beats()
        f.walk(600, 300, who=1)
        await e.look()
        assert not e.pending                                    # Biti only joined Grazen
        f.data["combatants"] = ["g"]
        f.data["explored"] = {}
        f.walk(100, 200)
        await e.look()
        assert not e.pending and f.data["explored"]["rooms"] == {"k1-hall": 1}

    run(play())


def test_a_noticed_pit_is_shown_to_the_players_and_never_springs():
    f = Foundry(world([pc(600, 200)]))
    e = explorer(f)

    async def play():
        await e.look()
        f.walk(700, 200)
        await e.look()
        beats = e.take_beats()
        f.walk(800, 200)
        await e.look()
        return beats, e.take_beats()

    beats, after = run(play())
    assert "Grazen notices Hidden Pit" in beats and after == ""
    assert f.data["explored"]["dangers"] == {"hidden-pit-800-200": "found"} and f.saved[-1]["drawings"] == ["d1"]


def test_an_unnoticed_pit_goes_off_under_whoever_walks_over_it_once():
    f = Foundry(world([pc(600, 200, passive=10)]))
    e = explorer(f)

    async def play():
        await e.look()
        f.walk(900, 200)
        await e.look()
        beats = e.take_beats()
        f.walk(600, 200)
        await e.look()
        return beats, e.take_beats()

    beats, again = run(play())
    assert "Grazen [token_id: g] stepped on Hidden Pit" in beats and "environmental_save" in beats and "stepped" not in again
    assert f.data["explored"]["dangers"] == {"hidden-pit-800-200": "sprung"}


def test_a_token_already_on_a_danger_when_the_map_opens_is_left_alone():
    e = explorer(Foundry(world([pc(800, 200, passive=10)])))
    assert not run(e.look()) and not e.pending


@pytest.mark.parametrize("flavor,flags,total,found", [
    ("Wisdom (Perception) Check", {}, 16, True),
    ("", {"dnd5e": {"roll": {"skillId": "inv"}}}, 17, True),
    ("Wisdom (Perception) Check", {}, 15, False),
    ("Dexterity (Stealth) Check", {}, 25, None),
])
def test_a_search_roll_finds_what_it_beats(flavor, flags, total, found):
    f = Foundry(world([pc(600, 200, passive=5)]))
    e = explorer(f)
    run(f.handlers["chat-events"]({"data": {"eventType": "create", "data": {
        "isRoll": True, "flavor": flavor, "flags": flags, "rolls": [{"total": total}],
        "speaker": {"token": "g", "alias": "Grazen"}}}}))
    beats = e.take_beats()
    assert ("search finds Hidden Pit" in beats) is bool(found) and ("found none" in beats) is (found is False)
    assert "16" not in beats                                    # neither the difficulty nor the roll


def test_a_secret_door_needs_the_right_skill_and_then_becomes_a_door():
    f = Foundry(world([pc(400, 200)], walls=[WALL_N, WALL_S, door(kind=2)]))
    e = explorer(f)
    assert run(e.searched({"actor": "g"}, "prc", 30)) == []
    assert run(e.searched({"actor": "g"}, "inv", 18)) == ["Secret door"]
    assert f.saved[-1]["doors"] == ["door"]
    assert run(e.searched({"actor": "stranger"}, "inv", 30)) == []


def test_what_foundry_would_not_store_is_kept_and_stored_later():
    f = Foundry(world([pc(600, 200)]))
    e = explorer(f)

    async def play():
        await e.look()
        f.broken = True
        f.walk(700, 200)
        await e.look()
        assert "notices" in e.take_beats()
        f.walk(600, 200)
        await e.look()
        f.broken = False
        f.walk(700, 200)
        await e.look()
        assert "notices" not in e.take_beats()

    run(play())
    assert f.data["explored"]["dangers"] == {"hidden-pit-800-200": "found"}


def test_moves_are_followed_once_they_settle_and_only_in_play(monkeypatch):
    monkeypatch.setattr(ex, "SETTLE_SECONDS", 0.01)
    moved = {"data": {"data": {"eventType": "token-update"}}}

    async def play(playing):
        f = Foundry(world([pc(100, 200)], secrets=[]))
        e = explorer(f, playing)
        told = []

        async def tell():
            told.append(e.take_beats())
        e.on_beat = tell
        await e.arrive()
        for x in (200, 300, 600):
            f.walk(x, 200)
            await f.handlers["scene-events"](moved)
        await f.handlers["scene-events"]({"data": {"eventType": "scene-activate"}})
        await asyncio.sleep(0.1)
        return told, f.saved

    told, _ = run(play(True))
    assert len(told) == 1 and "entered K2: The Crypt" in told[0]
    assert run(play(False)) == ([], [])


def test_a_busy_gm_leaves_the_news_for_the_next_turn(monkeypatch):
    monkeypatch.setattr(ex, "SETTLE_SECONDS", 0.01)

    async def play():
        f = Foundry(world([pc(100, 200)], secrets=[]))
        e = explorer(f)
        e.on_beat = AsyncMock()
        await e.look()
        f.walk(600, 200)
        await f.handlers["scene-events"]({"data": {"eventType": "token-update"}})
        await asyncio.sleep(0.1)
        return e.on_beat.await_count, e.take_beats()

    calls, beats = run(play())
    assert calls == 1 and "entered K2" in beats


def test_the_ambience_follows_the_party_into_a_named_room_and_back(monkeypatch):
    play = AsyncMock()
    monkeypatch.setattr(ex, "play_soundscape", play)
    f = Foundry(world([pc(100, 200)], secrets=[]))
    e = explorer(f)

    async def go():
        await e.look()
        assert not play.await_count                             # "Hall" says nothing: the map's own ambience stays
        for x in (600, 100):
            f.walk(x, 200)
            await e.look()

    run(go())
    assert [c.kwargs["room"] for c in play.await_args_list] == ["K2: The Crypt", "K1: Hall"]


def test_a_map_that_cannot_be_read_changes_nothing():
    e = ex.Exploration(SimpleNamespace(subscribe=lambda *a: None, execute_js=AsyncMock(side_effect=RuntimeError)), AsyncMock())
    assert run(e.look()) is False and run(e.searched({"token": "g"}, "prc", 20)) == [] and e.take_beats() == ""


def test_remembering_a_visit_does_not_make_a_users_map_ours_to_delete():
    assert ex.map_space.EXPLORED != "ai-gm" and ex.map_space.EXPLORED not in teardown_by_flag()


def test_failed_save_stays_pending_and_later_events_survive_acknowledgement():
    f = Foundry(world([pc(600, 200, passive=10)]))
    e = explorer(f)
    run(e.look())
    f.walk(900, 200)
    run(e.look())
    first = e.take_beats(retain=True)
    assert "environmental_save" in first
    e.acknowledge([{"type": "environmental_save", "success": False}])
    assert e.take_beats(retain=True) == first
    e._beats.append("Another character enters.")
    e.acknowledge([{"type": "narrate", "success": True},
                   {"type": "environmental_save", "success": True,
                    "_audit": {"params": '{"target_token_ids":["g"]}'}}])
    remaining = e.take_beats()
    assert "Another character" in remaining and "environmental_save" not in remaining


def test_failed_reveals_retry_the_complete_payload():
    f = Foundry(world([]))
    e = explorer(f)
    f.broken = True
    run(e._save("room", {"dangers.pit": "found"}, [
        {"kind": "drawing", "ids": ["pit"]}, {"kind": "door", "ids": ["wall"]}]))
    f.broken = False
    run(e._save("room", {}, []))
    assert f.saved[-1]["drawings"] == ["pit"]
    assert f.saved[-1]["doors"] == ["wall"]
    assert not e._unsaved


def test_paused_movement_does_not_trace_a_path_through_a_pit():
    async def play():
        f = Foundry(world([pc(600, 200, passive=10)]))
        e = explorer(f)
        await e.look()
        e._is_playing.return_value = False
        f.walk(900, 200)
        await e._on_scene_event({"data": {"eventType": "token-update"}})
        e._is_playing.return_value = True
        f.walk(910, 200)
        await e.look()
        assert "stepped" not in e.take_beats()
        assert not f.data["explored"].get("dangers")

    run(play())


def test_dark_search_requires_vision_in_range():
    f = Foundry(world([pc(500, 200)], darkness=1, globalLight=False))
    e = explorer(f)
    for reach in (0, 5):
        f.data["party"][0]["darkvision"] = reach
        assert not run(e.searched({"token": "g"}, "prc", 30))
        assert not f.saved
    f.data["party"][0]["darkvision"] = 60
    assert run(e.searched({"token": "g"}, "prc", 30)) == ["Hidden Pit"]


@pytest.mark.parametrize("destination", [600, 900])
def test_floor_transition_checks_arrival_without_tracing_path(destination):
    f = Foundry(world([pc(600, 200, level="lower", passive=10)], notes=[
        {"label": name, "x": 650, "y": 250, "levels": [level]}
        for name, level in [("K1: Hall", "lower"), ("K2: Crypt", "upper")]]))
    f.data["secrets"][0]["levels"] = ["upper"]
    e = explorer(f)
    run(e.look())
    f.data["party"][0].update(x=destination, level="upper")
    run(e.look())
    beats = e.take_beats()
    assert "entered K2: Crypt" in beats and "stepped" not in beats
