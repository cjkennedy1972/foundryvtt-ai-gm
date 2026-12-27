"""Behavioural coverage for foundry/chat_listener.py: helpers, lifecycle,
authorisation and echo guards, message intake, the streaming turn pipeline
and the degraded/combat paths."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import foundry.chat_listener as cl
from config import settings
from foundry.chat_listener import ChatListener, FoundryChatTransport
from llm.usage import TokenBudgetExceeded


def make(**overrides):
    kwargs = dict(
        foundry=MagicMock(), llm=MagicMock(), dispatcher=MagicMock(),
        state_tracker=MagicMock(), db=MagicMock(),
    )
    kwargs.update(overrides)
    listener = ChatListener(**kwargs)
    listener.foundry._ai_name = "AI GM"
    listener.foundry.chat_message = AsyncMock()
    listener.narrative_sink = SimpleNamespace(narration=AsyncMock())
    listener.db.get_active_session = AsyncMock(return_value="sess-1")
    listener.db.get_active_session_info = AsyncMock(
        return_value={"session_id": "sess-1", "campaign": "Camp"}
    )
    listener.state_tracker.state.mode = "explore"
    listener.state_tracker.get_snapshot = MagicMock(return_value="SNAP")
    return listener


def said(listener):
    return [c.args[0] for c in listener.narrative_sink.narration.call_args_list]


# ---------------------------------------------------------------- helpers

def test_unwrap_chat_event_descends_until_content_and_stops_on_cycles():
    inner = {"content": "hi"}
    assert FoundryChatTransport.unwrap_chat_event({"data": {"data": inner}}) is inner
    loop = {}
    loop["data"] = loop
    assert FoundryChatTransport.unwrap_chat_event(loop) is loop
    # a non-dict payload ends the walk at the last dict-or-value seen
    assert FoundryChatTransport.unwrap_chat_event({"data": "str"}) == "str"
    assert FoundryChatTransport.unwrap_chat_event({"data": None}) == {"data": None}


@pytest.mark.parametrize("text,name,req,expected", [
    ("two towering Revenants lunge", "Revenant", False, 2),
    ("a horde of Skeletons", "Skeleton", False, 6),
    ("Shadows cling to the walls", "Shadow", True, 0),      # bare mention needs a quantity word
    ("Shadows cling to the walls", "Shadow", False, 3),     # plural capitalised -> 3
    ("A Goblin waits", "Goblin", False, 1),                 # singular capitalised -> 1
    ("it retreats into the shadows", "Shadow", False, 0),   # lowercase common noun
    ("", "Goblin", False, 0),
    ("text", "", False, 0),
])
def test_mention_count(text, name, req, expected):
    assert cl._mention_count(text, name, require_quantity=req) == expected


def test_mention_count_wants_the_whole_word():
    assert cl._mention_count("lurching with a rattling hiss", "Rat", require_quantity=True) == 0
    assert cl._mention_count("a rat bolts", "Rat", require_quantity=True) == 1


def test_mention_count_number_does_not_leak_across_a_competing_noun():
    text = "three Goblins and Skeletons"
    assert cl._mention_count(text, "Goblin", require_quantity=True) == 3
    assert cl._mention_count(text, "Skeleton", require_quantity=True) == 0


def test_plain_text_strips_html_and_unescapes():
    assert cl._plain_text("<p>Hi &amp; <b>bye</b></p>") == "Hi & bye"
    assert cl._plain_text(None) == ""


def test_parse_actions_variants():
    ll = make()
    ll.llm._extract_json = None
    assert ll._parse_actions('{"actions":[{"type":"narrate","text":"x"}]}') == [{"type": "narrate", "text": "x"}]
    # prose-only reply is narrated
    assert ll._parse_actions("  The wind howls.  ") == [{"type": "narrate", "text": "The wind howls."}]
    # truncated JSON must NOT be read aloud
    with pytest.raises(ValueError):
        ll._parse_actions('{"actions":[{"type":"narr')
    with pytest.raises(ValueError):
        ll._parse_actions("   ")
    # non-dict JSON gives no actions
    assert ll._parse_actions("[1,2]") == []
    # extractor fallback (model prepended thinking text)
    ll.llm._extract_json = lambda s: '{"actions":[{"type":"roll"}]}'
    assert ll._parse_actions("thinking... {junk") == [{"type": "roll"}]


def test_find_actions_array_start_and_decode_next_action():
    ll = make()
    text = 'x "actions" is a word, then {"actions" :\n [ {"a":1}, {"b":2}'
    start = ll._find_actions_array_start(text)
    assert text[start:].lstrip().startswith('{"a":1}')
    assert ll._find_actions_array_start('{"actions": ') is None
    obj, pos = ll._decode_next_action(text, start)
    assert obj == {"a": 1}
    obj2, pos2 = ll._decode_next_action(text, pos)
    assert obj2 == {"b": 2}
    assert ll._decode_next_action(text, pos2) == (None, pos2)
    # closing bracket, partial object and non-dict values are not actions
    assert ll._decode_next_action("]", 0) == (None, 0)
    assert ll._decode_next_action('{"a":', 0) == (None, 0)
    assert ll._decode_next_action("5", 0) == (None, 0)


# -------------------------------------------------------------- lifecycle

def test_start_subscribes_to_every_channel_and_arms_idle_timer():
    ll = make()
    ll.foundry.subscribe_to_channel = AsyncMock()
    ll.foundry.subscribe = MagicMock()
    ll._update_player_actors = AsyncMock()
    ll._update_gm_users = AsyncMock()
    ll._restore_history = AsyncMock()

    async def run():
        await ll.start()
        armed = ll._idle_timer_task is not None
        ll._cancel_idle_timer()
        return armed

    assert asyncio.run(run()) is True
    assert ll._running is True
    channels = [c.args[0] for c in ll.foundry.subscribe_to_channel.await_args_list]
    assert channels == ["chat-events", "roll-events", "combat-events", "scene-events", "hooks"]
    handlers = {c.args[0]: c.args[1] for c in ll.foundry.subscribe.call_args_list}
    assert handlers["roll-events"] == ll._handle_roll_event
    assert handlers["hooks"] == ll._handle_hook_event
    ll._update_gm_users.assert_awaited_once()
    ll._restore_history.assert_awaited_once()


def test_stop_halts_combat_loop_and_idle_timer_and_pause_resume_toggle():
    loop = MagicMock()
    loop.stop = AsyncMock()
    ll = make(combat_loop=loop)
    ll._running = True

    async def run():
        ll._reset_idle_timer()
        await ll.stop()
        assert ll._idle_timer_task is None
        await ll.resume()
        r = ll._running
        await ll.pause()
        return r, ll._running

    assert asyncio.run(run()) == (True, False)
    loop.stop.assert_awaited_once()


def test_update_player_actors_sets_mapping_and_swallows_failure():
    ll = make()
    ll.foundry.get_player_actor_mapping = AsyncMock(return_value={"actor_names": {"Aria": "u1"}})
    asyncio.run(ll._update_player_actors())
    ll.state_tracker.state.set_player_actors.assert_called_once_with({"Aria": "u1"})

    ll2 = make()
    ll2.foundry.get_player_actor_mapping = AsyncMock(side_effect=RuntimeError("relay down"))
    asyncio.run(ll2._update_player_actors())          # must not raise
    ll2.state_tracker.state.set_player_actors.assert_not_called()


def test_update_gm_users_caches_ids_and_lowercased_names():
    ll = make()
    ll.foundry.execute_js = AsyncMock(return_value={"result": [
        {"id": "u1", "name": "Chris"}, {"id": "", "name": "NoId"}, {"id": "u3"},
    ]})
    asyncio.run(ll._update_gm_users())
    assert ll._gm_user_ids == {"u1", "u3"}
    assert ll._gm_user_names == {"chris", "noid"}

    # a malformed reply leaves the previous authorisation list untouched
    ll.foundry.execute_js = AsyncMock(return_value={"result": "nope"})
    asyncio.run(ll._update_gm_users())
    assert ll._gm_user_ids == {"u1", "u3"}
    ll.foundry.execute_js = AsyncMock(side_effect=RuntimeError("x"))
    asyncio.run(ll._update_gm_users())
    assert ll._gm_user_ids == {"u1", "u3"}


def test_load_campaign_settlements_replaces_previous_campaigns_settlements(monkeypatch):
    import campaign.vault as vault
    import campaign.settlement_integration as si

    ll = make()
    ll._world_clock = MagicMock()
    ll._world_clock.settlements = {"old": object()}

    class Store:
        exists = True

        def __init__(self, name):
            self.name = name

        async def load(self):
            return {"settlements": {"a": {}}}

    monkeypatch.setattr(vault, "CampaignStore", Store)
    monkeypatch.setattr(si, "deserialize_settlements", lambda d: {"a": "S1", "b": "S2"})
    asyncio.run(ll.load_campaign_settlements("Camp"))
    assert ll._world_clock.settlements == {}
    registered = [c.args[0] for c in ll._world_clock.register_settlement.call_args_list]
    assert registered == ["S1", "S2"]


def test_load_campaign_settlements_missing_campaign_and_errors(monkeypatch):
    import campaign.vault as vault

    ll = make()
    ll._world_clock = MagicMock()
    ll._world_clock.settlements = {"old": 1}

    class Missing:
        exists = False

        def __init__(self, name):
            pass

    monkeypatch.setattr(vault, "CampaignStore", Missing)
    asyncio.run(ll.load_campaign_settlements("Nope"))
    assert ll._world_clock.settlements == {}          # still cleared
    ll._world_clock.register_settlement.assert_not_called()

    class Boom:
        def __init__(self, name):
            raise RuntimeError("vault gone")

    monkeypatch.setattr(vault, "CampaignStore", Boom)
    asyncio.run(ll.load_campaign_settlements("Nope"))  # swallowed


def test_load_campaign_settlements_without_clock_is_noop(monkeypatch):
    ll = make()
    from campaign import vault
    ll._world_clock = None
    opened = []
    monkeypatch.setattr(vault, "CampaignStore", lambda name: opened.append(name))
    asyncio.run(ll.load_campaign_settlements("x"))
    assert opened == []  # no clock: the vault is never even opened


# ------------------------------------------------------- authorisation

def test_is_gm_author_role_list_is_authoritative_once_loaded(monkeypatch):
    ll = make()
    monkeypatch.setattr(settings, "foundry_username", "")
    # not loaded yet: name fallbacks apply
    assert ll._is_gm_author({"author": {"name": "Gamemaster"}})
    assert not ll._is_gm_author({"author": {"name": "Alice"}})
    assert not ll._is_gm_author({"author": "garbage"})
    ll._gm_user_ids = {"gm1"}
    ll._gm_user_names = {"chris"}
    assert ll._is_gm_author({"author": {"id": "gm1"}})
    assert ll._is_gm_author({"user": {"_id": "gm1"}})
    assert ll._is_gm_author({"author": {"name": "Chris"}})
    # a player displaying "GM" gets nothing once the real list is known
    assert not ll._is_gm_author({"author": {"name": "GM"}})
    assert not ll._is_gm_author({})


def test_is_gm_author_configured_username_fallback(monkeypatch):
    ll = make()
    monkeypatch.setattr(settings, "foundry_username", "AIUser")
    assert ll._is_gm_author({"author": {"name": "aiuser"}})
    assert not ll._is_gm_author({"author": {"name": "other"}})


def test_speaker_name_alias_then_non_gm_author_fallback():
    ll = make()
    assert ll._speaker_name({"speaker": {"alias": "Aria"}}) == "Aria"
    assert ll._speaker_name({"speaker": "Raw"}) == "Raw"
    # role list not loaded: alias-less message stays anonymous
    assert ll._speaker_name({"author": {"name": "Bob"}}) == ""
    ll._gm_user_ids = {"gm"}
    assert ll._speaker_name({"author": {"name": "Bob", "id": "p1"}}) == "Bob"
    # the AI's own alias-less posts (GM-tier author) stay anonymous
    assert ll._speaker_name({"author": {"name": "AI", "id": "gm"}}) == ""
    assert ll._speaker_name({"author": "str"}) == ""


def _player_msg(**kw):
    base = {"content": "I open the door", "speaker": {"alias": "Aria"}, "author": {"name": "Alice", "id": "p1"}}
    base.update(kw)
    return base


def test_is_player_message_filters():
    ll = make()
    ll._gm_user_ids = {"gm"}
    check = lambda m: asyncio.run(ll._is_player_message(m))  # noqa: E731
    assert check(_player_msg()) is True
    assert check(_player_msg(content="")) is False
    assert check(_player_msg(type="system")) is False
    assert check(_player_msg(speaker={"alias": ""}, author={"name": "AI", "id": "gm"})) is False  # programmatic echo
    assert check(_player_msg(speaker={"alias": "GM"})) is False
    assert check(_player_msg(author={"name": "Gamemaster"})) is False
    ll._ai_controlled_speakers.add("Bartender")
    assert check(_player_msg(speaker={"alias": "Bartender"})) is False
    assert check(_player_msg(author={"name": "Bartender"})) is False
    # whispers: to the GM is read, between players is private, REST echo dropped
    assert check(_player_msg(whisper=["gm"])) is True
    assert check(_player_msg(whisper=["gm", "p2"])) is False
    assert check(_player_msg(whisper=["p2"])) is False
    assert check(_player_msg(whisper=["gm"], author={"name": "REST API Module"})) is False
    ll._gm_user_ids = set()
    assert check(_player_msg(whisper=["gm"])) is False                   # no role list -> never trust


def test_is_player_message_drops_echo_of_our_own_text():
    ll = make()
    asyncio.run(ll._record_sent("The door creaks open slowly."))
    assert asyncio.run(ll._is_player_message(_player_msg(content="The door creaks open slowly."))) is False
    assert asyncio.run(ll._is_player_message(_player_msg(content="something else"))) is True


def test_reset_ai_speakers_forgets_npcs_keeps_ai_names():
    ll = make()
    ll._ai_controlled_speakers.add("Old NPC")
    ll.reset_ai_speakers()
    assert ll._ai_controlled_speakers == {settings.ai_name, "AI GM"}


@pytest.mark.parametrize("lookup,registered", [(False, True), (True, False), (None, False)])
def test_register_ai_speaker_only_when_lookup_says_not_a_player(monkeypatch, lookup, registered):
    ll = make()
    monkeypatch.setattr(cl, "_is_player_character", AsyncMock(return_value=lookup))
    asyncio.run(ll.register_ai_speaker("Gruk"))
    assert ("Gruk" in ll._ai_controlled_speakers) is registered
    asyncio.run(ll.register_ai_speaker(""))
    assert "" not in ll._ai_controlled_speakers


def test_record_sent_expires_entries_older_than_five_minutes():
    ll = make()
    ll._sent_messages_with_timestamp = [("stale", time.monotonic() - 301), ("fresh", time.monotonic() - 10)]
    asyncio.run(ll._record_sent("x" * 200))
    texts = [m for m, _ in ll._sent_messages_with_timestamp]
    assert "stale" not in texts and "fresh" in texts
    assert "x" * 120 in texts and "x" * 121 not in texts     # snippets are 120 chars


def test_record_actions_records_text_embedded_narrate_and_registers_speaker(monkeypatch):
    ll = make()
    monkeypatch.setattr(cl, "_is_player_character", AsyncMock(return_value=False))
    asyncio.run(ll._record_actions([
        {"type": "speak", "text": "Halt!", "npc_name": "Guard"},
        {"type": "setup_scene", "narrate": "A cold hall."},
        {"type": "roll", "text": "ignored"},
    ]))
    texts = [m for m, _ in ll._sent_messages_with_timestamp]
    assert texts == ["Halt!", "A cold hall."]
    assert "Guard" in ll._ai_controlled_speakers


# ---------------------------------------------------------- handle_message

def _wired(ll):
    ll._running = True
    ll._run_turn = AsyncMock()
    ll._is_player_message = AsyncMock(return_value=True)
    return ll


def test_handle_message_truncates_overlong_input(monkeypatch):
    monkeypatch.setattr(settings, "chat_message_max_length", 10)
    monkeypatch.setattr(cl.playback, "stop_playback", AsyncMock())
    ll = _wired(make())
    asyncio.run(ll.handle_message({"content": "<p>" + "a" * 50 + "</p>", "speaker": {"alias": "Aria"}}))
    args = ll._run_turn.await_args.args
    assert args[0] == "a" * 10 + " ... (truncated)"
    assert args[1] == "Aria"


def test_gm_command_requires_gm_author():
    ll = _wired(make())
    ll._handle_gm_command = AsyncMock()
    ll._gm_user_ids = {"gm"}
    asyncio.run(ll.handle_message({"content": "/gm end session", "author": {"id": "p1", "name": "Bob"}}))
    ll._handle_gm_command.assert_not_awaited()
    asyncio.run(ll.handle_message({"content": "/gm end session", "author": {"id": "gm"}, "speaker": {"alias": "Chris"}}))
    ll._handle_gm_command.assert_awaited_once_with("Chris", "/gm end session")
    ll._run_turn.assert_not_awaited()


def test_message_ignored_without_session_or_while_paused_or_for_non_players():
    ll = _wired(make())
    ll.db.get_active_session = AsyncMock(return_value=None)
    asyncio.run(ll.handle_message({"content": "hi", "speaker": {"alias": "A"}}))
    ll._run_turn.assert_not_awaited()

    ll = _wired(make())
    ll._is_player_message = AsyncMock(return_value=False)
    asyncio.run(ll.handle_message({"content": "hi", "speaker": {"alias": "A"}}))
    ll._run_turn.assert_not_awaited()

    ll = _wired(make())
    ll._running = False
    asyncio.run(ll.handle_message({"content": "hi", "speaker": {"alias": "A"}}))
    ll._run_turn.assert_not_awaited()


def test_player_message_interrupts_prologue_and_npc_chat_is_routed(monkeypatch):
    monkeypatch.setattr(cl.playback, "stop_playback", AsyncMock())
    ll = _wired(make())
    ll._handle_npc_chat = AsyncMock()

    async def run():
        ev = asyncio.Event()
        ll.foundry._prologue_interrupt_event = ev
        await ll.handle_message({"content": "/npc Bob: hello", "speaker": {"alias": "A"}})
        return ev.is_set()

    assert asyncio.run(run()) is True
    ll._handle_npc_chat.assert_awaited_once_with("A", "/npc Bob: hello")
    cl.playback.stop_playback.assert_awaited_once()  # the NPC answers now, not after the narration
    ll._run_turn.assert_not_awaited()


def test_handle_message_failure_tells_the_table(monkeypatch):
    monkeypatch.setattr(cl.playback, "stop_playback", AsyncMock())
    ll = _wired(make())
    ll._run_turn = AsyncMock(side_effect=RuntimeError("boom"))
    asyncio.run(ll.handle_message({"content": "hi", "speaker": {"alias": "A"}}))
    assert any("collect their thoughts" in t for t in said(ll))


def test_simultaneous_players_are_merged_into_one_table_turn(monkeypatch):
    monkeypatch.setattr(cl.playback, "stop_playback", AsyncMock())
    monkeypatch.setattr(settings, "input_batch_debounce_seconds", 0.02)
    ll = _wired(make())

    async def run():
        await ll.handle_message({"content": "I attack", "speaker": {"alias": "A"}})   # solo: immediate
        await ll.handle_message({"content": "I hide", "speaker": {"alias": "B"}})
        await ll.handle_message({"content": "I run", "speaker": {"alias": "A"}})
        await ll._input_batch_task
        ll._cancel_idle_timer()

    asyncio.run(run())
    calls = [c.args for c in ll._run_turn.await_args_list]
    assert calls[0] == ("I attack", "A")
    assert calls[1] == ("B: I hide\nA: I run", "Table")
    assert len(calls) == 2


def test_flush_input_batch_single_message_keeps_speaker_and_cancel_drops_nothing():
    ll = _wired(make())
    ll._pending_batch_inputs = [("A", "only", {})]

    async def run():
        await ll._flush_input_batch(0)
        ll._cancel_idle_timer()

    asyncio.run(run())
    ll._run_turn.assert_awaited_once_with("only", "A")

    ll = _wired(make())
    ll._pending_batch_inputs = [("A", "keep me", {})]

    async def cancelled():
        t = asyncio.create_task(ll._flush_input_batch(5))
        await asyncio.sleep(0)
        t.cancel()
        await t

    asyncio.run(cancelled())
    assert ll._pending_batch_inputs == [("A", "keep me", {})]      # a cancelled flush must not pop
    ll._run_turn.assert_not_awaited()


def test_track_active_speaker_drops_speakers_outside_the_window():
    ll = make()
    ll._recent_speakers = {"old": time.time() - 601, "recent": time.time() - 5}
    assert ll._track_active_speaker("new") == 2
    assert "old" not in ll._recent_speakers


def test_run_turn_routes_to_combat_or_normal_and_cancels_compaction(monkeypatch):
    loop = MagicMock()
    loop.is_running = True
    ll = make(combat_loop=loop)
    ll._turn_context = AsyncMock(return_value="CTX")
    ll._process_combat_input = AsyncMock()
    ll._process_normal_input = AsyncMock()
    compaction = MagicMock()
    compaction.done.return_value = False
    ll._compaction = compaction
    monkeypatch.setattr(settings, "llm_concurrent_requests", False)

    ll.state_tracker.state.mode = "combat"
    asyncio.run(ll._run_turn("hit it", "A", owner=False))
    ll._process_combat_input.assert_awaited_once_with("hit it", "A", "SNAP", "CTX", owner=False)
    ll._process_normal_input.assert_not_awaited()
    compaction.cancel.assert_called_once()

    ll.state_tracker.state.mode = "explore"
    asyncio.run(ll._run_turn("look", "A"))
    ll._process_normal_input.assert_awaited_once_with("look", "A", "SNAP", "CTX")


# ----------------------------------------------------- streaming pipeline

def _stream(tokens):
    async def gen(**kwargs):
        for t in tokens:
            yield t
    return gen


def _ruling(action, approved=True, reason=""):
    return SimpleNamespace(action=action, approved=approved, reason=reason)


def _pipeline(tokens, rule=None):
    ll = make()
    ll.llm.generate_stream = _stream(tokens)
    ll.llm._extract_json = None
    ll._referee = MagicMock()

    async def adjudicate(actions):
        return [(rule or (lambda a: _ruling(a)))(a) for a in actions]

    ll._referee.adjudicate_batch = adjudicate
    ll.dispatcher.execute_batch = AsyncMock(side_effect=lambda acts: [{"type": a["type"], "success": True} for a in acts])
    ll._notify_llm_of_failures = AsyncMock(return_value=[])
    ll._place_referenced_combatants = AsyncMock()
    ll._handle_generated_npcs = AsyncMock()
    ll._update_immersion_state = AsyncMock()
    ll._record_action_resolved_events = AsyncMock()
    return ll


JSON = '{"actions": [{"type": "narrate", "text": "Hello"}, {"type": "update_hp", "amount": 3}]}'


def test_stream_dispatches_narration_once_then_mechanical_with_player_provenance():
    ll = _pipeline([JSON[:20], JSON[20:60], JSON[60:]])
    actions, results = asyncio.run(ll._process_player_input("go", "Aria", "S", "C"))
    assert [a["type"] for a in actions] == ["narrate", "update_hp"]
    assert all(a["source"] == "player_turn" for a in actions)
    sent = [c.args[0] for c in ll.dispatcher.execute_batch.await_args_list]
    assert [[a["type"] for a in b] for b in sent] == [["narrate"], ["update_hp"]]   # narrate not replayed
    assert len(results) == 2
    assert ll._last_stream_metrics["first_narration_s"] is not None
    ll._place_referenced_combatants.assert_awaited_once()
    ll._record_action_resolved_events.assert_awaited_once()


def test_stream_prose_only_reply_is_narrated_via_the_defensive_pass():
    ll = _pipeline(["The wind ", "howls."])
    actions, _ = asyncio.run(ll._process_player_input("go", "Aria", "S", "C"))
    assert actions == [{"type": "narrate", "text": "The wind howls.", "source": "player_turn"}]
    assert ll._last_stream_metrics["tokens"] == 2


def test_stream_referee_rejection_becomes_error_result_and_is_not_dispatched():
    def rule(a):
        return _ruling(a, approved=a["type"] != "update_hp", reason="not allowed")

    ll = _pipeline([JSON], rule=rule)
    actions, results = asyncio.run(ll._process_player_input("go", "Aria", "S", "C"))
    assert [a["type"] for a in actions] == ["narrate"]
    assert {"type": "update_hp", "error": "not allowed", "success": False} in results
    assert ll.dispatcher.execute_batch.await_count == 1
    ll._notify_llm_of_failures.assert_awaited_once()
    assert ll._notify_llm_of_failures.await_args.kwargs == {}


def test_stream_rejected_narration_is_not_delivered():
    ll = _pipeline(['{"actions":[{"type":"narrate","text":"Nope"}]}'],
                   rule=lambda a: _ruling(a, approved=False))
    actions, results = asyncio.run(ll._process_player_input("go", "Aria", "S", "C"))
    assert actions == []
    assert results[0]["error"] == "Action rejected by referee"
    ll.dispatcher.execute_batch.assert_not_awaited()


def test_stream_advances_combat_turn_only_when_asked():
    loop = MagicMock()
    loop.is_running = True
    ll = _pipeline([JSON])
    ll._combat_loop = loop
    asyncio.run(ll._process_player_input("go", "A", "S", "C", advance_turn=True))
    loop.advance_pc_turn.assert_called_once()
    loop.advance_pc_turn.reset_mock()
    asyncio.run(ll._process_player_input("go", "A", "S", "C", advance_turn=False))
    loop.advance_pc_turn.assert_not_called()


def test_stream_budget_exhaustion_is_silent_but_other_errors_are_announced():
    ll = _pipeline([JSON])

    async def exhausted(**kw):
        raise TokenBudgetExceeded("session", 10, 5, 12)
        yield  # pragma: no cover

    ll.llm.generate_stream = exhausted
    assert asyncio.run(ll._process_player_input("go", "A", "S", "C")) == ([], [])
    ll.narrative_sink.narration.assert_not_awaited()

    async def broken(**kw):
        raise RuntimeError("net")
        yield  # pragma: no cover

    ll.llm.generate_stream = broken
    assert asyncio.run(ll._process_player_input("go", "A", "S", "C")) == ([], [])
    assert any("scene holding its breath" in t for t in said(ll))

    ll.narrative_sink.narration = AsyncMock(side_effect=RuntimeError("sink down"))
    assert asyncio.run(ll._process_player_input("go", "A", "S", "C")) == ([], [])   # still no raise


# ------------------------------------------------- degraded + budget paths

def test_handle_budget_exhausted_outside_combat_enters_degraded_mode_and_announces():
    ll = make()
    asyncio.run(ll.handle_budget_exhausted(RuntimeError("cap")))
    assert ll._degraded_mode_active is True
    assert "budget is exhausted" in ll.foundry.chat_message.await_args.args[0]
    ll.foundry.chat_message = AsyncMock(side_effect=RuntimeError("relay"))
    asyncio.run(ll.handle_budget_exhausted(RuntimeError("cap")))       # announcement failure swallowed
    assert ll._degraded_mode_active is True


def test_handle_budget_exhausted_in_combat_delegates_to_combat_loop():
    loop = MagicMock()
    loop.is_running = True
    loop.enter_degraded_mode = AsyncMock()
    ll = make(combat_loop=loop)
    err = RuntimeError("cap")
    asyncio.run(ll.handle_budget_exhausted(err))
    loop.enter_degraded_mode.assert_awaited_once_with(err)
    assert ll._degraded_mode_active is False


def test_budget_available_and_leave_degraded_mode():
    ll = make()
    assert asyncio.run(ll._is_budget_available()) is True            # no tracker -> never blocks
    ll._token_usage = MagicMock()
    ll._token_usage.budget_available = AsyncMock(return_value=False)
    assert asyncio.run(ll._is_budget_available()) is False
    ll._token_usage.budget_available.assert_awaited_once_with("sess-1")

    asyncio.run(ll._leave_degraded_mode())                           # not degraded: silent
    ll.foundry.chat_message.assert_not_awaited()
    ll._degraded_mode_active = True
    ll.foundry.chat_message = AsyncMock(side_effect=RuntimeError("x"))
    asyncio.run(ll._leave_degraded_mode())
    assert ll._degraded_mode_active is False                          # flag flips even if announce fails


def test_normal_input_degraded_echoes_escaped_without_llm_unless_budget_returns():
    ll = make()
    ll._degraded_mode_active = True
    ll._is_budget_available = AsyncMock(return_value=False)
    ll._process_player_input = AsyncMock()
    asyncio.run(ll._process_normal_input("<b>hit</b>", "Al<ice>", "S", "C"))
    ll._process_player_input.assert_not_awaited()
    assert said(ll) == ["*Al&lt;ice&gt;: &lt;b&gt;hit&lt;/b&gt;*"]

    ll._is_budget_available = AsyncMock(return_value=True)
    ll._leave_degraded_mode = AsyncMock(side_effect=lambda: setattr(ll, "_degraded_mode_active", False))
    ll._process_player_input = AsyncMock(return_value=([], []))
    ll._record_exchange = AsyncMock()
    asyncio.run(ll._process_normal_input("go", "A", "S", "C"))
    ll._process_player_input.assert_awaited_once()


def test_degraded_echo_failure_is_swallowed(caplog):
    ll = make()
    ll.narrative_sink.narration = AsyncMock(side_effect=RuntimeError("x"))
    with caplog.at_level("WARNING"):
        asyncio.run(ll._process_degraded_input("a", "b"))
    ll.narrative_sink.narration.assert_awaited_once_with("*b: a*", speaker="GM")
    assert "Could not echo player action: x" in caplog.text


def test_normal_input_records_reinforcement_flags_pacing_and_notifies():
    ll = make()
    ll._process_player_input = AsyncMock(return_value=([{"type": "narrate"}], [{"ok": 1}]))
    ll._record_exchange = AsyncMock()
    ll._reinforcement_mgr = MagicMock()
    ll._reinforcement_mgr.record_turn = AsyncMock()
    ll._on_results_callback = AsyncMock()
    ll._player_message_count = 10
    asyncio.run(ll._process_normal_input("go", "Aria", "S", "C"))
    ll._record_exchange.assert_awaited_once_with("go", [{"type": "narrate"}], speaker="Aria")
    ll._reinforcement_mgr.record_turn.assert_awaited_once_with("[Aria]: go", '[{"ok": 1}]')
    assert ll._pacing_due is True
    ll._on_results_callback.assert_awaited_once_with([{"ok": 1}])

    ll._pacing_due = False
    ll._player_message_count = 7
    asyncio.run(ll._process_normal_input("go", "Aria", "S", "C"))
    assert ll._pacing_due is False


def test_normal_input_error_falls_back_to_narration():
    ll = make()
    ll._process_player_input = AsyncMock(side_effect=RuntimeError("x"))
    asyncio.run(ll._process_normal_input("go", "A", "S", "C"))
    assert any("holding its breath" in t for t in said(ll))
    ll.narrative_sink.narration = AsyncMock(side_effect=RuntimeError("y"))
    asyncio.run(ll._process_normal_input("go", "A", "S", "C"))        # no raise


# ------------------------------------------------------- records / memory

def test_record_exchange_preserves_speakers_for_recap():
    ll = make()
    ll.db.save_conversation = AsyncMock()
    asyncio.run(ll._record_exchange("I cast light.", [], speaker="Orren"))
    batch = "Aria: I scout.\nOrren: I wait."
    asyncio.run(ll._record_exchange(batch, [], speaker="Table"))
    assert [call.args[-1] for call in ll.db.save_conversation.await_args_list] == [
        "Orren: I cast light.", batch,
    ]


def test_record_exchange_logs_turn_and_starts_compaction_once(monkeypatch):
    memory = MagicMock()
    memory.maybe_compact = MagicMock(return_value="coro")
    ll = make(campaign_memory=memory)
    ll.db.save_conversation = AsyncMock()
    spawned = []
    monkeypatch.setattr(cl, "spawn", lambda c: spawned.append(c) or MagicMock(done=lambda: False))
    asyncio.run(ll._record_exchange("hello", [{"type": "narrate"}]))
    saved = [c.args for c in ll.db.save_conversation.await_args_list]
    assert saved == [("sess-1", "Camp", "user", "hello"), ("sess-1", "Camp", "assistant", '{"type": "narrate"}')]
    assert spawned == ["coro"]
    asyncio.run(ll._record_exchange(None, []))                          # compaction still running
    assert spawned == ["coro"]

    ll.db.get_active_session_info = AsyncMock(return_value=None)
    ll.db.save_conversation.reset_mock()
    asyncio.run(ll._record_exchange("x", []))
    ll.db.save_conversation.assert_not_awaited()


def test_memory_context_and_restore_history():
    ll = make()
    assert asyncio.run(ll._memory_context("q")) == ""
    assert asyncio.run(ll._restore_history()) is None

    memory = MagicMock()
    memory.context_block = AsyncMock(return_value="BLOCK")
    memory.recent_messages = AsyncMock(return_value=[{"role": "user", "content": "x"}])
    ll = make(campaign_memory=memory)
    ll.llm.restore_history = AsyncMock()
    ll.state_tracker.state.current_scene = "Hall"
    assert asyncio.run(ll._memory_context("q")) == "BLOCK"
    memory.context_block.assert_awaited_once_with("Camp", "sess-1", "q\nHall")
    asyncio.run(ll._restore_history())
    ll.llm.restore_history.assert_awaited_once_with([{"role": "user", "content": "x"}])

    memory.context_block = AsyncMock(side_effect=RuntimeError("x"))
    memory.recent_messages = AsyncMock(side_effect=RuntimeError("x"))
    assert asyncio.run(ll._memory_context("q")) == ""
    asyncio.run(ll._restore_history())                                  # swallowed
    ll.db.get_active_session_info = AsyncMock(return_value=None)
    assert asyncio.run(ll._memory_context("q")) == ""


# ------------------------------------------------------------ combat input

def test_owns_current_turn():
    loop = SimpleNamespace(awaiting_pc={"name": "Aria"})
    ll = make(combat_loop=loop)
    ll.state_tracker.state.player_actors = {"Aria": "u1"}
    assert ll._owns_current_turn({"author": {"id": "u1"}}) is True
    assert ll._owns_current_turn({"author": {"id": "u2"}}) is False
    assert ll._owns_current_turn({"author": "u1"}) is True
    assert ll._owns_current_turn({}) is False           # unknown author cannot advance a PC turn
    loop.awaiting_pc = None
    assert ll._owns_current_turn({"author": {"id": "u1"}}) is False   # NPC turn: nobody owns it
    ll._combat_loop = None
    assert ll._owns_current_turn({}) is False


def test_schedule_turn_end_only_advances_the_turn_it_was_scheduled_for():
    loop = MagicMock()
    loop.is_running = True
    loop.turn_key = "t1"
    ll = make(combat_loop=loop)

    async def run():
        ll._schedule_turn_end(0)
        await ll._turn_end_task
        first = loop.advance_pc_turn.call_count
        ll._schedule_turn_end(0.01)
        loop.turn_key = "t2"                              # turn moved on before the timer fired
        await ll._turn_end_task
        second = loop.advance_pc_turn.call_count
        ll._schedule_turn_end(5)
        ll._cancel_turn_end()
        return first, second, ll._turn_end_task

    assert asyncio.run(run()) == (1, 1, None)
    loop.is_running = False
    ll._schedule_turn_end(0)
    assert ll._turn_end_task is None


def _combat(quiet, owner=True, content="I swing", **kw):
    loop = MagicMock()
    loop.is_running = True
    loop.reaction_declared = False
    loop.reaction_window_open = False
    ll = make(combat_loop=loop)
    ll.state_tracker.state.mode = "combat"
    ll._process_player_input = AsyncMock(return_value=([], []))
    ll._record_exchange = AsyncMock()
    ll._schedule_turn_end = MagicMock()
    return ll, loop


def test_out_of_turn_done_is_ignored_but_reaction_window_input_is_processed():
    ll, loop = _combat(8.0)
    asyncio.run(ll._process_combat_input("Done", "Biti", "S", "C", owner=False))
    ll._process_player_input.assert_not_awaited()
    ll._record_exchange.assert_not_awaited()

    loop.reaction_window_open = True
    asyncio.run(ll._process_combat_input("Done.", "Biti", "S", "C", owner=False))
    ll._process_player_input.assert_not_awaited()
    asyncio.run(ll._process_combat_input("I use my reaction", "Biti", "S", "C", owner=False))
    ll._process_player_input.assert_awaited_once()
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is False


def test_player_scene_changes_are_blocked_during_combat():
    ll, loop = _combat(8.0)
    actions = [
        {"type": "switch_scene", "scene_name": "Map 2.2"},
        {"type": "setup_scene", "scene_name": "Map 2.2"},
        {"type": "generate_map"},
        {"type": "generate_map", "switch_to_scene": False},
        {"type": "roll", "speaker": "Grazen"},
    ]
    assert ll._without_combat_scene_changes(actions) == actions[3:]

    loop.is_running = False
    assert ll._without_combat_scene_changes(actions) == actions


def test_combat_input_end_turn_phrase_advances_and_plain_message_schedules_quiet_timer(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    asyncio.run(ll._process_combat_input("I'm done.", "A", "S", "C"))
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is True
    ll._schedule_turn_end.assert_not_called()

    asyncio.run(ll._process_combat_input("I swing my axe", "A", "S", "C"))
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is False
    ll._schedule_turn_end.assert_called_once_with(8.0)

    ll._schedule_turn_end.reset_mock()
    asyncio.run(ll._process_combat_input("Can I reach him?", "A", "S", "C"))      # question: stay open
    ll._schedule_turn_end.assert_not_called()

    asyncio.run(ll._process_combat_input("a reaction", "B", "S", "C", owner=False))
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is False
    ll._schedule_turn_end.assert_not_called()


def test_combat_input_quiet_zero_ends_turn_immediately(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 0)
    ll, loop = _combat(0)
    asyncio.run(ll._process_combat_input("I swing", "A", "S", "C"))
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is True


def test_combat_input_failure_waves_action_through_and_signals_reaction_done():
    ll, loop = _combat(8.0)
    ll._process_player_input = AsyncMock(side_effect=RuntimeError("x"))
    loop.reaction_declared = True
    asyncio.run(ll._process_combat_input("go", "A", "S", "C"))
    assert any("waves the action through" in t for t in said(ll))
    loop.advance_pc_turn.assert_called_once()          # no deadlock
    loop.reaction_processed.set.assert_called_once()

    ll, loop = _combat(8.0)
    ll._process_player_input = AsyncMock(side_effect=RuntimeError("x"))
    asyncio.run(ll._process_combat_input("go", "B", "S", "C", owner=False))
    loop.advance_pc_turn.assert_not_called()           # a non-owner's failure never skips the owner's turn


def test_combat_input_notifies_results_callback():
    ll, loop = _combat(8.0)
    ll._on_results_callback = AsyncMock()
    ll._process_player_input = AsyncMock(return_value=([], [{"r": 1}]))
    asyncio.run(ll._process_combat_input("go", "A", "S", "C"))
    ll._on_results_callback.assert_awaited_once_with([{"r": 1}])


@pytest.mark.asyncio
async def test_pause_prevents_late_opening_and_batch_after_resume(monkeypatch):
    ll = _wired(make())
    monkeypatch.setattr(cl.playback, "stop_playback", AsyncMock())
    started = asyncio.Event()
    release = asyncio.Event()
    dispatched = []

    async def opening(reason):
        started.set()
        await release.wait()
        dispatched.append(reason)

    ll._run_proactive_action = opening
    task = asyncio.create_task(ll._process_proactive_action("session_start"))
    await started.wait()
    ll._pending_batch_inputs = [("A", "one", {}), ("B", "two", {})]
    batch = asyncio.create_task(ll._flush_input_batch(0))
    await asyncio.sleep(0)
    await ll.pause()
    await ll.resume()
    release.set()
    await asyncio.gather(task, batch)
    assert not dispatched
    ll._run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_table_batch_cannot_end_new_combat_turn():
    ll = _wired(make())
    ll._pending_batch_inputs = [("A", "one", {"author": "1"}), ("B", "done", {"author": "2"})]
    ll._combat_loop = SimpleNamespace(is_running=True, awaiting_pc={"name": "A"})
    ll.state_tracker.state.mode = "combat"
    ll.state_tracker.state.player_actors = {"A": "1"}
    await ll._flush_input_batch(0)
    ll._run_turn.assert_awaited_once_with("A: one\nB: done", "Table", owner=False)
    ll._cancel_idle_timer()


def test_roll_request_keeps_combat_turn_open_until_player_rolls(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, _ = _combat(8.0)
    prompt = {"type": "narrate", "text": "The bandit is a clear target. Roll your own attack."}
    ll._process_player_input.return_value = ([prompt], [{"type": "narrate", "success": True}])

    asyncio.run(ll._process_combat_input(
        "I fire my hand crossbow at the Bandit. I will roll my own attack.", "Biti", "S", "C"
    ))

    ll._schedule_turn_end.assert_not_called()

    prompt["text"] = "That bolt finds its mark. Roll your damage."
    asyncio.run(ll._process_combat_input("Biti rolled 21 for 1d20 + 4.", "Biti", "S", "C"))
    ll._schedule_turn_end.assert_not_called()

    ll._process_player_input.return_value = (
        [{"type": "narrate", "text": "Your bolt strikes the bandit."}], [{"type": "attack", "success": True}]
    )
    asyncio.run(ll._process_combat_input("Biti rolled 6 for 1d6 + 2.", "Biti", "S", "C"))
    ll._schedule_turn_end.assert_called_once_with(8.0)


def test_deferred_player_check_keeps_turn_open_but_explicit_end_turn_advances(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    ll._process_player_input.return_value = (
        [], [{"type": "skill_check", "player_name": "Biti", "deferred_to_player": True, "success": True}]
    )

    asyncio.run(ll._process_combat_input("I search the rubble.", "Biti", "S", "C"))
    ll._schedule_turn_end.assert_not_called()

    asyncio.run(ll._process_combat_input("End turn.", "Biti", "S", "C"))
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is True
    ll._schedule_turn_end.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("roll_prompt", ["Give me a Dexterity check", "Go ahead and roll", "Roll with advantage",
                                     "Roll 1d20+4", "Roll your attack"])
async def test_roll_hold_survives_chatter_then_resumes_after_result(monkeypatch, roll_prompt):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 0.01)
    ll, loop = _combat(0.01)
    del ll._schedule_turn_end
    loop.turn_key = (1, 0)
    loop.awaiting_pc = {"name": "Biti"}
    ll._process_player_input.return_value = ([{"type": "prompt_player", "question": roll_prompt}], [{"type": "prompt_player", "success": True}])
    await ll._process_combat_input("I strike", "Biti", "S", "C")
    ll._process_player_input.return_value = ([], [])
    await ll._process_combat_input("one sec", "Biti", "S", "C")
    await asyncio.sleep(0.04)
    loop.advance_pc_turn.assert_not_called()
    ll._process_player_input.return_value = (
        [{"type": "narrate", "text": "With a roll of 21, your attack hits. That roll is a hit."}],
        [{"deferred_players": ["Grazen"]}])
    await ll._process_combat_input("Biti rolled 21 for 1d20 + 4.", "Biti", "S", "C")
    await asyncio.sleep(0.04)
    loop.advance_pc_turn.assert_called_once()


def test_only_current_characters_roll_requests_hold_the_turn():
    assert cl._awaiting_player_roll([], [{"deferred_players": ["Biti"]}], "Biti", "s")
    assert not cl._awaiting_player_roll(
        [None, {"type": "prompt_player", "player_id": "c", "question": "Roll your save"},
         {"type": "speak", "text": "The bandits make a desperate attack."}],
        [None, {"type": "prompt_player", "success": True}, {"success": False, "deferred_to_player": True},
         {"deferred_to_player": True, "player_name": "Grazen"}], "Biti", "s")


@pytest.mark.asyncio
async def test_unanswered_request_does_not_hold_next_turn(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    loop.turn_key = (1, 0)
    ll.state_tracker.state.player_actors = {"Biti": "s"}
    ll._process_player_input.return_value = ([{"type": "speak", "text": "Roll your attack."}], [])
    await ll._process_combat_input("I shoot", "Biti", "S", "C")
    ll._schedule_turn_end.assert_not_called()
    loop.turn_key = (2, 0)
    ll._process_player_input.return_value = ([], [])
    await ll._process_combat_input("I wait", "Biti", "S", "C")
    ll._schedule_turn_end.assert_called_once_with(8.0)


@pytest.mark.parametrize("answer", ["20 (requested check: dexterity)", "nat 20 (a die result for the attack)",
                                    "I got a 14 (requested check: perception)", "21 to hit", "8 slashing damage", "14 for damage", "17 total", "dirty 20", "22 to hit, 8 damage"])
@pytest.mark.asyncio
async def test_typed_roll_result_releases_hold(answer, monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, _ = _combat(8.0)
    ll._pending_roll_turn = ll._turn_identity()
    await ll._process_combat_input(answer, "Biti", "S", "C")
    ll._schedule_turn_end.assert_called_once_with(8.0)


@pytest.mark.parametrize("text,expected", [
    ("Now roll damage.", True), ("Then make an attack roll.", True), ("Hit! Now roll your damage.", True),
    ("You'll need to roll a Dexterity save.", True), ("You must make a Wisdom save.", True),
    ("The beast lunges\nRoll a Dexterity save.", True), ("(Roll a d20)", True),
    ("You dive, roll to your feet, and come up swinging.", False), ("The barrels break free, roll down the deck.", False),
    ("You duck, make a quick attack and retreat.", False), ("Grazen, please roll a Dexterity save.", False),
    ("Okay, Grazen, roll a save.", False), ("Aldric, roll a save.", False), ("Grazen and Aldric, roll saves.", False),
    ("Grazen, roll a Dexterity save.", False), ("Grazen, make a Wisdom saving throw.", False),
    ("The goblins must make a Wisdom save", False), ("The barrels roll the length of the deck.", False),
    ("You make your save and stand firm.", False), ("You don't need to roll for that.", False),
    ("Biti, roll Stealth.", True), ("Give me a damage roll", True), ("Make a melee attack.", True)])
def test_addressed_roll_requests(text, expected):
    assert cl._awaiting_player_roll([{"type": "narrate", "text": text}],
                                    [{"deferred_to_player": True, "speaker": "Grazen"}],
                                    "Biti", "s", ["Biti", "Grazen", "Sir Aldric"]) is expected


@pytest.mark.asyncio
async def test_failed_whisper_does_not_hold_initiative(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, _ = _combat(8.0)
    prompt = {"type": "prompt_player", "player_id": "s", "question": "Roll your attack."}
    failed = {"type": "prompt_player", "player_id": "s", "success": False, "error": "whisper failed"}
    ll._process_player_input.return_value = ([prompt], [{"type": "narrate", "success": True}, failed])
    await ll._process_combat_input("I shoot", "Biti", "S", "C")
    ll._schedule_turn_end.assert_called_once_with(8.0)
    assert ll._pending_roll_turn is None
    assert cl._awaiting_player_roll([prompt, prompt], [failed, dict(failed, success=True)], "Biti", "s")


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient,question,hold", [
    ("s", "Roll your attack.", True), ("c", "Roll your attack.", False),
    ("s", "Which door?", False), ("s", None, False)])
async def test_retry_whisper_uses_delivered_question_and_recipient(monkeypatch, recipient, question, hold):
    import json

    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    loop.awaiting_pc = {"name": "Biti"}
    ll.state_tracker.state.player_actors = {"Biti": "s", "Grazen": "c"}
    prompt = {"type": "prompt_player", "player_id": "Biti", "question": "Roll your attack."}
    failed = {"type": "prompt_player", "success": False, "error": "invalid user"}
    params = json.dumps({"player_id": recipient, "question": question}) if question else "truncated…"
    retry = {"type": "prompt_player", "player_id": recipient, "success": True, "_audit": {"params": params}}
    ll._process_player_input.return_value = ([prompt], [failed, retry])
    await ll._process_combat_input("I shoot", "Biti", "S", "C")
    assert (ll._pending_roll_turn == ll._turn_identity()) is hold
    assert ll._schedule_turn_end.called is not hold


@pytest.mark.asyncio
@pytest.mark.parametrize("text,failed,held", [
    ("The staff catches the bandit square in the ribs.", False, True),
    ("Your staff misses.", False, False),
    ("The bolt went wide.", False, False),
    ("The bolt strikes; the door flies wide.", False, True),
    ("The bolt flies wide, skips off the stone wall behind the bandit.", False, False),
    ("The staff hits.", True, False),
    ("Roll damage now.", False, True),
])
async def test_requested_attack_needs_damage_or_explicit_miss(text, failed, held, monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    loop.awaiting_pc = {"name": "Grazen"}
    ll.state_tracker.state.player_actors = {"Grazen": "chris"}
    ll._pending_roll_turn = ll._turn_identity()
    ll.foundry.chat_message.return_value = {"success": not failed}
    ll._process_player_input.return_value = ([{"type": "narrate", "text": text}], [])
    await ll._process_combat_input(
        "Player A rolled 21 for 1d20 + 4 (requested check: roll your attack with the quarterstaff. On a hit, roll damage too.)",
        "Player A", "S", "C")
    assert (ll._pending_roll_turn == ll._turn_identity()) is held
    assert ll._schedule_turn_end.called is not held
    if failed or (held and text != "Roll damage now."):
        assert ll.foundry.chat_message.await_args.kwargs["whisper"] == ["chris"]
    else:
        ll.foundry.chat_message.assert_not_awaited()
    if held and text.startswith("The staff"):
        assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
        ll._process_player_input.return_value = ([], [{"type": "update_hp", "success": True}])
        rolled = ll._describe_rolls({"user": "chris", "rolls": [{"total": 6, "formula": "1d6"}]}, "Player A")
        await ll._process_combat_input(rolled, "Player A", "S", "C")
        assert "damage for the previous hit" in ll._process_player_input.await_args.args[0]
        assert "update_hp" in ll._process_player_input.await_args.args[3]
        assert ll._pending_damage_turn is None
        assert "chris" not in ll._pending_checks
        ll._schedule_turn_end.assert_called_once_with(8.0)


BITI_SHOT = "I fire my hand crossbow at the Bandit. I will roll my own attack."


@pytest.mark.asyncio
async def test_declared_roll_holds_turn_without_a_prompt_until_resolved(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 0.01)
    ll, loop = _combat(0.01)
    del ll._schedule_turn_end
    loop.turn_key = (1, 0)
    loop.awaiting_pc = {"name": "Biti"}
    ll._process_player_input.return_value = (
        [{"type": "narrate", "text": "The bandit is right there in the archway, off balance and close — "
                                     "an easy line for a bolt."}], [{"type": "narrate", "success": True}])
    await ll._process_combat_input(BITI_SHOT, "Sara", "S", "C")
    await ll._process_combat_input("one sec", "Sara", "S", "C")
    await asyncio.sleep(0.04)
    loop.advance_pc_turn.assert_not_called()

    ll._process_player_input.return_value = ([{"type": "narrate", "text": "The bolt goes wide."}], [])
    await ll._process_combat_input("Biti rolled 9 for 1d20 + 4.", "Biti", "S", "C")
    await asyncio.sleep(0.04)
    loop.advance_pc_turn.assert_called_once()


@pytest.mark.asyncio
async def test_declared_roll_respects_ownership_done_and_gm_rolls(monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8.0)
    ll, loop = _combat(8.0)
    loop.awaiting_pc = {"name": "Biti"}
    await ll._process_combat_input(BITI_SHOT, "Grazen", "S", "C", owner=False)
    assert ll._pending_roll_turn is None

    await ll._process_combat_input(BITI_SHOT, "Biti", "S", "C")
    assert ll._pending_roll_turn == ll._turn_identity()
    await ll._process_combat_input("I'll roll my attack next time. Done.", "Biti", "S", "C")
    assert ll._process_player_input.await_args.kwargs["advance_turn"] is True
    assert ll._pending_roll_turn is None
    ll._schedule_turn_end.assert_not_called()

    ll._process_player_input.return_value = ([], [{"type": "attack_with_item", "success": True, "hit": True}])
    await ll._process_combat_input(BITI_SHOT, "Biti", "S", "C")
    assert ll._pending_roll_turn is None
    ll._schedule_turn_end.assert_called_once_with(8.0)


@pytest.mark.parametrize("text,expected", [
    (BITI_SHOT, True), ("I\u2019ll roll.", True), ("I'm rolling to hit", True), ("I'm going to roll my own attack", True),
    ("I'll roll it myself.", True), ("I'll roll for damage", True), ("Let me roll my attack", True),
    ("I shoot the bandit and roll my attack", True), ("I'll make my own attack roll", True),
    ("I'd like to roll my hand crossbow attack", True), ("I move 30 feet and I'll roll 1d20+4", True),
    ("I'll roll my own attack. Is he in range?", True), ("I will roll with advantage", True),
    ("I will roll a Stealth check", True),
    ("I shoot", False), ("Can I roll my attack?", False), ("I won't roll my attack", False),
    ("I will not roll.", False), ("You roll my attack", False), ("I want you to aim and roll my attack", False),
    ("I roll under the table", False), ("I roll to my feet and attack", False), ("I roll into an attack", False),
    ("I roll my shoulders and attack", False), ("I roll the barrel down the stairs", False),
    ("I attack his roll of parchment", False), ('I shout "I will roll my own attack"', False),
    ("I roll my attack: 18", False), ("I roll damage: 8 damage", False), ("I roll my attack and got a 21", False), ("I roll 1d20+4 = 18", False),
    ("Biti rolled 21 for Hand Crossbow attack.", False)])
def test_player_roll_intent(text, expected):
    assert cl._intends_to_roll(text) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("declaration", [BITI_SHOT, "I swing my staff at the bandit. I'll roll it myself.",
    "I shoot the bandit. I'll roll.", "I swing at the bandit and roll 1d20+4"])
async def test_unprompted_attack_answer_still_requests_damage(monkeypatch, declaration):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8)
    ll, loop = _combat(8)
    loop.awaiting_pc = {"name": "Biti"}
    ll.state_tracker.state.player_actors = {"Biti": "sara"}
    await ll._process_combat_input(declaration, "Sara", "S", "C")
    ll._process_player_input.return_value = ([{"type": "narrate", "text": "Your bolt strikes."}], [])
    await ll._process_combat_input("Biti rolled 19 for 1d20 + 4.", "Biti", "S", "C")
    assert ll.foundry.chat_message.await_args.kwargs["whisper"] == ["sara"]
    ll._schedule_turn_end.assert_not_called()
    assert ll._pending_attack_turn is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["Done", "6", "Grazen rolled 6 for 1d6."])
async def test_pending_damage_does_not_leak_to_next_turn(reply, monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8)
    ll, loop = _combat(8)
    loop.awaiting_pc = {"name": "Grazen"}
    ll.state_tracker.state.player_actors = {"Grazen": "chris"}
    ll._pending_roll_turn = ll._turn_identity()
    ll._pending_damage_turn = (ll._turn_identity(), "chris")
    await ll._process_combat_input(reply, "Grazen", "S", "C")
    assert ll._pending_damage_turn is None
    if reply != "Done":
        ll.narrative_sink.narration.assert_awaited_once()
        ll._schedule_turn_end.assert_not_called()
    loop.turn_key = (3, 2)
    text = ll._describe_rolls({"user": "chris", "rolls": [{"total": 18, "formula": "1d20 + 4"}]}, "Grazen")
    assert "damage" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("done", [True, False])
@pytest.mark.parametrize("question", ["Hit! Roll damage.", "Your attack roll hits! Roll damage.",
    "18 to hit beats AC 12. Roll 1d6 for damage.", "You hit! Roll your attack damage.",
    "Roll for damage against the Bandit; no save needed."])
async def test_model_damage_whisper_is_not_a_pending_d20(done, question, monkeypatch):
    monkeypatch.setattr(settings, "combat_pc_turn_quiet_seconds", 8)
    ll, loop = _combat(8)
    loop.awaiting_pc = {"name": "Grazen"}
    ll.state_tracker.state.player_actors = {"Grazen": "chris"}
    ll._pending_roll_turn = ll._turn_identity()
    ll._remember_check({"type": "prompt_player", "player_id": "chris", "success": True,
                        "_audit": {"params": cl.json.dumps({"question": question})}})
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
    reply = "Done" if done else ll._describe_rolls(
        {"user": "chris", "rolls": [{"formula": "1d6", "total": 6}]}, "Grazen")
    await ll._process_combat_input(reply, "Grazen", "S", "C")
    if not done:
        assert "update_hp" in ll._process_player_input.await_args.args[3]
        ll.narrative_sink.narration.assert_awaited_once()
    assert ll._pending_damage_turn is None
    loop.turn_key = (4, 1)
    attack = ll._describe_rolls({"user": "chris", "rolls": [{"formula": "1d20 + 4", "total": 18}]}, "Grazen")
    assert "damage" not in attack


@pytest.mark.parametrize("kind", ["saving_throw", "death_save"])
def test_completed_engine_saves_release_initiative(kind):
    assert cl._rolled_for_player([{"type": kind, "success": True}], "Grazen")
    assert not cl._rolled_for_player([{"type": kind, "success": True, "deferred_to_player": True}], "Grazen")


@pytest.mark.asyncio
async def test_narrated_damage_formula_holds_for_damage():
    ll, loop = _combat(8)
    loop.awaiting_pc = {"name": "Grazen"}
    ll.state_tracker.state.player_actors = {"Grazen": "chris"}
    ll._pending_roll_turn = ll._turn_identity()
    ll._process_player_input.return_value = ([{"type": "narrate", "text": "Hit! Roll 1d6 damage."}], [])
    await ll._process_combat_input("21 (requested check: roll your attack)", "Grazen", "S", "C")
    assert ll._pending_damage_turn == (ll._turn_identity(), "chris")
    assert not cl._requests_damage("Roll your attack. On a hit, roll damage.")


@pytest.mark.parametrize("prompt", [
    "Roll your hand crossbow attack, then roll damage.",
    "Roll your **attack**. On a hit roll damage.",
    "Make a melee attack roll and roll 1d6 damage.",
])
def test_combined_attack_prompt_is_not_damage_only(prompt):
    assert not cl._requests_damage(prompt)


@pytest.mark.asyncio
async def test_combat_result_echo_cannot_interrupt_the_next_player(monkeypatch):
    listener = make()
    listener._running = True
    listener._run_turn = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(cl.playback, "stop_playback", stop)
    message = {"speaker": {"alias": "Bandit"}, "content": "Bandit attacks with Scimitar: Hit!",
               "flags": {"world": {"aigmCombatResult": True}}}
    await listener.handle_message(message)
    stop.assert_not_awaited()
    listener._run_turn.assert_not_awaited()
    assert await listener._is_player_message({**message, "flags": {"dnd5e": {"roll": {"type": "attack"}}}})
