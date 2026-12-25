"""The active map as the GM reads it: rooms, secrets, scale and who is hidden."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from context.loader import CampaignLoader, scene_key
from foundry import map_brief as mb
from foundry.chat_listener import ChatListener
from foundry.turn_context import characters_in_play, maps_in_reach

PAGE = """<h2 id="x">Another Place</h2><p>Lava everywhere.</p>
<h2>Temple of Paladine</h2><p>Flooded by 3 feet of water.</p><h3>Locations</h3><figure><img src="m.webp">Map 6.4</figure>
<h4>P1: Causeway</h4><aside class="text-quote-box"><p>Stones lead over a pond.</p></aside>
<h4>P4: Nave</h4><aside class="text-quote-box"> <p>Murky water covers a chamber.</p></aside>
<p><strong>Hidden Pits.</strong> Four @Compendium[world.x.y]{mummies} rise; <a>&amp;Reference[prc]{Perception}</a> 16 finds them,
[[/check str 17 format=long]] opens the chest.</p>
<h4>P5: Mayor’s Room</h4><p>Dry.</p><h3>Advancement</h3><p>Level up.</p>"""

DATA = {
    "name": "Map 6.4: Temple of Paladine", "grid": {"size": 100, "distance": 5, "units": "ft"},
    "rect": {"x": 1200, "y": 900, "width": 4000, "height": 3000}, "darkness": 0, "globalLight": False, "tokenVision": True,
    "pages": {"pg": PAGE},
    "notes": [{"label": "P4: Nave", "x": 4100, "y": 2200, "page": "pg"}, {"label": "P4: Nave", "x": 4100, "y": 2200, "page": "pg"},
              {"label": "P1: Causeway", "x": 1700, "y": 2800, "page": "pg"}, {"label": "P5: Mayor's Room", "x": 5000, "y": 1000, "page": "pg"}],
    "secrets": [{"text": "Hidden Pit", "x": 4300, "y": 2100}, {"text": "Hidden Pit", "x": 4300, "y": 2100}],
    "party": [{"name": "Grazen", "x": 1800, "y": 2700}], "pcs": [],
}


def test_room_text_stops_at_the_next_room_and_reads_as_prose():
    nave = mb.room_text(PAGE, "P4: Nave")
    assert nave.startswith("READ ALOUD: Murky water covers a chamber.")
    assert "Four mummies rise; Perception 16 finds them" in nave and "DC 17 str check opens" in nave
    assert "Dry." not in nave and "@" not in nave and "<" not in nave
    assert mb.room_text(PAGE, "P5: Mayor's Room") == "Dry."          # curly quotes, and the end of the rooms
    assert mb.room_text(PAGE, "P9: Attic") == ""


def test_place_text_is_the_place_itself_not_the_chapter_before_it():
    text = mb.place_text(PAGE, ["P1: Causeway", "P4: Nave"])
    assert "Flooded by 3 feet" in text and "Lava" not in text and "Map 6.4" not in text


def test_layout_lists_each_room_and_secret_once():
    text = mb.render_map(DATA)
    assert text.count("P4: Nave (4100, 2200)") == 1 and text.count("Hidden Pit at (4300, 2100)") == 1
    assert "x 1200 to 5200" in text and "one grid space = 100px = 5 ft" in text and "GM EYES ONLY" in text
    assert mb.render_map({}) == ""


def test_rooms_follow_the_party_and_the_conversation():
    near = mb.render_rooms({**DATA, "notes": DATA["notes"] + [{"label": "P9: Far", "x": 9e3, "y": 9e3, "page": "pg"}]})
    assert "### P1: Causeway" in near and "### P5" not in near
    named = mb.render_rooms(DATA, "I walk to the mayor’s room")
    assert named.index("### P5") < named.index("### P1")


def test_read_map_survives_a_failed_or_odd_reply():
    for reply in (AsyncMock(side_effect=RuntimeError("x")), AsyncMock(return_value={"result": None})):
        assert asyncio.run(mb.read_map(SimpleNamespace(execute_js=reply))) == {}


def test_heroes_carry_their_own_story():
    text = mb.render_players({"pcs": [{"name": "Biti", "species": "Tiefling", "classes": "Monk 9", "trait": "Calm",
                                       "biography": "<p>Left the temple.</p>"}, {"name": "Blank"}]})
    assert "### Biti — Tiefling Monk 9" in text and "Backstory: Left the temple." in text and "Blank" not in text


def _listener(tokens, actors):
    ll = ChatListener(foundry=MagicMock(), llm=MagicMock(), dispatcher=MagicMock(), state_tracker=MagicMock(), db=MagicMock())
    ll.state_tracker.state.player_actors = {"Grazen": "u1"}
    ll.state_tracker.get_encounter_context = MagicMock(return_value="")
    ll.foundry.get_actors = AsyncMock(return_value=actors)
    ll.foundry.get_scene_tokens = AsyncMock(return_value=tokens)
    ll.foundry.get_scene_details = AsyncMock(return_value={})
    return ll


def test_hidden_creatures_are_kept_apart_and_parked_ones_left_out():
    actors = [{"name": n, "uuid": f"Actor.{n[0]}", "hp": 5, "max_hp": 5} for n in ("Grazen", "Mummy", "Jamir", "Imp")]
    tokens = [
        {"id": "g", "name": "Grazen", "actorUuid": "G", "x": 1800, "y": 2700, "disposition": 1},
        {"id": "m1", "name": "Mummy", "actorUuid": "M", "x": 4200, "y": 2000, "disposition": -1, "hidden": True},
        {"id": "m1dup", "name": "Mummy", "actorUuid": "M", "x": 4200, "y": 2000, "disposition": -1, "hidden": True},
        {"id": "m2", "name": "Mummy", "actorUuid": "M", "x": 4300, "y": 2400, "disposition": -1, "hidden": True},
        {"id": "j", "name": "Jamir", "actorUuid": "J", "x": 100, "y": 100, "disposition": 1, "hidden": True},
    ]
    blocks = asyncio.run(_listener(tokens, actors)._get_npc_context("", DATA))
    text = {b.label: b.text for b in blocks}
    assert "Grazen" in text["characters"] and "Mummy" not in text["characters"]
    assert "×2: token_id m1 at (4200, 2000); token_id m2 at (4300, 2400)" in text["hidden"]
    assert not any("Jamir" in t for t in text.values())


def test_a_token_belongs_to_one_actor_even_when_names_repeat():
    actors = [{"name": "Mummy", "uuid": "Actor.1"}, {"name": "Mummy", "uuid": "Actor.2"}]
    tokens = [{"id": "a", "name": "Mummy", "actorUuid": "2"}, {"id": "b", "name": "Mummy", "actorUuid": "2"}]
    pairs = characters_in_play(actors, tokens, [], "")
    assert [(a["uuid"], t["id"]) for a, t in pairs] == [("Actor.2", "a"), ("Actor.2", "b")]


def test_an_imported_map_finds_its_campaign_scenes():
    assert scene_key("Map 6.4: Temple of Paladine") == scene_key("Scene - The Temple of Paladine") == "temple of paladine"
    loader = CampaignLoader(vault_path="/x")
    loader._campaign_data = {"scenes": [{"name": "C1: Entrance", "foundry_scene_name": "Map 5.2: Shrine", "act": 5},
                                        {"name": "Temple of Paladine", "act": 6}, {"name": "Palace", "act": 6}]}
    loader._data = {"Story/Scene - Temple of Paladine": "Serene and flooded.", "Story/Scene - C1- Entrance": "Phoenix doors.",
                    "Encounters": "**Scene:** Temple of Paladine\nmummies\n---\n**Scene:** Palace\nguards"}
    assert loader.get_scene_briefing("Map 6.4: Temple of Paladine") == "Serene and flooded."
    assert loader.get_scene_briefing("Map 5.2: Shrine") == "Phoenix doors."
    brief = loader.get_encounter_context_for_scene("Map 6.4: Temple of Paladine")
    assert "mummies" in brief and "guards" not in brief
    near, _ = maps_in_reach("Map 6.4: Temple of Paladine", ["Palace", "Map 6.4: Temple of Paladine"] + [f"m{i}" for i in range(20)],
                            loader.campaign_scenes, "")
    assert near == ["Palace"]


def test_the_layout_lists_the_doors_nearest_the_party_and_marks_secret_ones():
    doors = [{"id": f"d{i}", "x": 1800 + i * 100, "y": 2700, "state": "closed", "secret": i == 1} for i in range(15)]
    text = mb.render_map(DATA, doors)
    assert "[door_id: d0]" in text and "[door_id: d14]" not in text
    assert "SECRET, not found yet, closed at (1900, 2700) [door_id: d1]" in text


def test_direct_approach_respects_floors_and_door_state():
    data = {"party": [{"name": "Aria", "x": 0, "y": 0, "level": "lower"}],
            "notes": [{"label": "Hall", "x": 150, "y": 50},
                      {"label": "Loft", "x": 150, "y": 50, "levels": ["upper"]}],
            "walls": [{"c": [100, 0, 100, 100], "move": 20, "door": 1, "ds": 2}]}
    assert "Straight approach blocked for Aria toward Hall." in mb.render_map(data)
    data["walls"][0]["ds"] = 1
    assert "Straight approach blocked" not in mb.render_map(data)
    data["walls"][0].update(ds=0, levels=["upper"])
    assert "Straight approach blocked" not in mb.render_map(data)
    data["walls"] = []
    assert "Locations do not establish paths" in mb.render_map(data)


def test_escape_question_retrieves_unpinned_journal_section():
    page = PAGE + "<h3>Escaping the tower</h3><p>Lower the basket.</p><h3>Aftermath</h3><p>Secret.</p>"
    data = dict(DATA, pages={"pg": page})
    assert "Lower the basket" not in mb.render_rooms(data, "I study the pond")
    routes = mb.render_rooms(data, "Is there a way down?")
    assert "Lower the basket" in routes
    assert "Secret." not in routes
