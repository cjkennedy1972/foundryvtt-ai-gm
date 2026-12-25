"""Rooms, light and hidden dangers worked out from the map itself."""

import pytest

from foundry import map_brief as mb
from foundry import map_space as ms

# Two rooms side by side, 100 px to 5 ft. A wall at x=500 has a door in it at y 200-300.
WALL_N, WALL_S = {"id": "n", "c": [500, 0, 500, 200], "move": 20, "light": 20}, {"id": "s", "c": [500, 300, 500, 600], "move": 20, "light": 20}
PAGE = """<h2>Keep</h2><h4>K1: Hall</h4><p>Bare.</p><h4>K2: The Crypt</h4>
<p><strong>Hidden Pits.</strong> Only creatures that come within 5 feet of a pit and have a passive Wisdom
(&amp;Reference[prc]{Perception}) of 16 or higher notice a pit.</p>
<p>A secret door in the wall is found with a DC 18 Intelligence (&amp;Reference[inv]{Investigation}) check.</p>
<h2>Later</h2>"""


def door(ds=0, kind=1):
    return {"id": "door", "c": [500, 200, 500, 300], "move": 20, "light": 20, "door": kind, "ds": ds}


def pc(x, y, **more):
    return {"id": "g", "name": "Grazen", "uuid": "Actor.g", "x": x, "y": y, "width": 1, "height": 1, "elevation": 0,
            "passive": 16, "darkvision": 0, **more}


def world(party=(), **more):
    return {"id": "s1", "name": "Keep", "grid": {"size": 100, "distance": 5, "units": "ft"},
            "rect": {"x": 0, "y": 0, "width": 1000, "height": 600}, "tokenVision": True, "darkness": 0, "globalLight": True,
            "pages": {"pg": PAGE}, "walls": [WALL_N, WALL_S, door()], "party": list(party), "explored": {},
            "notes": [{"label": "K1: Hall", "x": 150, "y": 250, "page": "pg"}, {"label": "K2: The Crypt", "x": 650, "y": 250, "page": "pg"}],
            "secrets": [{"id": "d1", "text": "Hidden Pit", "x": 850, "y": 250, "width": 100, "height": 100},
                        {"id": "d2", "text": "Once battle starts, the lich wakes", "x": 850, "y": 500, "width": 100, "height": 50}],
            **more}


@pytest.mark.parametrize("doors", [0, 1])
def test_a_room_ends_at_its_doorway_even_when_the_next_pin_is_nearer(doors):
    data = world(walls=[WALL_N, WALL_S, door(doors)])
    assert ms.room_of(data, pc(400, 200)) == "K1: Hall"         # 2 spaces from K2's pin, 3 from its own
    assert ms.room_of(data, pc(500, 200)) == "K2: The Crypt"


def test_no_room_in_a_sealed_corridor_or_off_the_pins_floor():
    sealed = world(walls=[{"c": c, "move": 20} for c in ([800, 0, 800, 600], [500, 0, 500, 600])],
                   notes=[{"label": "K1: Hall", "x": 150, "y": 250}])
    assert ms.room_of(sealed, pc(600, 200)) == ""
    upstairs = world(notes=[{"label": "K1: Hall", "x": 150, "y": 250, "levels": ["ground"]}])
    assert ms.room_of(upstairs, pc(100, 200, level="attic")) == "" and ms.room_of(upstairs, pc(100, 200, level="ground"))


def test_light_reaches_as_far_as_it_shines_and_not_through_a_closed_door():
    lamp = {"x": 650, "y": 250, "bright": 5, "dim": 20}
    shut, open_ = (world(globalLight=False, lights=[lamp], walls=[WALL_N, WALL_S, door(ds)]) for ds in (0, 1))
    assert ms.light_on(shut, pc(600, 200)) == "bright" and ms.light_on(shut, pc(800, 200)) == "dim"
    assert ms.light_on(shut, pc(400, 200)) == "dark" and ms.light_on(open_, pc(400, 200)) == "dim"
    assert ms.light_on(world(globalLight=False), pc(0, 0)) == ""        # nobody lit this map: say nothing


def test_light_passes_one_limited_wall_but_not_two():
    lamp = {"x": 650, "y": 250, "bright": 5, "dim": 40}
    rubble = [{"c": [x, 0, x, 600], "move": 20, "light": 10} for x in (500, 300)]
    data = world(globalLight=False, lights=[lamp], walls=rubble)
    assert ms.light_on(data, pc(400, 200)) == "dim" and ms.light_on(data, pc(100, 200)) == "dark"


def test_a_danger_takes_its_difficulty_from_the_adventure():
    pit, secret = ms.dangers(world(walls=[WALL_N, WALL_S, door(kind=2)]))
    assert (pit["label"], pit["dc"], pit["within"], pit["passive"]) == ("Hidden Pit", 16, 5, True)
    assert (secret["kind"], secret["dc"], secret["skills"], secret["passive"]) == ("door", 18, {"inv"}, False)
    unprinted = ms.dangers(world(pages={}))[0]
    assert unprinted["dc"] == ms.DEFAULT_DC and unprinted["within"] == ms.NOTICE_FEET


def test_importer_copies_are_one_danger_and_all_of_them_are_revealed():
    twice = world(secrets=world()["secrets"][:1] + [{**world()["secrets"][0], "id": "copy"}])
    assert [d["ids"] for d in ms.dangers(twice)] == [["d1", "copy"]]


