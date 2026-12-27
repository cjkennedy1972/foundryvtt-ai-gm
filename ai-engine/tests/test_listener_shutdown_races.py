"""Exercise shutdown through the actual tasks supervising player and NPC turns."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import startup
from foundry.client import FoundryClient
from tests.test_shutdown_sequencing import _real_listener


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["batch", "idle", "overlapping_pause"])
async def test_shutdown_drains_supervised_turn(monkeypatch, source):
    db, listener = await _real_listener(monkeypatch)
    started, recorded, cancelling = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def turn(*args, **kwargs):
        started.set()
        try:
            await asyncio.sleep(0.05)
            assert db._conn is not None
            recorded.set()
        except asyncio.CancelledError:
            cancelling.set()
            await asyncio.sleep(0.02)
            raise

    listener._run_turn = listener._run_proactive_action = turn
    tasks = []
    if source == "batch":
        listener._pending_batch_inputs = [("A", "x", {}), ("B", "y", {})]
        listener._input_batch_task = asyncio.create_task(listener._flush_input_batch(0))
    elif source == "idle":
        listener._last_proactive_beat_at = -1e9
        listener._idle_timer_task = asyncio.create_task(listener._idle_countdown(0))
    else:
        tasks.append(asyncio.create_task(listener._run_interruptible(turn())))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if source == "overlapping_pause":
            tasks.append(asyncio.create_task(listener.pause()))
            await asyncio.wait_for(cancelling.wait(), 1)
        await startup.shutdown(SimpleNamespace(chat_listener=listener, db=db))
        assert db._conn is None
        assert recorded.is_set() == (source != "overlapping_pause")
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
        if db._conn is not None:
            await db.close()


@pytest.mark.asyncio
async def test_npc_pause_keeps_foundry_event_worker(monkeypatch):
    db, listener = await _real_listener(monkeypatch)
    started, delivered = asyncio.Event(), asyncio.Event()

    async def reply(*args):
        started.set()
        await asyncio.Event().wait()

    async def hook(data):
        delivered.set()

    listener._handle_npc_chat_body = reply
    listener._is_player_message = AsyncMock(return_value=True)
    client = FoundryClient()
    client.subscribe("chat-events", listener._transport.handle_chat_event)
    client.subscribe("hooks", hook)
    worker = asyncio.create_task(client._event_worker())
    try:
        client._event_queue.put_nowait(("chat-events", {"content": "/npc Bob: hi", "speaker": {"alias": "A"}}))
        await asyncio.wait_for(started.wait(), 1)
        await listener.pause()
        client._event_queue.put_nowait(("hooks", {"hook": "pauseGame"}))
        await asyncio.wait_for(delivered.wait(), 1)
        assert not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await db.close()
