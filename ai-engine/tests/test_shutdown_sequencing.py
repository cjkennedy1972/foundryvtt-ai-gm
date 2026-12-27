"""Shutdown sequencing: pause the chat listener before tearing down its dependencies.

SIGTERM mid-turn used to run startup.shutdown -> chat_listener.stop() (which
does not drain in-flight work) and then close the DB. A turn still finishing
could call get_active_session_info() on a closed connection. The contract
pinned here is that listener.pause() is awaited before any component a pending
turn may touch is stopped or closed, and that a one-way closing latch stops new
work from being started while shutdown drains.
"""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from api import startup
from config import settings
from foundry.chat_listener import GameLoop
from persistence.db import Database
from tts import playback
from utils.tasks import spawn


@pytest.fixture
def offline_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "tts_enabled", False)
    monkeypatch.setattr(settings, "vault_embeddings_enabled", False)
    monkeypatch.setattr(settings, "admin_host", "127.0.0.1")
    monkeypatch.setattr(settings, "admin_token", "")
    monkeypatch.setattr(settings, "npc_agent_model", "")
    return settings


def _recorder(order, name, fail=False):
    async def _close():
        order.append(name)
        if fail:
            raise RuntimeError(name)
    return _close


class _MidTurnDB:
    def __init__(self, events):
        self.events = events
        self.closed = False

    async def get_active_session_info(self):
        assert not self.closed, "get_active_session_info called after database close"
        self.events.append("db.get_active_session_info")
        return {"id": "session-1"}

    async def close(self):
        self.events.append("db.close")
        self.closed = True


class _MidTurnListener:
    """ChatListener-shaped fake: pause cancels and drains the active turn."""

    _SHUTDOWN_TURN_GRACE = 0.0
    _SHUTDOWN_PLAYBACK_TIMEOUT = 0.0

    def __init__(self, db, events):
        self.db = db
        self.events = events
        self._running = True
        self._closing = False
        self._turn_epoch = 0
        self._running_lock = asyncio.Lock()
        self._active_work = None
        self._compaction = None
        self.foundry = SimpleNamespace()
        self.turn_started = asyncio.Event()
        self.supervisor = asyncio.create_task(self._run_interruptible(self._turn()))

    def begin_shutdown(self):
        self._closing = True
        self._running = False
        self._turn_epoch += 1

    async def _turn(self):
        self.events.append("turn.start")
        self.turn_started.set()
        try:
            await asyncio.Event().wait()  # only ends via cancellation from pause()
        finally:
            self.events.append("turn.done")

    async def _run_interruptible(self, work):
        self._active_work = asyncio.create_task(work)
        try:
            await self._active_work
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        finally:
            self._active_work = None

    async def pause(self):
        self.events.append("pause.start")
        async with self._running_lock:
            self._running = False
            self._turn_epoch += 1
            active = self._active_work
        if active and active is not asyncio.current_task():
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
        await self.db.get_active_session_info()
        self.events.append("pause.end")

    async def stop(self):
        assert self._running is False, "stop must follow pause"
        self.events.append("chat.stop")


@pytest.mark.asyncio
async def test_pause_drains_in_flight_turn_before_stopping_dependencies():
    events = []
    db = _MidTurnDB(events)
    listener = _MidTurnListener(db, events)
    await listener.turn_started.wait()

    state = SimpleNamespace(
        chat_listener=listener,
        combat_loop=SimpleNamespace(shutdown=_recorder(events, "combat.stop")),
        reinforcement_mgr=SimpleNamespace(stop=_recorder(events, "reinforce.stop")),
        foundry_client=SimpleNamespace(disconnect=_recorder(events, "foundry.disconnect")),
        db=db,
    )

    await startup.shutdown(state)
    await listener.supervisor

    assert events == [
        "turn.start",
        "pause.start",
        "turn.done",
        "db.get_active_session_info",
        "pause.end",
        "chat.stop",
        "combat.stop",
        "reinforce.stop",
        "foundry.disconnect",
        "db.close",
    ]
    assert db.closed is True


