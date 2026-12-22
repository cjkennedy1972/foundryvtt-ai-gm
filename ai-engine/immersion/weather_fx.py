"""Weather on the map: plays FXMaster presets for the weather the GM narrates.

FXMaster stores its effects on the scene, so every client sees them and they stay with that map: rain set outdoors
does not follow the party into a dungeon. The weather is also written to the scene's `ai-gm.weather` flag, so the GM
is told what this map is showing. Does nothing when FXMaster is not active in the world.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from immersion.ambient import WeatherType

logger = logging.getLogger(__name__)

# FXMaster presets (name, density) to layer for each weather, chosen by eye on a large, pale map, where the presets
# named "rain", "snow" and "cloudy" are all but invisible. Free FXMaster has no tornado (that needs FXMaster+).
PRESETS = {
    WeatherType.CLOUDY: [("fog", "low")],
    WeatherType.RAIN: [("monsoon", "very-high"), ("fog", "medium")],
    WeatherType.THUNDERSTORM: [("hurricane", "very-high"), ("thunderstorm", "very-high")],
    WeatherType.SNOW: [("blizzard", "medium")],
    WeatherType.BLIZZARD: [("blizzard", "very-high"), ("fog", "low")],
    WeatherType.FOG: [("fog", "very-high")],
    WeatherType.MIST: [("mist", "very-high")],
    WeatherType.HEAT_WAVE: [("heat-wave", "very-high")],
    WeatherType.TORNADO: [("hurricane", "very-high"), ("fog", "medium")],
}

# `switch(null)` stops the presets already playing. The scene is passed explicitly because the engine's own client may
# be viewing another one.
_SHOW_JS = """
const api = globalThis.FXMASTER?.api?.presets, scene = game.scenes.active;
if (!api || !scene) return false;
const weather = %s, layers = %s;
const playing = api.listActive({scene}).length;
if (layers.length && playing && scene.flags['ai-gm']?.weather === weather) return true;
if (playing) await api.switch(null, {scene});
for (const [name, density] of layers) {
  if (!await api.play(name, {scene, density, topDown: false})) return false;
}
await scene.update({'flags.ai-gm.weather': layers.length ? weather : null});
return true;
"""


async def show_weather(foundry: Any, weather: WeatherType) -> bool:
    """Show `weather` on the active scene. False when nothing could be shown; never raises."""
    if foundry is None:
        return False
    try:
        res = await foundry.execute_js(_SHOW_JS % (json.dumps(weather.value), json.dumps(PRESETS.get(weather, []))))
    except Exception as e:                      # Foundry down or FXMaster failed: the narration still stands
        logger.warning(f"[Weather] Could not show {weather.value} on the map: {e}")
        return False
    return isinstance(res, dict) and res.get("result") is True
