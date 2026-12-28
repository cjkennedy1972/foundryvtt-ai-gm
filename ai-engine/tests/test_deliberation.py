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
    app.state_tracker.state.player_actors = {"A": "a", "B": "b", "C": "c", "Offline": "d"}
    foundry.execute_js.return_value = {"result": ["a", "b", "c"]}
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
    listener._record_exchange = AsyncMock()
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
    assert not await route({"author": "c"}, "Decision: enter", "C", False)
    table._run_turn.assert_not_called()
    assert await route({"author": "b"}, "Decision: follow A", "B", False)
    table._run_turn.assert_awaited_once()
    assert not table._decision
    assert await classify(table.llm, "Dexterity", None, "", True) == "roll"


@pytest.mark.parametrize("text", ["Make an attack roll using Strength", "Roll damage plus your Dexterity modifier",
                                  "Do you check the nature shrine?"])
def test_no_misleading_buttons(text):
    assert not roll_link(text)


@pytest.mark.asyncio
async def test_private_decision_and_gm_resolution(table):
    table._decision = Decision({"a", "b"})
    msg = {"author": "a", "whisper": ["gm"]}
    table.llm.generate_text.return_value = "discuss"
    assert await table._route_exploration(msg, "Maybe.", "A", False)
    assert not table._decision.replies
    assert await table._route_exploration(msg, "Decision: secret", "A", False)
    table._run_turn.assert_not_called()
    await table._handle_gm_command("GM", "/gm resolve decision")
    table._run_turn.assert_awaited_once()
    assert "secret" not in table._run_turn.await_args.args[0]
    assert not await table._route_exploration(msg, "Decision: another", "A", False)


@pytest.mark.asyncio
async def test_compound_and_explicit_actions(table):
    table.llm.generate_text.return_value = "commit"
    for text in ["I examine the lever then pull it", "I look at the guard and stab him",
                 "I read the scroll of fireball at the ogre", "Decision: I use Perception and disarm it"]:
        assert await classify(table.llm, text, None, "") == "commit"
    assert table.llm.generate_text.await_count == 3
    assert await classify(table.llm, "A rolled 15 for Stealth (requested check: passive Perception)", None, "", True) == "roll"


@pytest.mark.asyncio
async def test_public_search_only_retires_own_find(table, monkeypatch):
    from scene.exploration import Exploration
    exp = table._exploration = Exploration(MagicMock(), AsyncMock())
    exp._beats.extend(["A's search finds a wire. Tell them what gives it away.", "B's search finds treasure.",
                       "GM EYES ONLY: ambush"])
    table.foundry.execute_js.return_value = {"result": ["The door is oak."]}
    table.llm.generate_text.return_value = "There is a wire."
    monkeypatch.setattr("foundry.chat_listener.playback.is_active", lambda: True)
    voice = AsyncMock()
    monkeypatch.setattr("foundry.chat_listener.playback.narrate", voice)
    await table._answer_observation({}, "a", "A", "Perception 19", False, True)
    context = table.llm.generate_text.await_args.kwargs["context"]
    assert "wire" in context and "treasure" not in context and "ambush" not in context
    assert len(exp._beats) == 2
    table._record_exchange.assert_awaited_once()
    voice.assert_called_once()


@pytest.mark.asyncio
async def test_checks_use_dispatcher_and_keep_dc_private(table):
    table.llm.generate_text.return_value = "CHECK investigation 16"
    table.dispatcher.execute_batch = AsyncMock(return_value=[{"success": True, "deferred_to_player": True}])
    table._record_action_resolved_events = AsyncMock()
    await table._answer_observation({"speaker": {"actor": "abc"}}, "a", "A", "Look", False, False)
    assert table.dispatcher.execute_batch.await_args.args[0][0]["dc"] == 16
    table._record_action_resolved_events.assert_awaited_once()
    await table._answer_observation({}, "a", "A", "Look", True, False)
    assert "16" not in table.narrative_sink.narration.await_args.args[0]
    assert "16" in table._pending_checks["a"]
    table.narrative_sink.narration.return_value = {"success": False}
    await table._answer_observation({}, "a", "A", "Investigation 12", False, True)
    table._record_exchange.assert_not_called()