@pytest.mark.asyncio
async def test_pause_precedes_every_other_close():
    order = []
    mk = lambda name: SimpleNamespace(  # noqa: E731
        begin_shutdown=lambda: None,
        pause=_recorder(order, "chat.pause"),
        stop=_recorder(order, name),
    )
    state = SimpleNamespace(
        chat_listener=mk("chat.stop"),
        combat_loop=SimpleNamespace(shutdown=_recorder(order, "combat.stop")),
        reinforcement_mgr=SimpleNamespace(stop=_recorder(order, "reinforce.stop")),
        foundry_client=SimpleNamespace(disconnect=_recorder(order, "foundry.disconnect")),
        db=SimpleNamespace(close=_recorder(order, "db.close")),
        llm_manager=SimpleNamespace(close=_recorder(order, "llm.close")),
        npc_llm_manager=SimpleNamespace(close=_recorder(order, "npcllm.close")),
        tts_service=SimpleNamespace(close=_recorder(order, "tts.close")),
        map_generator=SimpleNamespace(close=_recorder(order, "map.close")),
    )

    await startup.shutdown(state)

    assert order == [
        "chat.pause", "chat.stop", "combat.stop", "reinforce.stop",
        "foundry.disconnect", "db.close", "llm.close", "npcllm.close",
        "tts.close", "map.close",
    ]


@pytest.mark.asyncio
async def test_pause_failure_does_not_strand_remaining_closers(caplog):
    order = []
    state = SimpleNamespace(
        chat_listener=SimpleNamespace(
            begin_shutdown=lambda: None,
            pause=_recorder(order, "chat.pause", fail=True),
            stop=_recorder(order, "chat.stop"),
        ),
        db=SimpleNamespace(close=_recorder(order, "db.close")),
    )

    with caplog.at_level(logging.ERROR, logger="ai-gm"):
        await startup.shutdown(state)

    assert order == ["chat.pause", "chat.stop", "db.close"]
    assert "Error closing chat listener pause during shutdown" in caplog.text


@pytest.mark.asyncio
async def test_lifespan_shutdown_pauses_before_closing_db(offline_settings):
    app = MagicMock()
    events = []

    async with main.lifespan(app):
        listener = app.state.chat_listener
        db = app.state.db
        real_pause, real_close = listener.pause, db.close

        async def pause():
            events.append("pause")
            await real_pause()

        async def close():
            events.append("db.close")
            await real_close()

        listener.pause = pause
        db.close = close

    assert events == ["pause", "db.close"]
    assert listener._running is False
    assert listener._closing is True
    assert db._conn is None


# --- Real GameLoop + in-memory Database tests --------------------------------
# The stubs above pin call order; these exercise the actual listener's active
# turn, compaction task, and reopen paths against a real SQLite connection.


async def _real_listener(monkeypatch):
    monkeypatch.setattr(playback, "stop_playback", AsyncMock())
    db = Database(":memory:")
    await db.init()
    await db.create_session("session-1", "C")
    state_tracker = MagicMock()
    state_tracker.state.mode = "explore"
    state_tracker.get_snapshot.return_value = "S"
    listener = GameLoop(
        foundry=MagicMock(), llm=MagicMock(), dispatcher=MagicMock(),
        state_tracker=state_tracker, db=db,
    )
    listener._running = True
    listener.narrative_sink = SimpleNamespace(narration=AsyncMock())
    listener._reset_idle_timer = MagicMock()
    return db, listener


