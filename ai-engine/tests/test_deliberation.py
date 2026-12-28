from unittest.mock import AsyncMock, MagicMock

import pytest

from actions.dispatcher import ActionDispatcher
from foundry.deliberation import Decision, classify
from foundry.roll_request import roll_link
from foundry.chat_listener import ChatListener


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,ids,success", [
    ("prompt_party", [], True), ("prompt_group", ["a", "b"], True),
    ("prompt_group", ["a", "a"], False), ("prompt_group", ["a", "x"], False),
])
async def test_prompt_audience(kind, ids, success):
    app, foundry = MagicMock(), AsyncMock()
    app.state_tracker.state.player_actors = {"A": "a", "B": "b", "C": "c"}
    foundry.chat_message.return_value = {"success": True}
    payload = {"type": kind, "question": "Which way?"}
    if ids:
        payload["player_ids"] = ids
    dispatcher = ActionDispatcher(foundry, app)
    result = await dispatcher.execute(payload)
    assert result["success"] is success
    if success:
        assert result["player_ids"] == (ids or ["a", "b", "c"])
        assert foundry.chat_message.await_args.kwargs["whisper"] == ids
    else:
        foundry.chat_message.assert_not_called()
    app.state_tracker.state.mode = "combat"
    assert not (await dispatcher.execute(payload))["success"]


@pytest.mark.parametrize("question,link", [
    ("Please roll Wisdom (Perception).", " [[/check skill=prc]]"),
    ("Investigation check", " [[/check skill=inv]]"),
    ("Dexterity saving throw", " [[/save ability=dex]]"),
    ("Strength check", " [[/check ability=str]]"),
    ("Roll Stealth or Athletics", ""), ("Roll damage", ""), ("Look around", ""),
])
def test_native_roll_links(question, link):
    assert roll_link(question) == link


@pytest.fixture
def table(monkeypatch):
    listener = ChatListener(AsyncMock(), MagicMock(), MagicMock(), MagicMock(), AsyncMock())
    listener._running = True
    listener._reset_idle_timer = MagicMock()
    listener._run_turn = AsyncMock()
    listener._turn_context = AsyncMock(return_value="A wire spans the door.")
    listener.llm.generate_text = AsyncMock()
    listener.state_tracker.state.mode = "exploration"
    listener.narrative_sink = AsyncMock()
    monkeypatch.setattr("foundry.chat_listener.playback.is_active", lambda: False)
    return listener


@pytest.mark.asyncio
async def test_perception_argon_card_preserves_debate(table):
    table._decision = Decision({"a", "b"})
    table.llm.generate_text.side_effect = ["Roll Perception.", "A wire spans the door."]
    msg = {"author": {"id": "a"}, "speaker": {"alias": "A"}}
    await table.handle_message(dict(msg, content="I look at the door"))
    assert "[[/check skill=prc]]" in table.narrative_sink.narration.await_args.args[0]
    card = dict(msg, id="roll-id", isRoll=True, rolls=[{"formula": "1d20", "total": 19}],
                flags={"dnd5e": {"roll": {"type": "skill", "skillId": "prc"}}})
    await table.handle_message(card)
    await table.handle_message(card)
    assert table.llm.generate_text.await_count == 2
    assert not table._pending_checks and not table._decision.replies
    table._run_turn.assert_not_called()


@pytest.mark.asyncio
async def test_choices_and_information(table):
    question = {"author": "a"}
    route = table._route_exploration
    table.llm.generate_text.side_effect = ["discuss", "unknown", "commit", "observe", "It is locked."]
    assert await route(question, "What do you think?", "A", False)
    assert table._table_talk
    assert await route(question, "uh", "A", False)
    assert table.narrative_sink.narration.await_args.kwargs["whisper"] == ["a"]
    assert not await route(question, "I open the door", "A", False)
    assert await route(dict(question, whisper=["gm"]), "Is it locked?", "A", False)
    assert table.narrative_sink.narration.await_args.kwargs["whisper"] == ["a"]
    table._decision = Decision({"a", "b"}, "I examine the seal")
    assert await route(question, "I examine the seal.", "A", False)
    assert await route({"author": "c"}, "Decision: enter", "C", False)
    table._run_turn.assert_not_called()
    assert await route({"author": "b"}, "Decision: follow A", "B", False)
    table._run_turn.assert_awaited_once()
    assert not table._decision
    assert await classify(table.llm, "Dexterity", None, "", True) == "roll"