@pytest.mark.parametrize("scene,token,seen", [
    ({}, {}, True),
    ({}, {"passive": 15}, False),
    ({"weather": "fog"}, {}, False),                                                    # disadvantage: -5
    ({"weather": "fog"}, {"regions": [{"name": "Cave", "does": ["suppressWeather"]}]}, True),
    ({"weather": "clear"}, {}, True),
    ({"globalLight": False, "darkness": 1}, {"passive": 30}, False),                    # pitch dark and no darkvision
    ({"globalLight": False, "darkness": 1}, {"passive": 21, "darkvision": 60}, True),
    ({"globalLight": False, "darkness": 1}, {"passive": 20, "darkvision": 60}, False),
])
def test_noticing_depends_on_light_weather_and_shelter(scene, token, seen):
    data = world(**scene)
    assert ms.notices(data, pc(700, 200, **token), ms.dangers(data)[0]) is seen


def test_stepping_on_a_danger():
    data, pit = world(), ms.dangers(world())[0]
    assert ms.steps_on(data, pc(800, 200), pit) and not ms.steps_on(data, pc(700, 200), pit)
    assert ms.steps_on(data, pc(900, 200), pit, before=(650, 250))                      # walked across it
    assert not ms.steps_on(data, pc(800, 200, elevation=10), pit)                       # flew over it
    walled = world(walls=[{"c": [780, 0, 780, 600], "move": 20}])
    assert not ms.steps_on(walled, pc(900, 200), pit, before=(650, 250))                # placed there by the GM


def test_reach_stops_at_walls_and_a_secret_door_does_not_hide_itself():
    data = world(walls=[WALL_N, WALL_S, door(kind=2)])
    pit, secret = ms.dangers(data)
    assert ms.in_reach(data, pc(400, 200), secret, 5) and not ms.in_reach(data, pc(400, 200), pit, 60)
    miles = world(grid={"size": 100, "distance": 6, "units": "miles"})
    assert not ms.in_reach(miles, pc(800, 200), pit, 60)


def test_the_gm_reads_where_everyone_stands_and_what_is_known():
    data = world([pc(700, 200, elevation=10, regions=[{"name": "Mire", "does": ["modifyMovementCost"]}])],
                 sounds=[{"name": "sfx/water-drip_01.ogg", "x": 700, "y": 200, "radius": 20}],
                 triggers=[{"name": "Lift", "x": 0, "y": 0, "width": 100, "height": 100, "when": ["enter"], "does": ["teleport"]}],
                 explored={"rooms": {"k1-hall": 1}})
    text = mb.render_map(data)
    assert ("- Grazen: K2: The Crypt; 10 ft up; in bright light; inside \"Mire\" (changes how far one can move); "
            "hearing water drip") in text
    assert "Hidden Pit at (850, 250) [Perception or Investigation DC 16]" in text and "the lich wakes at (850, 500)" in text
    assert "Lift at (50, 50): on enter, teleport" in text and "Places the party has been: K1: Hall." in text
    known = mb.render_map({**data, "explored": {"dangers": {"hidden-pit-800-200": "sprung"}}})
    assert "Found, so the characters know of it: Hidden Pit at (850, 250), already sprung" in known and "DC 16" not in known
    shown = mb.render_map({**data, "secrets": [{**data["secrets"][0], "shown": True}]})
    assert "Found, so the characters know of it: Hidden Pit" in shown and "SECRETS" not in shown


def test_the_adventure_text_is_for_the_room_they_are_in_not_the_one_behind_the_wall():
    text = mb.render_rooms(world([pc(400, 200)]))
    assert text.index("### K1: Hall") < text.index("### K2: The Crypt")


def test_light_on_pit_instead_of_observer():
    token = pc(600, 200)
    for x, visible in [(650, False), (850, True)]:
        data = world(globalLight=False, lights=[{"x": x, "y": 250, "bright": 5}])
        pit = ms.dangers(data)[0]
        assert ms.in_reach(data, token, pit, 5)
        assert ms.notices(data, token, pit) is visible


def test_stacked_hazards_keep_separate_discoveries():
    pit = world()["secrets"][0]
    data = world(secrets=[dict(pit, id=i, levels=[floor], elevation=z)
                          for i, floor, z in [("a", "up", 0), ("b", "down", 0), ("c", "up", 2.5)]])
    first, second, third = ms.dangers(data)
    assert first["ids"] == ["a"] and "." not in third["key"]
    data["explored"] = {"dangers": {first["key"]: "found"}}
    assert [d["known"] for d in ms.dangers(data)] == ["found", "", ""]


@pytest.mark.parametrize("darkness, baseline", [(0.9, "dark"), (0.5, "dim"), (0, "bright")])
def test_local_light_can_improve_global_baseline(darkness, baseline):
    token = pc(600, 200)
    data = world(globalLight=True, darkness=darkness, lights=[{"x": 850, "y": 250, "bright": 5}])
    pit = ms.dangers(data)[0]
    assert ms.light_on(data, token) == baseline
    assert ms.perceived_light(data, token, pit) == "bright"
    assert ms.notices(data, token, pit)
    data["lights"] = [{"x": 850, "y": 250, "dim": 5}]
    assert ms.perceived_light(data, token, pit) == ("bright" if baseline == "bright" else "dim")