@pytest.mark.asyncio
async def test_shutdown_grants_active_turn_time_to_record_actions(monkeypatch):
    db, listener = await _real_listener(monkeypatch)
    saved = []
    real_save = db.save_conversation

    async def save(*args):
        assert db._conn is not None, "turn wrote to the database after close"
        await real_save(*args)
        saved.append(args)

    db.save_conversation = save
    turn_started, release = asyncio.Event(), asyncio.Event()

    async def turn(*args):
        turn_started.set()
        await release.wait()
        await listener._record_exchange(
            "hello", [{"type": "narrate", "text": "done"}], speaker="A"
        )

    listener._run_turn = turn
    supervisor = asyncio.create_task(
        listener._run_interruptible(listener._run_turn("hello", "A"))
    )
    await turn_started.wait()

    async def release_soon():
        await asyncio.sleep(0.05)
        release.set()

    async with asyncio.TaskGroup() as tg:
        tg.create_task(release_soon())
        await startup.shutdown(SimpleNamespace(chat_listener=listener, db=db))
    await supervisor

    assert len(saved) == 2  # the player's line and the recorded action
    assert db._conn is None


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_pending_compaction(monkeypatch):
    db, listener = await _real_listener(monkeypatch)
    compaction_started, cleanup = asyncio.Event(), []

    async def maybe_compact(campaign, session_id):
        compaction_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Cleanup may still touch the DB on the way out.
            assert db._conn is not None, "compaction touched a closed database"
            await db.get_active_session_info()
            cleanup.append("done")
            raise

    listener._memory = SimpleNamespace(maybe_compact=maybe_compact)
    listener._compaction = spawn(listener._memory.maybe_compact("C", "session-1"))
    await compaction_started.wait()

    await startup.shutdown(SimpleNamespace(chat_listener=listener, db=db))

    assert listener._compaction.done()
    assert cleanup == ["done"]
    assert db._conn is None


@pytest.mark.asyncio
async def test_closing_latch_blocks_unpause_resume_session_and_combat(monkeypatch):
    db, listener = await _real_listener(monkeypatch)
    combat_loop = MagicMock()
    combat_loop.start_combat_loop = AsyncMock()
    listener._combat_loop = combat_loop
    listener.begin_shutdown()

    await listener._handle_hook_event({"hook": "pauseGame", "data": {"paused": False}})
    await listener.resume()
    await listener._handle_gm_command("GM", "/gm resume ai")
    await listener._start_combat()
    await listener._handle_combat_event({"type": "start"})
    await listener._cmd_start_session("C")
    await listener.handle_message({"content": "hello", "speaker": "A"})

    assert listener._closing is True
    assert listener._running is False
    combat_loop.start_combat_loop.assert_not_awaited()
    assert await db.get_active_session() == "session-1"
    await db.close()


@pytest.mark.asyncio
async def test_unpause_during_shutdown_cannot_restart_work(monkeypatch):
    """Mirrors a Foundry unpause arriving while combat_loop.shutdown is still live."""
    db, listener = await _real_listener(monkeypatch)
    reopened = []

    async def combat_shutdown():
        await listener._handle_hook_event({"hook": "pauseGame", "data": {"paused": False}})
        listener._pending_batch_inputs = [("A", "hello", {})]
        reopened.append(asyncio.create_task(listener._flush_input_batch(0)))
        await asyncio.sleep(0.01)

    await startup.shutdown(SimpleNamespace(
        chat_listener=listener,
        combat_loop=SimpleNamespace(shutdown=combat_shutdown),
        db=db,
    ))

    for task in reopened:
        await task
    assert listener._running is False
    assert listener._closing is True
    assert db._conn is None


@pytest.mark.asyncio
async def test_shutdown_bounds_a_wedged_stop_playback(monkeypatch):
    db, listener = await _real_listener(monkeypatch)
    started = asyncio.Event()

    async def wedged(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(playback, "stop_playback", wedged)
    listener._SHUTDOWN_PLAYBACK_TIMEOUT = 0.05

    t0 = time.monotonic()
    await startup.shutdown(SimpleNamespace(chat_listener=listener, db=db))

    assert started.is_set()
    assert time.monotonic() - t0 < 1.0
    assert db._conn is None
