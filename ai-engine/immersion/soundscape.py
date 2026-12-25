"""Ambience that changes with the map, played through the Dynamic Soundscapes module.

One playlist, "AI GM Soundscapes", holds every sound; each kind of place is one of the module's moods, so changing map
is a mood change. The module itself brings in the night, combat and FXMaster weather layers. The playlist is created
once and then left alone, so sounds and volumes the user changes in Foundry are kept.

Does nothing when Dynamic Soundscapes is not active in the world.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PLACES = ("tavern", "dungeon", "forest", "cave", "city", "ocean", "crypt", "temple", "wilderness", "market",
          "throne_room", "combat")
NONE = "none"
UNSET = "unset"     # recorded on a map whose place could not be told from its name, so the GM is asked to set it

_UPLOAD_DIR = "ai-gm-soundscapes"
_SOUNDS = Path(__file__).parent / "sounds"
_BUNDLED = "modules/dynamic-soundscapes/assets/forest_ambient"

# Tried in order against the map's name when nothing has said what kind of place it is.
_NAME_HINTS = (
    ("tavern", r"tavern|\binn\b|\bpub\b|alehouse|taproom"),
    ("crypt", r"crypt|catacomb|\btombs?\b|mausoleum|graveyard|barrow"),
    ("cave", r"\bcaves?\b|cavern|grotto|\bmines?\b|underdark"),
    ("temple", r"temple|shrine|church|cathedral|chapel|abbey|monastery"),
    ("throne_room", r"throne|palace|great hall"),
    ("combat", r"\bbattle"),
    ("dungeon", r"dungeon|prison|sewer|\bvault|\bruins?\b|sublevel|\bkeep\b|fortress|castle|citadel|bastion"),
    ("market", r"market|bazaar"),
    ("ocean", r"ocean|\bseas?\b|\bships?\b|beach|coast|harbou?r|\bdocks?\b"),
    ("forest", r"forest|\bwoods?\b|grove|jungle"),
    ("city", r"\bcity\b|\btown\b|village|street"),
    ("wilderness", r"wilderness|wastes|\broad\b|\bcamp\b|\bhills?\b|mountain|\bplains?\b|outpost"),
)

_OUTDOORS = ("forest", "wilderness", "city", "market", "ocean", "combat")
_FAIR_DAY = {"none": ["night", "weather-rain", "weather-snowstorm"]}

# (title, mode, files, volume, places, conditions). Volumes even out files recorded at very different levels. Rain and
# thunder need no list of places: weather only shows on the maps it was set on.
_LAYERS = (
    ("Birds", "ambient", [f"{_BUNDLED}/ambience-birds-forest-quiet-wind-loop-02.ogg"], 0.8,
     ("forest", "wilderness"), _FAIR_DAY),
    ("Town birds", "ambient", [f"{_BUNDLED}/ambience-birds-forest-quiet-wind-loop-02.ogg"], 0.4,
     ("city", "market"), _FAIR_DAY),
    ("Crickets", "ambient", [f"{_BUNDLED}/jse_cricket-ambience-evening-jungle-distant-bird-vietnam.ogg"], 0.6,
     ("forest", "wilderness"), {"all": ["night"]}),
    ("Wolves", "random", [f"{_BUNDLED}/animals_night/155-wolves_fight_autumn.ogg"], 0.5,
     ("forest", "wilderness"), {"all": ["night"]}),
    ("Fire", "ambient", [f"{_BUNDLED}/efx-sd-fire-in-metal-stove-03.ogg"], 0.5, ("tavern", "throne_room"), {}),
    ("Wind", "ambient", [f"{_UPLOAD_DIR}/wind.ogg"], 0.2, ("wilderness", "city", "market", "ocean", "combat"), {}),
    ("Snowstorm", "ambient", [f"{_UPLOAD_DIR}/wind.ogg"], 0.45, _OUTDOORS, {"all": ["weather-snowstorm"]}),
    ("Waves", "ambient", [f"{_UPLOAD_DIR}/waves.ogg"], 0.3, ("ocean",), {}),
    ("Drips", "ambient", [f"{_UPLOAD_DIR}/cave-drips.ogg"], 0.4, ("cave", "dungeon", "crypt"), {}),
    ("Deep drone", "ambient", [f"{_UPLOAD_DIR}/deep-drone.ogg"], 0.3, ("cave", "dungeon", "crypt"), {}),
    ("Hush", "ambient", [f"{_UPLOAD_DIR}/deep-drone.ogg"], 0.15, ("temple", "throne_room"), {}),
    ("Rain", "ambient", [f"{_BUNDLED}/ambient-rain-light-washed-out-stereo-ms.ogg"], 1.0, PLACES,
     {"any": ["weather-rain", "weather-rainStorm"]}),
    ("Thunder", "ambient", [f"{_BUNDLED}/ambient-thunder-with-subtle-rain-short-dry-mono.ogg"], 0.25, PLACES,
     {"all": ["weather-rain", "weather-clouds"]}),
    ("Battle music", "ambient", [f"{_BUNDLED}/4.-ready-as-can-be-208bpm-loop-25s.ogg"], 0.12, PLACES,
     {"all": ["inCombat"]}),
)


def playlist_data() -> dict:
    """The Foundry Playlist document holding every layer."""
    sounds, blocks = [], []
    for i, (title, mode, files, volume, places, conditions) in enumerate(_LAYERS):
        ids = []
        for j, path in enumerate(files):
            ids.append(f"aigmsound{i:04d}{j:03d}")      # Foundry ids are 16 letters or digits
            sounds.append({"_id": ids[-1], "name": f"{title} (AI GM)", "path": path, "volume": volume, "fade": 2000,
                           "repeat": mode == "ambient", "flags": {"dynamic-soundscapes": {"enabled": True}}})
        blocks.append({"id": f"aigmblock{i:07d}", "title": title, "mode": mode, "sounds": ids, "time": 90,
                       "conditions": conditions, "moods": {"allowed": list(places), "always": []}})
    return {
        "name": "AI GM Soundscapes",
        "mode": -1,
        "fade": 2000,
        "sounds": sounds,
        "flags": {
            "ai-gm": {"soundscape": True},
            "dynamic-soundscapes": {
                "soundscape": True, "schema": 2, "blocks": blocks, "mood": PLACES[0],
                "moods": [{"id": p, "name": p.replace("_", " ").capitalize()} for p in PLACES],
            },
        },
    }


# Plays the active map's place: the one asked for, else the one recorded on the map, else the one the campaign gave it,
# else a guess from its name. A room whose own name says what it is ("The Crypt") plays as that while the party is in it;
# only the map's place is recorded, so leaving the room brings the map's ambience back. Returns null when the module is not active and "missing" when there is no playlist yet.
_PLAY_JS = """
const api = game.modules.get('dynamic-soundscapes')?.active && game.modules.get('dynamic-soundscapes').api;
const scene = game.scenes.active;
if (!api?.engine || !scene) return null;
const playlist = game.playlists.find(p => p.flags['ai-gm']?.soundscape);
if (!playlist) return 'missing';
const asked = %s, places = %s, hints = %s, room = %s;
const known = p => p === 'none' || places.includes(p) ? p : null;
const guess = s => hints.find(([, re]) => new RegExp(re, 'i').test(s ?? ''))?.[0];
const authored = scene.flags['dynamic-soundscapes'] ?? {}, wanted = authored.soundscape ?? authored.preset;
const place = asked ?? known(scene.flags['ai-gm']?.soundscape) ?? known(wanted) ?? guess(wanted) ?? guess(scene.name)
  ?? 'unset';
