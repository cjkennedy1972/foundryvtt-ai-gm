"""State isolation, missing records and degraded Foundry responses."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from actions import executors as actions, stage_actions
from api.routes.session import get_state
from combat.loop import CombatLoop
from context import canon, loader
from llm.manager import LLMManager
from npc.registry import NPCRegistry
from utils.chat_html import sanitize_chat_html
from world.settlement import Building, Settlement, SettlementNPC


def test_reregister_keeps_history_and_updates_known_fields(caplog):
    registry = NPCRegistry()
    npc = registry.register_npc("m", "Mara", "smith", level=2)
    npc.notes = ["oldest", "one", "two", "three"]
    npc.personality = {"traits": []}
    registry.add_relationship("m", "j", "Jory", "friend", strength=0.3)
    assert registry.update_relationship("m", "j", 0.1)
    updated = registry.register_npc(
        "m", "Mara Stone", "smith", appearance="tall", disposition=0.7
    )
    assert "collision" in caplog.text
    assert (
        updated is npc
        and npc.level == 2
        and npc.appearance == "tall"
        and npc.disposition == 0.7
    )
    summary = registry.get_npc_context("m")
    assert "oldest" not in summary and "Note: one" in summary
    assert "Personality:" not in summary and "Relationships:" not in summary
    npc.personality = ["incomplete"]
    assert "Personality:" not in registry.get_npc_context("m")
    registry.register_npc("s", "Mara North", "sailor")
    assert registry.find_npc_by_name_fuzzy("Mara")[0] == "m"


def test_missing_residents_and_off_duty_schedules():
    town = Settlement("t", "Port", "South", 100, "harbor")
    inn = Building("i", "Anchor", "inn")
    assert len({inn, inn}) == 1
    town.npcs["n"] = SettlementNPC("n", "Nell", "cook", "i", "kind")
    assert town.npc_building("n") == "i"
    assert town.npc_building("x") is None and town.describe_npc_brief("x") == ""
    assert town.query_location_at_time("night") == {}


@pytest.mark.asyncio
async def test_stale_canon_decisions_do_not_mutate_vault():
    assert canon.parse_canon_proposals('{"proposals":[null,7]}') == []
    db = AsyncMock()
    db.get_canon_proposal.return_value = None
    for result in (
        await canon.approve_canon_proposal_with_vault_write(db, None, 5, ""),
        await canon.reject_canon_proposal_safely(db, 5),
    ):
        assert result == (False, "Canon proposal not found.")
    db.approve_canon_proposal.assert_not_awaited()
    db.reject_canon_proposal.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_state_hides_campaign_after_disconnect():
    state = MagicMock(linked_campaign="Port")
    state.db.get_active_session_info = AsyncMock(return_value=None)
    state.foundry_client.is_connected = True
    assert (await get_state(state))["campaign"] == "Port"
    state.foundry_client.is_connected = False
    inactive = await get_state(state)
    assert inactive["campaign"] == "" and inactive["session_number"] == 0


def test_no_reinforcer_required_to_reload_or_parse_model_reply(caplog):
    llm = LLMManager.__new__(LLMManager)
    llm._reinforcer = None
    llm.set_current_scene("Port")
    llm._dynamic_world_context = "stale"
    llm.refresh_campaign_context()
    assert llm._current_scene == "Port" and llm._dynamic_world_context == ""
    assert llm._extract_json('reply {"ok":true} then {broken}') == '{"ok":true}'
    llm._log_unparseable_reply(None, None, 1)
    assert "could not describe" in caplog.text


def test_malformed_chat_drops_declarations_and_stray_closers():
    assert (
        sanitize_chat_html("<!DOCTYPE html><?test foo?><![CDATA[secret]]></b>safe</br>")
        == "safe"
    )


def test_npc_identifier_search_is_bounded():
    registry = MagicMock()
    registry.get_npc.return_value.npc_name = "other"
    assert loader._unique_npc_id(registry, "Nell") == "nell_999"
    assert registry.get_npc.call_count < 1000


def test_large_fight_preserves_acting_token_and_falls_back_to_flat_hp():
    loop = CombatLoop.__new__(CombatLoop)
    loop._pc_tokens = [dict(name="Scout", id="pc", data=None, hp=8)]
    loop._npc_tokens = [
        dict(id=str(i), name="Guard", data={"attributes": None}, hp=4)
        for i in range(12)
    ]
    lines = loop._build_combatant_list("11").splitlines()
    assert len(lines) == 10 and "HP 8" in lines[0]
    assert "token_id=11 HP 4" in lines[-1] and lines[-1].endswith("ACTING")
    assert "ACTING" not in loop._build_combatant_list("absent")


@pytest.mark.asyncio
async def test_scene_controls_do_not_claim_success_on_transport_errors():
    fc = AsyncMock()
    fc.execute_js.side_effect = [
        None,
        OSError("offline"),
        OSError("offline"),
        OSError("offline"),
    ]
    for msg in ("no answer", "offline"):
        result = await stage_actions.execute_show_image(
            src="maps/chart.webp", foundry=fc
        )
        assert not result["success"] and msg in result["error"]
    state = MagicMock()
    time = await actions.execute_set_time("night", state, fc)
    assert not time["world_time_advanced"] and time["scene_darkness"] is None
    state.effects_manager.AURA_TYPES = {"halo": None}
    effect = await actions.execute_apply_token_effect(
        "a", "aura", "halo", app_state=state, foundry=fc
    )
    assert not effect["rendered_in_foundry"] and "offline" in effect["error"]
    assert "error" in await actions.execute_update_vision("a", app_state=state)
    fc.canvas_create.return_value = {"error": "denied"}
    result = await actions.execute_place_sounds([{"x": 10, "y": 12}], foundry=fc)
    assert not result["success"] and result["count"] == 0


@pytest.mark.asyncio
async def test_scene_setup_respects_explicit_false_flags_and_token_clear():
    fc = AsyncMock()
    with patch.object(actions, "_write_scene", new_callable=AsyncMock) as write:
        await actions.execute_setup_scene(
            global_illumination=False,
            fog_exploration=False,
            tokenVision=False,
            clear_tokens=True,
            tokens=[{"name": "Scout"}],
            foundry=fc,
        )
    write.assert_awaited_once_with(
        fc, {"globalLight": False, "fogExploration": False, "tokenVision": False}
    )
    fc.clear_canvas_layer.assert_awaited_once_with("tokens")


@pytest.mark.asyncio
async def test_scene_admin_reports_review_groups_and_rejected_updates(monkeypatch):
    from api.routes import scene, setup

    monkeypatch.setattr(
        setup, "settings", SimpleNamespace(llm_api_key="", model="test")
    )
    status = await setup.setup_status()
    assert not status["complete"] and status["checks"] == dict(
        llm_api_key=False, model=True
    )
    with patch(
        "foundry.handouts.catalog",
        return_value=[dict(j="book", p="page", i=2, group="Review")],
    ):
        assert await scene.handout_ratings("test") == {"book/page/2": "Review"}
    fc = AsyncMock()
    fc.configure_scene.return_value = {"error": "private detail"}
    response = await scene.set_scene_background_endpoint(
        "Port", "port.webp", SimpleNamespace(foundry_client=fc)
    )
    assert response.status_code == 500 and b"private detail" not in response.body


@pytest.mark.asyncio
async def test_missing_llm_cannot_invent_module_synergies():
    from campaign.module_discovery import ModuleSynergyMapper

    mapper = ModuleSynergyMapper.__new__(ModuleSynergyMapper)
    for method in (
        mapper._map_encounter_synergies,
        mapper._map_npc_synergies,
        mapper._map_narrative_synergies,
    ):
        assert await method([{"name": "Guard"}], [], None) == []


@pytest.mark.asyncio
async def test_unknown_arrival_and_broken_wound_cue_do_not_stop_fight(caplog):
    loop = CombatLoop.__new__(CombatLoop)
    loop._arrivals = ["unknown"]
    loop._turn_order = ["a", "b"]
    loop._npc_tokens = [dict(id="a", hp=0), dict(id="b", hp=12)]
    loop._pc_tokens = [dict(id="p", hp=9)]
    loop._dead_pc_tokens = {}
    loop._defeated = {}
    loop._live_tokens = AsyncMock(
        return_value=[{"id": "unknown"}, *loop._npc_tokens, *loop._pc_tokens]
    )
    loop._choreographer = MagicMock(return_value=AsyncMock())
    loop._choreographer.return_value.observe_hp.side_effect = RuntimeError("offline")
    await loop._admit_arrivals()
    assert not loop._arrivals and "unknown" not in loop._turn_order
    assert not await loop._check_combat_end()
    assert [t["id"] for t in loop._npc_tokens] == ["b"] and not loop._defeated
