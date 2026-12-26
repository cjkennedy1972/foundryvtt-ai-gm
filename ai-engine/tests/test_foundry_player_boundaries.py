"""Player-visible behavior when a world is missing data or refuses an operation."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from actions import media_actions as media
from api.routes.system import connect_foundry
from foundry import handouts, map_brief, map_space
from foundry.client import FoundryClient
from immersion import scene_accents
from playtest.accounts import PlayerAccount
from playtest.bot import PlayerBot
from playtest.scenario import parse_scenario, ScenarioError


@pytest.mark.asyncio
async def test_playtest_uses_player_session_and_handles_refused_moves():
    account = PlayerAccount("Scout", "test-player", "fixture")
    with patch("playtest.bot.PlaywrightTransport", return_value=AsyncMock()) as factory:
        bot = PlayerBot(account)
        factory.assert_called_once_with(login=("test-player", "fixture"))
    transport = bot.transport
    await bot.connect()
    transport.connect.assert_awaited_once()
    await bot.say("I hide.")
    transport.send.assert_awaited_with("chat-send", content="I hide.")
    await bot.roll("1d20")
    transport.send.assert_awaited_with(
        "roll", formula="1d20", speaker="Scout", flavor=None, createChatMessage=True
    )
    transport.send.side_effect = [
        {"result": v}
        for v in (
            {"ok": True},
            {"ok": False, "error": "unowned"},
            None,
            [{"id": "1"}],
            None,
            {"world": "Test"},
            [],
        )
    ]
    assert (await bot.move_token("t", 12, 14))["ok"]
    assert (
        json.dumps(dict(id="t", x=12, y=14))
        in transport.send.await_args.kwargs["script"]
    )
    for _ in range(2):
        with pytest.raises(RuntimeError, match="move refused"):
            await bot.move_token("t", 0, 0)
    assert await bot.messages() == [{"id": "1"}]
    assert await bot.messages() == []
    assert await bot.roster() == {"world": "Test"}
    assert await bot.roster() == {"world": "", "users": []}
    await bot.close()
    transport.close.assert_awaited_once()


@pytest.mark.parametrize(
    "payload,error",
    [
        (None, "JSON object"),
        ({"name": "test", "steps": [1]}, "step 1"),
        ({"name": "test", "steps": [{"player": "p", "move": 1}]}, "move"),
        (
            {"name": "test", "steps": [{"player": "p", "say": "wait", "hidden": [""]}]},
            "hidden",
        ),
    ],
)
def test_invalid_rehearsal_inputs(payload, error):
    with pytest.raises(ScenarioError, match=error):
        parse_scenario(payload)


@pytest.mark.asyncio
async def test_scene_accents_are_world_and_scene_specific(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(scene_accents, "ROOT", tmp_path)
    client = AsyncMock()
    data = dict(world="test", id="temple", name="Temple")
    await scene_accents.apply_accents(client, data)
    p = tmp_path / "test.json"
    profile = dict(scene="Temple", AmbientLight=[dict(x=1, y=2)])
    p.write_text(json.dumps({"temple": profile}))
    await scene_accents.apply_accents(client, dict(data, name="Other"))
    client.execute_js.assert_not_awaited()
    await scene_accents.apply_accents(client, data)
    assert json.dumps(profile) in client.execute_js.await_args.args[0]
    p.write_text("{")
    await scene_accents.apply_accents(client, data)
    client.execute_js.assert_awaited_once()
    assert "Could not apply scene accents" in caplog.text


def test_handouts_only_suggest_reviewed_public_matches(tmp_path, monkeypatch):
    monkeypatch.setattr(handouts, "ROOT", tmp_path)
    world = {"world": "test"}
    assert not handouts.suggestions(world, "harbor")
    p = tmp_path / "test.json"
    row = dict(group="Ready", title="Harbor", j="book", p="page", i=3)
    p.write_text(
        json.dumps(
            [
                row,
                dict(row, private=True),
                dict(row, group="Review"),
                dict(row, title="Castle"),
            ]
        )
    )
    result = handouts.suggestions(world, "harbor")
    assert result.count("journal=book, page=page, image_index=3") == 1
    assert not handouts.suggestions(world, "mountain")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client,code", [(None, 503), (False, 502), (True, 502), ("error", 502)]
)
async def test_connect_reports_missing_world_or_transport(client, code):
    fc = AsyncMock(is_connected=client) if client is not None else None
    if fc:
        fc.execute_js.return_value = {}
        if client == "error":
            fc.ensure_connected.side_effect = OSError("offline")
    with pytest.raises(HTTPException) as exc:
        await connect_foundry(SimpleNamespace(foundry_client=fc))
    assert exc.value.status_code == code


@pytest.mark.asyncio
async def test_login_clears_stale_campaign_even_if_catalog_unavailable():
    fc = AsyncMock(is_connected=True)
    world = dict(title="Test", id="t")
    fc.execute_js.return_value = {"result": world}
    state = SimpleNamespace(foundry_client=fc, linked_campaign="Old")
    with patch(
        "campaign.obsidian_sync.list_campaigns",
        side_effect=[[dict(name="New", world_name="Test")], OSError()],
    ):
        assert (await connect_foundry(state))["world"] == world
        assert fc.linked_campaign == "New"
        assert (await connect_foundry(state))["connected"]
        assert state.linked_campaign == fc.linked_campaign == ""


@pytest.mark.asyncio
async def test_foundry_collection_envelopes_and_transport_failures():
    fc = FoundryClient()
    rows = [{"name": "Aria"}]
    fc._send = AsyncMock(
        side_effect=[
            rows,
            {"data": rows},
            {"data": {"users": rows}},
            {"data": "bad"},
            OSError(),
        ]
    )
    for expected in [rows, rows, rows, [], []]:
        assert await fc.get_users() == expected
    fc._send.side_effect = [
        {"documents": rows},
        OSError(),
        {"data": {"playlists": rows}},
        OSError(),
    ]
    assert await fc.canvas_get("tokens") == rows
    assert await fc.canvas_get("tokens") == []
    assert await fc.get_playlists() == rows
    assert await fc.get_playlists() == []
    fc.get_scene_details = AsyncMock(side_effect=OSError())
    assert await fc.get_scene_tokens() == []


@pytest.mark.asyncio
async def test_document_targets_and_dispositions():
    fc = FoundryClient()
    fc._send = AsyncMock(return_value={"ok": True})
    await fc.canvas_delete("tokens", uuid="Token.a")
    assert fc._send.await_args.kwargs["uuid"] == "Token.a"
    await fc.canvas_delete("tokens", ids=["b"])
    assert fc._send.await_args.kwargs["ids"] == ["b"]
    await fc.create_entity("Actor", {"name": "Scout"})
    fc._send.assert_awaited_with("create", entityType="Actor", data={"name": "Scout"})
    await fc.end_encounter("one")
    fc._send.assert_awaited_with("end-encounter", encounterId="one")
    fc.execute_js = AsyncMock(
        side_effect=[
            {"result": {"Scout": 1}},
            OSError(),
            {"result": {"ok": True, "name": "Camp"}},
        ]
    )
    assert await fc.get_actor_dispositions(["Scout"]) == {"Scout": 1}
    assert await fc.get_actor_dispositions(["Scout"]) == {}
    assert (await fc.set_active_scene("Camp"))["ok"]


@pytest.mark.asyncio
async def test_no_duplicate_token_on_full_map_or_failed_reveal():
    fc = FoundryClient()
    fc.get_actors = AsyncMock(return_value=[dict(name="Scout", uuid="Actor.s")])
    fc._scene_geometry = AsyncMock(
        return_value=dict(grid=100, rect=dict(x=0, y=0, width=100, height=100))
    )
    fc.execute_js = AsyncMock(return_value={"result": None})
    fc.canvas_create = AsyncMock()
    fc.move_token = AsyncMock(return_value={"ok": True})
    fc.get_scene_tokens = AsyncMock(
        return_value=[dict(id="one", actorUuid="Actor.s", hidden=True)]
    )
    assert "could not reveal" in (await fc.place_token("Scout"))["error"]
    fc.get_scene_tokens.return_value = [dict(id="other", actorUuid="Actor.x")]
    assert "No free square" in (await fc.place_token("Scout"))["error"]
    fc.canvas_create.assert_not_awaited()
    fc.get_scene_tokens.return_value = []
    for response in (None, {"data": "unexpected"}):
        fc.canvas_create.return_value = response
        assert (await fc.place_token("Scout"))["token_ids"] == []


@pytest.mark.asyncio
async def test_sound_catalog_is_cached_and_skips_missing_paths(monkeypatch):
    monkeypatch.setattr(media, "_sound_src_cache", {})
    monkeypatch.setattr(media, "_sound_src_cache_at", 0)
    fc = AsyncMock()
    fc.get_playlists.return_value = [
        {"sounds": [{"name": "Wind"}, dict(name="Wind", src="wind.ogg")]}
    ]
    for name in ("Wind", "Wind howl"):
        assert (await media.execute_play_sound(name, foundry=fc))["src"] == "wind.ogg"
    fc.get_playlists.assert_awaited_once()
    assert (await media.execute_play_music("Storm", 0.2, fc))["volume"] == 0.2
    fc.play_playlist.assert_awaited_once_with("Storm", 0.2)


def test_trap_save_is_distinct_from_passive_detection():
    trap = dict(name="Pit", x=0, y=0, width=50, height=50, detail="DC 17 Dexterity")
    (danger,) = map_space.dangers(dict(traps=[trap]))
    assert danger["dc"] == 17 and danger["kind"] == "tile"
    assert not map_space.notices({}, {}, danger)


def test_map_uses_floor_and_ignores_unnamed_tokens():
    data = dict(
        party=[{}, dict(name="Scout", level="a", x=0, y=0)],
        floors={"a": "Upper", "b": "Lower"},
    )
    assert 'on the floor "Upper"' in map_brief.render_map(data)
    data.update(
        notes=[dict(label="Hall", page="a", x=500, y=500)],
        pages={"a": "Plain room"},
        grid={"units": "mi"},
    )
    assert "Plain room" in map_brief.render_rooms(data, "escape")
    data["pages"]["a"] = "<h2>Courtyard</h2>Stone"
    assert "### Hall" not in map_brief.render_rooms(data)