@pytest.mark.asyncio
async def test_table_talk_reminder_and_failure(table):
    table._table_talk.append("A: Shall we go?")
    await table._process_proactive_action()
    await table._idle_countdown(0)
    table.narrative_sink.narration.assert_awaited_once()
    table.llm.generate_text.side_effect = RuntimeError()
    assert await table._route_exploration({"author": "a"}, "Perhaps", "A", False)
    assert table.narrative_sink.narration.await_args.kwargs["whisper"] == ["a"]


@pytest.mark.asyncio
async def test_closed_listener_rejects_restart_and_malformed_prompts(table):
    from foundry.chat_listener import _roll_asked_for, _is_outcome_action
    table.begin_shutdown()
    await table.start()
    assert not table._running
    assert not _is_outcome_action(None)
    assert not _roll_asked_for([], [{"type": "prompt_player", "_audit": {"params": "{"}}])
    assert not roll_link("Roll a d20")
    assert not Decision({"a"}).add("b", "B", "go", "commit")


@pytest.mark.asyncio
async def test_unknown_roster_and_failed_check(table):
    app = MagicMock()
    result = await ActionDispatcher(table.foundry, app).execute({"type": "prompt_party", "question": "Go?"})
    assert not result["success"]
    table.llm.generate_text.return_value = "CHECK perception 13"
    table.dispatcher.execute_batch = AsyncMock(return_value=[{"success": False}])
    table._record_action_resolved_events = AsyncMock()
    await table._answer_observation({"speaker": {"actor": "a"}}, "a", "A", "Look", False, False)
    assert "13" in table._pending_checks["a"]
    assert "13" not in table.narrative_sink.narration.await_args.args[0]


@pytest.mark.asyncio
async def test_typed_perception_and_ordinary_roll(table):
    table._exploration = MagicMock()
    table._exploration.searched = AsyncMock(side_effect=RuntimeError("map unavailable"))
    table._exploration.search_feedback.return_value = []
    table._pending_checks["a"] = "Perception (private DC 12)"
    table.llm.generate_text.return_value = "A wire."
    await table.handle_message({"author": "a", "speaker": {"alias": "A"}, "content": "16"})
    table._exploration.searched.assert_awaited_once()
    table._record_exchange.assert_awaited_once()
    assert not await table._route_exploration({"author": "a"}, "A rolled 12 for Stealth", "A", True)


@pytest.mark.asyncio
async def test_commit_after_discussion_passes_context(table):
    table._table_talk.append("A: maybe wait")
    table._turn_context = AsyncMock(return_value="scene")
    table._process_normal_input = AsyncMock()
    await ChatListener._run_turn(table, "I enter", "B")
    assert "maybe wait" in table._process_normal_input.await_args.args[-1]
    assert not table._table_talk


@pytest.mark.asyncio
@pytest.mark.parametrize("skill", ["Perception", "Investigation"])
async def test_plain_roll_request_typed_answer_and_public_memory(table, skill):
    table.llm._conversation_history = []
    table._exploration = MagicMock()
    table._exploration.searched = AsyncMock()
    table._exploration.search_feedback.return_value = []
    table.llm.generate_text.side_effect = [f"Roll {skill}.", "A brass latch.", "Private clue."]
    actor = {"alias": "A", "actor": "pc"}
    msg = {"author": "a", "speaker": actor}
    await table.handle_message(dict(msg, content="I look at the door"))
    assert table._pending_checks["a"].startswith(skill.lower() + " for ")
    await table.handle_message(dict(msg, content="17"))
    table._exploration.searched.assert_awaited_once_with(actor, "prc" if skill == "Perception" else "inv", 17)
    await table._answer_observation(msg, "a", "A", "A secret?", True, False)
    assert len(table.llm._conversation_history) == 4
    assert "brass latch" in table.llm._conversation_history[-1]["content"]
    assert table._record_exchange.await_count == 2


