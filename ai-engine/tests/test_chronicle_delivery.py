"""Publication failures must not leak information or advance a second clock."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest
from actions import campaign_chronicle as c


def active():
    db = AsyncMock()
    db.get_active_session_info.return_value = dict(
        session_id="session", campaign="Krynn"
    )
    return SimpleNamespace(
        db=db,
        chat_listener=SimpleNamespace(
            db=db, _world_clock=AsyncMock(), _maybe_trigger_npc_agents=AsyncMock()
        ),
    )


@pytest.mark.asyncio
async def test_no_publication_without_a_campaign():
    fc = AsyncMock()
    state = active()
    state.db.get_active_session_info.side_effect = OSError()
    for action, args in [
        (c.publish_quest, ["Escape"]),
        (c.publish_faction_update, ["Guard", "Alert"]),
        (c.publish_recap, ["Day", "Events"]),
        (c.advance_campaign_time, [1, "Rest"]),
    ]:
        for context in (None, state):
            result = await action(*args, app_state=context, foundry=fc)
            assert not result["success"] and result["error"] == "No active campaign"
    fc.execute_js.assert_not_awaited()


@pytest.mark.asyncio
async def test_recap_errors_and_local_art():
    with pytest.raises(ValueError, match="in-world"):
        c.PublishRecapAction(title="Day", recap="Events", image_src="../other")
    fc = AsyncMock()
    fc.execute_js.side_effect = [
        None,
        {"ok": False, "error": "permission"},
        OSError("offline"),
    ]
    for error in ("no result", "permission", "offline"):
        result = await c.publish_recap("Day", "Events", foundry=fc, app_state=active())
        assert not result["success"] and error in result["error"]


@pytest.mark.asyncio
async def test_only_saved_factions_can_schedule():
    fc = AsyncMock()
    state = active()
    fc.execute_js.side_effect = [{"ok": False}, {"ok": True}]
    with patch("worldclock.plans.schedule", new_callable=AsyncMock) as schedule:

        async def publish(**kwargs):
            return await c.publish_faction_update(
                "Watch", "Alert", app_state=state, foundry=fc, **kwargs
            )

        assert not (await publish(plan="Depart"))["success"]
        fc.execute_js.assert_not_awaited()
        assert not (await publish(plan="Depart", days_until=2))["success"]
        schedule.assert_not_awaited()
        assert (await publish(plan="Depart", days_until=2))["success"]
        schedule.assert_awaited_once_with(state.db, "Krynn", "Watch", "Depart", 2)


@pytest.mark.asyncio
async def test_unverified_clue_stays_private():
    fc = AsyncMock()
    with patch.object(c, "tongue", new_callable=AsyncMock) as language:
        for response in (None, {"key": "elvish", "understand": [None]}):
            language.return_value = response
            assert not (await c.publish_clue("Message", "Secret", "Elvish", fc))[
                "success"
            ]
        fc.chat_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_campaign_clock_keeps_success_after_plan_failure():
    state = active()
    listener = state.chat_listener
    fc = AsyncMock()
    fc.execute_js.side_effect = [
        {"ok": False},
        {"ok": True},
        {"ok": True},
        {"ok": True},
    ]

    async def advance():
        return await c.advance_campaign_time(2, "Travel", fc, state)

    assert not (await advance())["success"]
    listener._world_clock.advance.assert_not_awaited()
    assert (await advance())["faction_and_npc_plans_advanced"]
    listener._world_clock.advance.assert_awaited_once_with("session", "Krynn", 172800)
    listener._maybe_trigger_npc_agents.assert_awaited_once_with(
        "session",
        "Krynn",
        {"type": "time_advanced", "payload": {"duration_seconds": 172800}},
    )
    listener._world_clock.advance.side_effect = OSError("offline")
    result = await advance()
    assert result["success"] and "offline" in result["world_tick_warning"]
    listener.db = AsyncMock()
    listener.db.get_active_session_info.return_value = None
    assert "faction_and_npc_plans_advanced" not in await advance()
