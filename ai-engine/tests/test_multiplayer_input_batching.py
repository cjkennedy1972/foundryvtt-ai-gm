"""Tests for multi-player input batching — debouncing simultaneous player
messages into one combined GM turn instead of one turn per message.

Drives the real _handle_chat_event dispatch and observes calls to _run_turn
(the extracted single-turn body), rather than re-testing the LLM/dispatch
chain itself.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import settings
from foundry.chat_listener import ChatListener


def _make_listener():
    listener = ChatListener(
        foundry=MagicMock(),
        llm=MagicMock(),
        dispatcher=MagicMock(),
        state_tracker=MagicMock(),
        db=MagicMock(),
    )
    listener.db.get_active_session = AsyncMock(return_value="sess-1")
    listener._running = True
    listener._run_turn = AsyncMock()
    listener.state_tracker.state.mode = "explore"
    return listener


async def _send(listener, speaker, message):
    await listener._handle_chat_event({"speaker": speaker, "message": message, "type": "general"})


@pytest.fixture(autouse=True)
def _short_debounce(monkeypatch):
    """Fast, deterministic debounce window for these tests only."""
    monkeypatch.setattr(settings, "input_batch_debounce_seconds", 0.05)
    yield


def test_single_active_player_bypasses_debounce_entirely():
    """A fresh listener's first message has only one active speaker — no
    benefit to waiting, so it must run immediately, not after a delay."""
    listener = _make_listener()

    asyncio.run(_send(listener, "Alice", "I check the door."))

    listener._run_turn.assert_called_once_with("I check the door.", "Alice")


def test_two_active_players_get_batched_into_one_turn(monkeypatch):
    stop = AsyncMock()
    monkeypatch.setattr("foundry.chat_listener.playback.stop_playback", stop)

    async def scenario():
        listener = _make_listener()
        # Seed two distinct active speakers first (each alone still runs
        # immediately, matching the single-player-bypass behavior above).
        await _send(listener, "Alice", "first message establishes Alice")
        await _send(listener, "Bob", "first message establishes Bob")
        listener._run_turn.reset_mock()

        # Now both are "active" within the window — the next two messages
        # should coalesce into one combined turn instead of two.
        await _send(listener, "Alice", "I check the door.")
        await _send(listener, "Bob", "I ready my bow.")
        assert listener._run_turn.call_count == 0  # still inside the debounce window

        await asyncio.sleep(0.15)  # let the debounce window close

        listener._run_turn.assert_called_once()
        content, speaker = listener._run_turn.call_args[0]
        stop.assert_not_awaited()
        assert speaker == "Table"
        assert "I check the door." in content
        assert "I ready my bow." in content

    asyncio.run(scenario())


def test_combat_bypasses_debounce_even_with_multiple_active_players():
    async def scenario():
        listener = _make_listener()
        await _send(listener, "Alice", "seed")
        await _send(listener, "Bob", "seed")
        listener._run_turn.reset_mock()

        listener.state_tracker.state.mode = "combat"
        listener._combat_loop = MagicMock()
        listener._combat_loop.is_running = True

        await _send(listener, "Alice", "I attack the goblin.")

        # Must run immediately — no waiting for a debounce window in combat.
        listener._run_turn.assert_called_once_with("I attack the goblin.", "Alice", owner=False)

    asyncio.run(scenario())


def test_debounce_disabled_via_config_runs_immediately(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings, "input_batch_debounce_seconds", 0)
        listener = _make_listener()
        await _send(listener, "Alice", "seed")
        await _send(listener, "Bob", "seed")
        listener._run_turn.reset_mock()

        await _send(listener, "Alice", "I check the door.")

        listener._run_turn.assert_called_once_with("I check the door.", "Alice")

    asyncio.run(scenario())


def test_a_new_message_reschedules_the_batch_window():
    """A message arriving mid-window must extend the wait, not flush early —
    mirroring the existing idle-timer cancel-and-reschedule idiom."""
    async def scenario():
        listener = _make_listener()
        await _send(listener, "Alice", "seed")
        await _send(listener, "Bob", "seed")
        listener._run_turn.reset_mock()

        await _send(listener, "Alice", "first")
        await asyncio.sleep(0.03)  # well before the 0.05s window closes
        await _send(listener, "Bob", "second")  # reschedules the window

        await asyncio.sleep(0.03)
        assert listener._run_turn.call_count == 0  # original window would have fired by now

        await asyncio.sleep(0.1)
        listener._run_turn.assert_called_once()
        content, speaker = listener._run_turn.call_args[0]
        assert "first" in content
        assert "second" in content

    asyncio.run(scenario())


def test_message_arriving_while_flush_waits_on_turn_lock_is_not_dropped():
    """Regression test for a real bug: a flush task that has already popped
    its batch and is waiting to ACQUIRE self._turn_lock (a prior turn still
    running) used to get cancelled by a newer message, silently discarding
    the already-popped messages. It must now let the committed batch run
    and simply queue the new message onto its own fresh flush instead."""
    async def scenario():
        listener = _make_listener()
        await _send(listener, "Alice", "seed")
        await _send(listener, "Bob", "seed")
        listener._run_turn.reset_mock()

        # Simulate a prior turn still holding the lock.
        await listener._turn_lock.acquire()
        try:
            await _send(listener, "Alice", "first")
            await _send(listener, "Bob", "second")
            # Let the debounce window close — the flush task pops
            # ["first", "second"] and now blocks trying to acquire the lock
            # we're holding.
            await asyncio.sleep(0.1)
            assert listener._run_turn.call_count == 0  # still blocked on the lock

            # A third message arrives while the flush task is committed and
            # waiting on the lock — this used to cancel it and lose "first"
            # and "second" outright.
            await _send(listener, "Alice", "third")
            assert listener._run_turn.call_count == 0  # nothing has run yet either way
        finally:
            listener._turn_lock.release()

        # Give both the original (now-unblocked) flush and the new one
        # (its own debounce window) time to complete.
        await asyncio.sleep(0.2)

        assert listener._run_turn.call_count == 2
        all_content = [call.args[0] for call in listener._run_turn.call_args_list]
        assert any("first" in c and "second" in c for c in all_content)
        assert any("third" in c for c in all_content)

    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [True, False])
async def test_party_waits_for_distinct_authors_or_deadline(monkeypatch, second):
    listener = _make_listener()
    listener.db.get_active_session_info = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "party_response_seconds", 0.25)
    await listener._record_action_resolved_events([
        {"type": "prompt_party", "player_ids": ["a", "b"], "success": True}
    ], remember=False)

    async def answer(uid, text):
        await listener._handle_chat_event({"speaker": uid, "author": {"id": uid},
                                           "message": text, "type": "general"})

    listener.llm.generate_text = AsyncMock(side_effect=["discuss", "commit", "commit"])
    await answer("a", "Door")
    await answer("a", "Carefully")
    await asyncio.sleep(0.08)
    listener._run_turn.assert_not_called()
    if second:
        await answer("b", "Bow")
    else:
        listener.narrative_sink.narration = AsyncMock()
        await listener._idle_countdown(0)
        listener.narrative_sink.narration.assert_awaited_once()
        listener._run_turn.assert_not_called()
        return
    listener._run_turn.assert_awaited_once()
    content, speaker = listener._run_turn.await_args.args
    assert "Door" in content and "Carefully" in content
    assert ("Bow" in content) == second


@pytest.mark.asyncio
async def test_reply_during_whisper_dispatch_joins_party(monkeypatch):
    listener = _make_listener()
    listener.db.get_active_session_info = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "party_response_seconds", 10)

    async def reply(uid):
        await listener._handle_chat_event({"speaker": uid, "author": {"id": uid},
                                           "message": "Ready", "type": "general"})

    async with listener._turn_lock:
        first = asyncio.create_task(reply("a"))
        await asyncio.sleep(0)
        await listener._record_action_resolved_events([
            {"type": "prompt_party", "player_ids": ["a", "b"], "success": True}
        ], remember=False)
    listener.llm.generate_text = AsyncMock(return_value="commit")
    await first
    await reply("b")
    listener._run_turn.assert_awaited_once()
    assert "a: Ready\nb: Ready" in listener._run_turn.await_args.args[0]


@pytest.mark.asyncio
async def test_reply_waiting_for_dispatch_expires_on_pause():
    listener = _make_listener()
    async with listener._turn_lock:
        reply = asyncio.create_task(listener._handle_chat_event({
            "speaker": "A", "author": {"id": "a"}, "message": "Ready", "type": "general"}))
        await asyncio.sleep(0)
        listener._turn_epoch += 1
    await reply
    listener._run_turn.assert_not_called()
    assert not listener._pending_batch_inputs