@pytest.mark.asyncio
async def test_private_choice_reaches_only_gm_context(table):
    table._decision = Decision({"a", "b"})
    await table._route_exploration({"author": "a", "whisper": ["gm"]}, "Decision: hide", "A", False)
    assert table.narrative_sink.narration.await_args.kwargs["whisper"] == ["a"]
    await table._route_exploration({"author": "b"}, "Decision: enter", "B", False)
    args, kwargs = table._run_turn.await_args
    assert "hide" not in args[0]
    table._process_normal_input = AsyncMock()
    await ChatListener._run_turn(table, *args, **kwargs)
    assert "hide" in table._process_normal_input.await_args.args[-1]
    await table._handle_gm_command("GM", "/gm resolve decision")
    assert "No commitments" in table.narrative_sink.narration.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [8, 18])
async def test_check_objective_only_available_on_success(table, score):
    table.llm.generate_text.side_effect = ["CHECK investigation 15. Roll now.", "Dust."]
    await table._answer_observation({}, "a", "A", "Look at the altar", False, False)
    assert "15" not in table.narrative_sink.narration.await_args.args[0]
    request = table._pending_checks["a"]
    assert "altar" in request
    await table._answer_observation({}, "a", "A", f"A rolled {score} (requested check: {request})", False, True)
    assert ("altar" in table.llm.generate_text.await_args.kwargs["context"]) == (score >= 15)
    assert "15" not in table.llm.generate_text.await_args.kwargs["user_message"]


@pytest.mark.asyncio
async def test_compound_look_and_skill_phrasing(table):
    table.llm.generate_text.return_value = "commit"
    for text in ("I look at him. I stab him.", "I examine it & pull it", "I look inside to grab the gem"):
        assert await classify(table.llm, text, None, "") == "commit"
    for text in ("Make a Perception (Wisdom) check", "Roll **Perception**", "Roll for Perception"):
        assert "skill=prc" in roll_link(text)
    assert await classify(table.llm, "What is in his hand? Roll Perception", None, "", True) == "observe"
    table.llm.generate_text.return_value = "Roll Perception DC 17"
    await table._answer_observation({}, "a", "A", "Look", False, False)
    assert "17" not in table.narrative_sink.narration.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("report", ["I got a 18", "rolled an 18!", "natural 18", "I roll 18.", "18"])
async def test_typed_check_total_preserves_objective(table, report):
    table.llm.generate_text.return_value = "A loose stone."
    await table._answer_observation({}, "a", "A",
        f"{report} (requested check: perception (private DC 15) for the altar)", False, False)
    assert "altar" in table.llm.generate_text.await_args.kwargs["context"]


@pytest.mark.asyncio
async def test_automatic_check_resolves_once(table):
    table._exploration = MagicMock()
    table._exploration.searched = AsyncMock()
    table._exploration.search_feedback.return_value = []
    table.llm.generate_text.side_effect = ["CHECK perception 15", "A loose stone."]
    table.dispatcher.execute_batch = AsyncMock(return_value=[{"success": True, "result": {"total": 18}}])
    table._record_action_resolved_events = AsyncMock()
    actor = {"actor": "pc"}
    await table._answer_observation({"speaker": actor}, "a", "A", "Look at the altar", False, False)
    table._exploration.searched.assert_awaited_once_with(actor, "prc", 18)
    table.dispatcher.execute_batch.assert_awaited_once()
    assert "altar" in table.llm.generate_text.await_args.kwargs["context"]
    assert "a" not in table._pending_checks
    assert table.narrative_sink.narration.await_args.args[0] == "A loose stone."
    assert "!m.flags?.polyglot?.language" in table.foundry.execute_js.await_args.args[0]
