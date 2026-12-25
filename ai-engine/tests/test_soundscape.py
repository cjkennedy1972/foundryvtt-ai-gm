"""The ambience follows the active map through Dynamic Soundscapes, and never breaks the turn when it cannot."""
import asyncio
import json
import re
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from actions.executors import execute_set_soundscape
from immersion.soundscape import _SOUNDS, _UPLOAD_DIR, PLACES, play_soundscape, playlist_data

run = asyncio.run
node = shutil.which("node")


def _foundry(*results):
    return SimpleNamespace(execute_js=AsyncMock(side_effect=[{"result": r} for r in results]), upload_file=AsyncMock())


def test_every_place_has_a_sound_without_needing_night_weather_or_combat():
    blocks = playlist_data()["flags"]["dynamic-soundscapes"]["blocks"]
    constant = [b for b in blocks if not b["conditions"].get("all") and not b["conditions"].get("any")]
    assert {p for b in constant for p in b["moods"]["allowed"]} == set(PLACES)


def test_playlist_is_consistent_and_ships_the_sounds_it_uploads():
    data = playlist_data()
    ids = [s["_id"] for s in data["sounds"]]
    assert len(set(ids)) == len(ids) and all(re.fullmatch(r"[a-zA-Z0-9]{16}", i) for i in ids)
    assert [i for b in data["flags"]["dynamic-soundscapes"]["blocks"] for i in b["sounds"]] == ids
    uploaded = {s["path"].split("/")[1] for s in data["sounds"] if s["path"].startswith(_UPLOAD_DIR)}
    assert uploaded == {f.name for f in _SOUNDS.glob("*.ogg")}


def test_first_use_uploads_the_sounds_and_creates_the_playlist_once():
    f = _foundry("missing", True, "cave")
    assert run(play_soundscape(f)) == "cave"
    assert f.upload_file.await_count == 4 and "Playlist.create" in f.execute_js.await_args_list[1].args[0]
    f = _foundry("cave")
    assert run(play_soundscape(f)) == "cave" and not f.upload_file.await_count


def test_nothing_breaks_without_foundry_or_the_module():
    assert run(play_soundscape(None)) is None
    assert run(play_soundscape(_foundry(None))) is None
    assert run(play_soundscape(SimpleNamespace(execute_js=AsyncMock(side_effect=ConnectionError("down"))))) is None


def test_the_action_accepts_only_known_places():
    assert run(execute_set_soundscape("Throne Room", foundry=_foundry("throne_room")))["playing"] == "throne_room"
    f = _foundry()
    assert "tavern" in run(execute_set_soundscape("spaceship", foundry=f))["error"] and not f.execute_js.await_count


def _play(scene, place=None, playing=None, installed=True, room=""):
    """Run the real script under node; returns [result, the module calls, the place recorded on the scene]."""
    f = _foundry("x")
    run(play_soundscape(f, place, room))
    stub = """
      const calls = [], scene = Object.assign({flags: {}}, %s, {
        update: async d => { scene.flags['ai-gm'] = {soundscape: d['flags.ai-gm.soundscape']}; }});
      let mood = %s ?? 'tavern', active = !!%s;
      const playlist = {flags: {'ai-gm': {soundscape: true}}};
      const api = {data: {getMood: () => mood, isActive: () => active,
                          setMood: async (p, m) => { calls.push('mood ' + m); }},
                   engine: {play: async () => { calls.push('play'); }, stop: async () => { calls.push('stop'); }}};
      globalThis.game = {scenes: {active: scene}, playlists: [playlist],
                         modules: new Map([['dynamic-soundscapes', {active: %s, api}]])};
    """ % (json.dumps(scene), json.dumps(playing), json.dumps(playing), json.dumps(installed))
    js = (f"{stub}\n(async () => {{ {f.execute_js.await_args_list[0].args[0]} }})()"
          ".then(r => console.log(JSON.stringify([r, calls, scene.flags['ai-gm']?.soundscape ?? null])));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


AUTHORED = {"name": "Level 2", "flags": {"dynamic-soundscapes": {"soundscape": "tavern-ambience"}}}


@pytest.mark.skipif(not node, reason="node not available")
@pytest.mark.parametrize("scene,kw,expected", [
    ({"name": "Map 5.5: Bluemaw Cave"}, {}, ["cave", ["mood cave", "play"], "cave"]),
    ({"name": "Bluemaw Cave"}, {"playing": "forest"}, ["cave", ["mood cave"], "cave"]),
    ({"name": "Bluemaw Cave"}, {"playing": "cave"}, ["cave", [], "cave"]),                              # no restart
    (AUTHORED, {}, ["tavern", ["play"], "tavern"]),
    ({"name": "Bluemaw Cave", "flags": {"ai-gm": {"soundscape": "ocean"}}}, {}, ["ocean", ["mood ocean", "play"], "ocean"]),
    ({"name": "Bluemaw Cave"}, {"place": "crypt"}, ["crypt", ["mood crypt", "play"], "crypt"]),
    ({"name": "Vogler"}, {"playing": "cave"}, ["unset", ["stop"], "unset"]),
    ({"name": "Temple"}, {"place": "none", "playing": "temple"}, ["none", ["stop"], "none"]),
    ({"name": "Temple"}, {"installed": False}, [None, [], None]),
    ({"name": "Temple"}, {"room": "K2: The Crypt", "playing": "temple"}, ["crypt", ["mood crypt"], "temple"]),   # only while there
    ({"name": "Temple"}, {"room": "K1: Hall", "playing": "crypt"}, ["temple", ["mood temple"], "temple"]),
    ({"name": "Temple", "flags": {"ai-gm": {"soundscape": "none"}}}, {"room": "The Crypt"}, ["none", [], "none"]),
])
def test_script_follows_the_active_scene(scene, kw, expected):
    assert _play(scene, **kw) == expected
