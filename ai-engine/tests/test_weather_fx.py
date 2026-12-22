"""set_weather reaches the map through FXMaster, and never breaks the turn when it cannot."""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from actions.executors import execute_set_weather
from immersion.ambient import AmbientManager, WeatherType
from immersion.weather_fx import PRESETS, show_weather

run = asyncio.run
node = shutil.which("node")


def _foundry(**kw):
    return SimpleNamespace(execute_js=AsyncMock(**kw))


def test_every_weather_but_clear_has_a_preset():
    assert set(WeatherType) - set(PRESETS) == {WeatherType.CLEAR}


def test_set_weather_updates_the_prompt_and_the_map():
    f, app = _foundry(return_value={"result": True}), SimpleNamespace(ambient_manager=AmbientManager())
    out = run(execute_set_weather("rain", foundry=f, app_state=app))
    assert out["shown_on_map"] is True and app.ambient_manager.current_weather is WeatherType.RAIN


@pytest.mark.parametrize("foundry", [None, _foundry(return_value={"result": False}),
                                     _foundry(side_effect=ConnectionError("down"))])
def test_weather_still_counts_when_the_map_cannot_show_it(foundry):
    app = SimpleNamespace(ambient_manager=AmbientManager())
    out = run(execute_set_weather("snow", foundry=foundry, app_state=app))
    assert out["shown_on_map"] is False and "error" not in out
    assert app.ambient_manager.current_weather is WeatherType.SNOW


def _play(weather, shown=None, fxmaster=True, play_ok=True):
    """Run the real script under node; returns (result, the preset calls, the scene's ai-gm.weather flag)."""
    f = _foundry(return_value={"result": True})
    run(show_weather(f, weather))
    stub = """
      const calls = [], shown = %s;
      const scene = {flags: {'ai-gm': {weather: shown}},
        update: async d => { scene.flags['ai-gm'].weather = d['flags.ai-gm.weather']; }};
      globalThis.game = {scenes: {active: scene}};
      if (%s) globalThis.FXMASTER = {api: {presets: {listActive: () => shown ? ['x'] : [],
        switch: async (name, o) => { calls.push(o.scene === scene ? 'stop' : '?'); return true; },
        play: async (name, o) => { calls.push(o.scene === scene ? name : '?'); return %s; }}}};
    """ % (json.dumps(shown), json.dumps(fxmaster), json.dumps(play_ok))
    js = (f"{stub}\n(async () => {{ {f.execute_js.await_args.args[0]} }})()"
          ".then(r => console.log(JSON.stringify([r, calls, scene.flags['ai-gm'].weather])));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(not node, reason="node not available")
@pytest.mark.parametrize("weather,kw,expected", [
    (WeatherType.RAIN, {}, [True, ["monsoon", "fog"], "rain"]),
    (WeatherType.RAIN, {"shown": "rain"}, [True, [], "rain"]),                             # no restart
    (WeatherType.BLIZZARD, {"shown": "snow"}, [True, ["stop", "blizzard", "fog"], "blizzard"]),
    (WeatherType.CLEAR, {"shown": "rain"}, [True, ["stop"], None]),
    (WeatherType.CLEAR, {}, [True, [], None]),
    (WeatherType.RAIN, {"fxmaster": False}, [False, [], None]),
    (WeatherType.RAIN, {"play_ok": False}, [False, ["monsoon"], None]),
])
def test_script_changes_the_active_scene(weather, kw, expected):
    assert _play(weather, **kw) == expected