const playing = (!asked && place !== 'none' && guess(room)) || place;
if (places.includes(playing)) {
  if (api.data.getMood(playlist) !== playing) await api.data.setMood(playlist, playing);
  if (!api.data.isActive(playlist)) await api.engine.play(playlist);
} else if (api.data.isActive(playlist)) await api.engine.stop(playlist);
if (scene.flags['ai-gm']?.soundscape !== place) await scene.update({'flags.ai-gm.soundscape': place});
return playing;
"""

_CREATE_JS = """
const folder = game.modules.get('dynamic-soundscapes').api.data.getRootFolder()?.id ?? null;
return !!await Playlist.create({...%s, folder}, {keepId: true});
"""


async def _run(foundry: Any, code: str) -> Any:
    res = await foundry.execute_js(code)
    return res.get("result") if isinstance(res, dict) else None


def place_named(name: str) -> str:
    """The kind of place a map's or room's name says it is, or ""."""
    return next((place for place, hint in _NAME_HINTS if re.search(hint, name or "", re.I)), "")


async def play_soundscape(foundry: Any, place: Optional[str] = None, room: str = "") -> Optional[str]:
    """Play the active map's ambience, or `place` if given (it is then remembered for that map). `room` is the name of
    the room the party is in, for ambience that lasts only while they are there.

    Returns the place now playing, "none" or "unset" for silence, or None when nothing could be done; never raises.
    """
    if foundry is None:
        return None
    play = _PLAY_JS % (json.dumps(place), json.dumps(PLACES), json.dumps(_NAME_HINTS), json.dumps(room))
    try:
        playing = await _run(foundry, play)
        if playing == "missing":
            for file in sorted(_SOUNDS.glob("*.ogg")):
                await foundry.upload_file(file.read_bytes(), _UPLOAD_DIR, file.name, mime_type="audio/ogg")
            await _run(foundry, _CREATE_JS % json.dumps(playlist_data()))
            playing = await _run(foundry, play)
    except Exception as e:                      # Foundry down or the module failed: play goes on in silence
        logger.warning(f"[Soundscape] Could not change the ambience: {e}")
        return None
    if not isinstance(playing, str) or playing == "missing":
        return None
    logger.info(f"[Soundscape] Now playing: {playing}")
    return playing
