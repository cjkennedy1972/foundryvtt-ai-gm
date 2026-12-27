"""An explicit combat stop silences narration that is still being generated or waiting its turn.

Rehearsal 2026-12-27: a lair narration was dispatched just before /api/combat/stop answered, and its
generated audio began on both clients two seconds later.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from combat.loop import CombatLoop

import pytest

from api.deps import AppState
from api.routes.combat import stop_combat_endpoint
from tts import playback


@pytest.fixture
def table(monkeypatch):
    """A table whose voice server answers only once `release` is set. `log` holds what happened, in order."""
    log, release = [], asyncio.Event()

    async def synthesize(text, *_):
        log.append(f"generate {text}")
        await release.wait()
        return "http://engine/audio/narr_1.wav"

    async def execute_js(script):
        log.append("stopAll" if "stopAll" in script else "play")
        return {"result": {"ok": True}}

    monkeypatch.setattr(playback, "_tts_service", SimpleNamespace(narrate=synthesize, speak=synthesize))
    monkeypatch.setattr(playback, "_tts_engine", "server")
    monkeypatch.setattr(playback, "_active_playback_task", None)
    monkeypatch.setattr(playback, "_chat_listener", None)
    monkeypatch.setattr(playback, "_duration_from_url", lambda url: 0)
    state = AppState()
    state.foundry_client = SimpleNamespace(execute_js=execute_js)
    tracker = MagicMock()
    tracker.state.mode = "combat"
    tracker.set_combat_mode = AsyncMock()
    state.combat_loop = CombatLoop(state.foundry_client, MagicMock(), MagicMock(), tracker, AsyncMock())
    state.combat_loop._clear_bossbar = AsyncMock()
    return SimpleNamespace(state=state, foundry=state.foundry_client, log=log, release=release)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, ConnectionError("relay down")])
async def test_stop_cancels_lines_being_generated_and_waiting(table, failure):
    lines = [asyncio.create_task(playback.narrate("The lair shakes.", table.foundry)),
             asyncio.create_task(playback.speak("Flee!", "Soth", None, table.foundry))]
    await asyncio.sleep(0.01)
    assert table.log == ["generate The lair shakes."]

    async def last_turn():
        """The turn being settled gets one more line out."""
        lines.append(asyncio.create_task(playback.narrate("Stones fall.", table.foundry)))

    async def end_encounter(_id):
        table.log.append("end")
        if failure:
            raise failure

    table.state.combat_loop._cancel_loop = last_turn
    table.foundry.end_encounter = end_encounter
    response = await asyncio.wait_for(stop_combat_endpoint(table.state), 1)
    assert response == {"status": "stopped"} if not failure else response.status_code == 502
    assert all(line.done() for line in lines)

    table.release.set()  # the voice server answers after the stop
    await asyncio.sleep(0.01)
    assert table.log == ["generate The lair shakes.", "stopAll", "end"]
    assert not playback.is_speaking() and not playback._queued_tasks

    await playback.narrate("Quiet returns.", table.foundry)  # the next narration still plays
    assert table.log[3:] == ["generate Quiet returns.", "play"]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["server", "browser"])
async def test_stop_catches_a_line_whose_task_has_not_started(table, monkeypatch, engine):
    monkeypatch.setattr(playback, "_tts_engine", engine)
    table.release.set()
    line = asyncio.create_task(playback.narrate("The lair shakes.", table.foundry))
    await playback.stop_playback(table.foundry)
    table.release.set()
    await asyncio.wait_for(line, 1)
    assert table.log == ["stopAll"]


@pytest.mark.asyncio
async def test_idle_stop_preserves_exploration_audio(table):
    loop = table.state.combat_loop
    loop.state_tracker.state.mode = "exploration"
    loop.state_tracker.state.combat.in_combat = False
    await stop_combat_endpoint(table.state)
    assert table.log == []
