"""Behavioral edge coverage for Foundry chat intake and proactive turns."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from foundry.chat_listener import ChatListener


def make(**overrides):
    values = dict(
        foundry=MagicMock(),
        llm=MagicMock(),
        dispatcher=MagicMock(),
        state_tracker=MagicMock(),
        db=MagicMock(),
    )
    values.update(overrides)
    listener = ChatListener(**values)
    listener.narrative_sink = SimpleNamespace(narration=AsyncMock())
    listener.state_tracker.state.mode = "explore"
    listener.state_tracker.state.player_actors = {"Aria": "u1"}
    listener.state_tracker.get_snapshot.return_value = "snapshot"
    listener.db.get_active_session = AsyncMock(return_value="session")
    return listener


def run(coro):
    return asyncio.run(coro)


def test_remember_check_filters_failures_and_tracks_prompts_and_deferred_rolls():
    ll = make()
    ll._remember_check({"success": False, "type": "prompt_player", "player_id": "u1"})
    ll._remember_check(
        {
            "success": True,
            "type": "prompt_player",
            "player_id": "u1",
            "_audit": {"params": '{"question":"What do you do?"}'},
        }
    )
    assert ll._pending_checks == {}

    ll._remember_check(
        {
            "success": True,
            "type": "prompt_player",
            "player_id": "u1",
            "_audit": {"params": '{"question":"Make a Wisdom save"}'},
        }
    )
    assert ll._pending_checks == {"u1": "Make a Wisdom save"}

    ll._remember_check(
        {
            "success": True,
            "type": "attack_with_item",
            "item": "Longsword",
            "deferred_to_player": True,
            "player_name": "Aria",
            "dc": 15,
            "_audit": {"params": "not-json"},
        }
    )
    assert ll._pending_checks["u1"] == "Longsword attack (private DC 15) for Longsword"
    ll._remember_check(
        {
            "success": True,
            "type": "check",
            "ability": "Dexterity",
            "deferred_players": ["Aria", "Unknown", ""],
            "_audit": {"params": '{"reason":"trap"}'},
        }
    )
    assert ll._pending_checks["u1"] == "Dexterity saving throw for trap"
    assert ll._pending_checks["Unknown"] == "Dexterity saving throw for trap"


def test_describe_rolls_handles_initiative_damage_and_deduplicated_natural_rolls():
    ll = make()
    assert (
        ll._describe_rolls(
            {"flags": {"core": {"initiativeRoll": True}}, "rolls": []}, "Aria"
        )
        == ""
    )
    assert ll._describe_rolls({"flavor": "initiative", "rolls": []}, "Aria") == ""
    ll._pending_checks["u1"] = "Dexterity save"
    msg = {
        "id": "m1",
        "author": {"id": "u1"},
        "flavor": "Save vs. trap",
        "flags": {"dnd5e": {"roll": {"type": "save"}, "ability": "dex"}},
        "rolls": [
            {
                "type": "save",
                "total": 20,
                "formula": "1d20+3",
                "dice": [{"faces": 20, "results": [{"result": 20}]}],
            }
        ],
    }
    first = ll._describe_rolls(msg, "Aria")
    assert (
        "natural 20" in first
        and "Dexterity" in first
        and "requested check: Dexterity save" in first
    )
    assert ll._describe_rolls(msg, "Aria") == ""
    ll._pending_checks["u1"] = "Strength check"
    damage = ll._describe_rolls(
        {"rolls": [{"total": 8, "formula": "1d8", "type": "damage"}]}, "Aria"
    )
    assert "for damage" in damage and ll._pending_checks["u1"] == "Strength check"
    assert "natural 1" in ll._describe_rolls(
        {"rolls": [{"total": 2, "isFumble": True}]}, "Aria"
    )


def test_flush_batches_multiple_inputs_and_logs_turn_failure():
    ll = make()
    ll._running = True
    ll._pending_batch_inputs = [("Aria", "go north", {}), ("Borin", "I follow", {})]
    ll._run_turn = AsyncMock()
    ll._reset_idle_timer = MagicMock()
    run(ll._flush_input_batch(0))
    ll._run_turn.assert_awaited_once_with("Aria: go north\nBorin: I follow", "Table")
    assert ll._batch_committed
    ll._reset_idle_timer.assert_called_once()

    ll._pending_batch_inputs = [("Aria", "again", {})]
    ll._run_turn.side_effect = RuntimeError("turn failed")
    run(ll._flush_input_batch(0))
    assert ll._pending_batch_inputs == []
    assert ll._reset_idle_timer.call_count == 2


@pytest.mark.parametrize(
    "running,pending,degraded,mode,session,expected",
    [
        (False, True, False, "explore", "s", False),
        (True, False, False, "explore", "s", False),
        (True, True, True, "explore", "s", False),
        (True, True, False, "combat", "s", False),
        (True, True, False, "explore", None, False),
        (True, True, False, "explore", "s", True),
    ],
)
def test_exploration_gate_only_runs_when_scene_is_live(
    running, pending, degraded, mode, session, expected
):
    ll = make()
    ll._running = running
    ll._exploration = SimpleNamespace(pending=pending)
    ll._degraded_mode_active = degraded
    ll.state_tracker.state.mode = mode
    ll.db.get_active_session = AsyncMock(return_value=session)
    ll._run_proactive_action = AsyncMock()
    run(ll._on_exploration())
    assert ll._run_proactive_action.await_count == int(expected)
    if expected:
        assert ll._run_proactive_action.await_args.args == ("exploration",)


def test_npc_context_formats_present_hidden_named_and_scene_authored_context():
    ll = make()
    ll.state_tracker.state.player_actors = {"Aria": "u1"}
    ll.state_tracker.state.current_scene = "Crypt"
    ll.state_tracker.get_encounter_context.return_value = ""
    ll.foundry.get_actors = AsyncMock(
        return_value=[
            {
                "id": "a1",
                "name": "Aria",
                "uuid": "Actor.a1",
                "hp": 8,
                "max_hp": 12,
                "languages": ["Common"],
            },
            {"id": "n1", "name": "Wight", "uuid": "Actor.n1", "hp": 9, "max_hp": 9},
            {"id": "n2", "name": "Mira", "uuid": "Actor.n2"},
        ]
    )
    ll.foundry.get_scene_tokens = AsyncMock(
        return_value=[
            {"id": "t1", "actorId": "a1", "name": "Aria", "x": 10, "y": 20},
            {
                "id": "hidden1",
                "actorId": "n1",
                "name": "Wight",
                "x": 30,
                "y": 40,
                "hidden": True,
            },
            {
                "id": "hidden2",
                "actorId": "n1",
                "name": "Wight",
                "x": 30,
                "y": 40,
                "hidden": True,
            },
        ]
    )
    ll.foundry.get_scene_details = AsyncMock(
        return_value={
            "data": {
                "flags": {
                    "ai-gm": {
                        "atmosphere": "dusty",
                        "weather": "rain",
                        "soundscape": "bells",
                    }
                }
            }
        }
    )
    ll._npc_registry = MagicMock()
    ll._npc_registry.get_npc_by_name.return_value = SimpleNamespace(npc_id="mira")
    ll._npc_registry.get_npc_context.return_value = "A patient guide."
    blocks = run(ll._get_npc_context("Mira waits"))
    by_kind = {b.label: b.text for b in blocks}
    assert "Aria" in by_kind["characters"] and "Common" in by_kind["characters"]
    assert "Wight" in by_kind["hidden"] and "hidden1" in by_kind["hidden"]
    assert "Mira" in by_kind["named characters"]
    assert by_kind["mood"] == "Scene mood: dusty"
    assert by_kind["weather"].endswith("rain") and by_kind["soundscape"].endswith(
        "bells"
    )


def test_npc_context_survives_foundry_failures_and_uses_ambient_fallback():
    ll = make()
    ll.foundry.get_actors = AsyncMock(side_effect=RuntimeError("actors"))
    ll.foundry.get_scene_tokens = AsyncMock(side_effect=RuntimeError("tokens"))
    ll.state_tracker.get_encounter_context.return_value = ""
    ll.foundry.get_scene_details = AsyncMock(side_effect=RuntimeError("scene"))
    ll._ambient_manager = SimpleNamespace(
        get_atmosphere_description=lambda: "cold and still"
    )
    blocks = run(ll._get_npc_context())
    assert any("cold and still" in block.text for block in blocks)

    ll.foundry.get_scene_details = AsyncMock(return_value={})
    blocks = run(ll._get_npc_context())
    assert any("cold and still" in block.text for block in blocks)


def test_proactive_idle_dispatches_actions_and_respects_exploration_acknowledgement():
    exploration = MagicMock()
    ll = make()
    ll._exploration = exploration
    ll._turn_context = AsyncMock(return_value="context")
    ll.llm.generate = AsyncMock(
        return_value={
            "actions": [
                {"type": "narrate", "text": "A bell rings."},
                {"type": "speak", "text": "Who goes there?"},
            ]
        }
    )
    ll._record_actions = AsyncMock()
    ll._record_exchange = AsyncMock()
    ll.dispatcher.execute_batch = AsyncMock(
        return_value=[{"type": "narrate", "success": True}]
    )
    ll._record_action_resolved_events = AsyncMock()
    ll._on_results_callback = AsyncMock()
    run(ll._run_proactive_action("exploration"))
    ll.llm.generate.assert_awaited_once()
    assert ll.llm.generate.await_args.kwargs["user_message"]
    ll._record_actions.assert_awaited_once()
    ll._record_exchange.assert_awaited_once_with(
        None, ll.llm.generate.return_value["actions"]
    )
    exploration.acknowledge.assert_called_once_with(
        [{"type": "narrate", "success": True}]
    )
    ll._on_results_callback.assert_awaited_once_with(
        [{"type": "narrate", "success": True}]
    )


def test_truncated_results_and_malformed_audit_entries():
    from foundry.chat_listener import _landed_actions, _outcomes, FoundryChatTransport

    rows = _outcomes(
        [
            dict(type="skill_check", result={"total": 4}),
            dict(type="saving_throw", result={"total": 4}, dc=10, detail="x" * 900),
        ]
    )
    assert "passed" not in rows[0] and len(rows[1]["summary"]) == 761
    assert _landed_actions(
        [
            dict(type="roll", success=True, _audit={"params": p})
            for p in ["{", "[]", None, '{"die":20}']
        ]
    ) == [("roll", {"die": 20})]
    envelope = {"content": "secret"}
    for _ in range(6):
        envelope = {"data": envelope}
    assert FoundryChatTransport.unwrap_chat_event(envelope) == {
        "data": {"content": "secret"}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "summary,poster",
    [
        (OSError("offline"), "ai-gm-cinematic/test/scene/recap.jpg"),
        (" ", "https://example.test/recap.jpg"),
    ],
)
async def test_public_recap_filters_private_history_even_when_summary_fails(
    summary, poster
):
    import json

    ll = make()
    ll.db.get_conversation_history = AsyncMock(
        return_value=[
            dict(
                role="assistant",
                content=json.dumps(
                    dict(type="narrate", text=text, whisper_to=audience)
                ),
            )
            for text, audience in [
                ("The gate opened.", None),
                ("Hidden tunnel", ["GM"]),
            ]
        ]
    )
    ll.llm.generate_text = AsyncMock(side_effect=[summary])
    ll.foundry.execute_js = AsyncMock(return_value={"result": poster})
    ll.foundry.create_entity = AsyncMock()
    await ll._export_public_session_recap("s", "")
    ll.db.get_conversation_history.assert_not_awaited()
    await ll._export_public_session_recap("s", "Port")
    page = ll.foundry.create_entity.await_args.args[1]["pages"][0]["text"]["content"]
    assert "The gate opened." in page and "Hidden tunnel" not in page
    assert "Hidden tunnel" not in ll.llm.generate_text.await_args.args[0]
    assert (poster in page) == poster.startswith("ai-gm-")


@pytest.mark.asyncio
@pytest.mark.parametrize("online", [True, False])
async def test_opening_uses_first_public_narration_for_arrival_and_survives_map_failure(
    online, monkeypatch
):
    monkeypatch.setattr(
        "foundry.chat_listener.load_prologue_entry", AsyncMock(return_value=None)
    )
    ll = make()
    ll._turn_context = AsyncMock(return_value="")
    ll._played_before = AsyncMock(return_value=False)
    ll._campaign_loader = SimpleNamespace(
        get_session_plan=AsyncMock(return_value="Reach the tower"),
        get_character_hooks=AsyncMock(side_effect=OSError()),
    )
    ll.foundry.execute_js = AsyncMock(
        side_effect=[{"result": {"arrival": True}}, {}]
        if online
        else [OSError(), OSError()]
    )
    ll.foundry.get_actors = AsyncMock(return_value=[])
    ll.foundry.get_scene_tokens = AsyncMock(return_value=[])
    actions = (
        [
            dict(type="narrate", text="private", whisper_to=["a"]),
            dict(type="narrate", text="Opening"),
            dict(type="narrate", text="Next"),
        ]
        if online
        else []
    )
    ll.llm.generate = AsyncMock(return_value={"actions": actions})
    ll._record_actions = AsyncMock()
    ll._record_exchange = AsyncMock()
    ll.dispatcher.execute_batch = AsyncMock(return_value=[])
    await ll._run_proactive_action("session_start")
    assert "Reach the tower" in ll.llm.generate.await_args.kwargs["user_message"]
    sent = ll.dispatcher.execute_batch.await_args.args[0]
    assert [a.get("cinematic") for a in sent] == (
        [None, "arrival", None] if online else []
    )


@pytest.mark.asyncio
async def test_exploration_lifecycle_and_result_delivery_without_combat_loop():
    ll = make()
    ll._running = True
    ll._exploration = MagicMock()
    ll._combat_loop = None
    ll.state_tracker.set_combat_mode = AsyncMock()
    ll._record_exchange = AsyncMock()
    ll._process_player_input = AsyncMock(
        return_value=([], [{"type": "narrate", "success": True}])
    )
    assert await ll._exploration_active()
    await ll._process_normal_input("Look", "Aria", "", "")
    await ll._process_combat_input("Look", "Aria", "", "", owner=False)
    assert ll._exploration.acknowledge.call_count == 2
    for kind in ("start", "end", "unknown"):
        await ll._handle_combat_event({"type": kind})
    assert [
        c.kwargs["in_combat"] for c in ll.state_tracker.set_combat_mode.await_args_list
    ] == [True, False]
    ll._scene_awareness = None
    ll.state_tracker.set_scene = AsyncMock()
    ll.foundry._get_active_scene_name = AsyncMock(return_value="Keep")
    await ll.sync_active_scene()
    ll.state_tracker.set_scene.assert_awaited_once_with("Keep")


def test_legacy_roll_and_single_idle_style(monkeypatch):
    ll = make()
    result = ll._describe_rolls(
        {
            "flags": {"dnd5e": {"roll": "damage"}},
            "rolls": [{"type": "D20Roll", "total": 6}],
        },
        "Aria",
    )
    assert "damage" in result and "D20Roll" not in result
    ll._IDLE_BEAT_STYLES = [("only", "Listen")]
    assert ll._pick_idle_beat_style() == ll._pick_idle_beat_style() == "Listen"
    monkeypatch.setattr("foundry.chat_listener.settings.gm_idle_timeout", 0)
    ll._reset_idle_timer()
    assert not ll._idle_timer_task
