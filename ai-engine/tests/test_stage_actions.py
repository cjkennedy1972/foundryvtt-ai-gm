"""Stage actions: play_effect, set_door, focus_camera, show_image, list_doors,
place_token count/reveal/link, grid snapping, set_time scene, tokenVision omission."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import actions.executors as ex
from actions.schemas import ACTION_SCHEMAS, FocusCameraAction, PlayEffectAction, SetDoorAction, ShowImageAction
from actions.stage_actions import execute_focus_camera, execute_play_effect, execute_set_door, execute_show_image
from foundry.client import FoundryClient
from foundry.stage import list_doors


def run(coro):
    return asyncio.run(coro)


def F(result=None):
    f = MagicMock()
    f.execute_js = AsyncMock(return_value={"result": result})
    f.configure_scene = AsyncMock(return_value={})
    return f


# ── schemas ──────────────────────────────────────────────────────────────

def test_new_actions_registered_and_allowed():
    for name in ("play_effect", "set_door", "focus_camera", "show_image"):
        assert name in ACTION_SCHEMAS and name in ex.ACTION_HANDLERS
    from actions.schemas import MODEL_ALLOWED_ACTIONS, PLAYER_ALLOWED_ACTIONS
    assert {"play_effect", "set_door", "focus_camera", "show_image"} <= PLAYER_ALLOWED_ACTIONS
    assert {"play_effect", "set_door", "focus_camera", "show_image"} <= MODEL_ALLOWED_ACTIONS


def test_schema_validation():
    assert PlayEffectAction(effect="fire bolt", token_id="t1").effect == "fire bolt"
    assert SetDoorAction(operation="open", token_id="t1").operation == "open"
    with pytest.raises(Exception):
        FocusCameraAction()
    with pytest.raises(Exception):
        ShowImageAction()
    with pytest.raises(Exception):
        SetDoorAction(operation="smash")


# ── play_effect ──────────────────────────────────────────────────────────

def test_play_effect_inactive_sequencer_is_error():
    out = run(execute_play_effect("fire bolt", token_id="t1", foundry=F({"ok": False, "error": "Sequencer is not active in this world"})))
    assert out["success"] is False and "Sequencer" in out["error"]


def test_play_effect_no_match_returns_suggestions():
    f = F({"ok": False, "error": "no Sequencer effect matches 'fire bolt'", "suggestions": ["jb2a.fire_bolt.orange"]})
    out = run(execute_play_effect("fire bolt", token_id="t1", foundry=f))
    assert out["success"] is False and out["suggestions"] == ["jb2a.fire_bolt.orange"]
    js = f.execute_js.await_args.args[0]
    assert "Sequencer" in js and "hidden" in js and '"fire bolt"' in js


def test_play_effect_success_and_embedded_json():
    f = F({"ok": True, "effect": "jb2a.fire_bolt.orange"})
    out = run(execute_play_effect('fi"re', token_id="t1", source_token_id="t2", foundry=f))
    assert out == {"type": "play_effect", "success": True, "effect": "jb2a.fire_bolt.orange"}


# ── set_door / list_doors ────────────────────────────────────────────────

def test_set_door_updates_duplicates():
    f = F({"ok": True, "door_id": "d1", "updated": 2, "state": "open", "secret": False, "x": 150, "y": 200})
    out = run(execute_set_door("open", token_id="t1", foundry=f))
    assert out["success"] is True and out["updated"] == 2
    assert "updateEmbeddedDocuments" in f.execute_js.await_args.args[0]


def test_set_door_secret_needs_id_in_js():
    f = F({"ok": False, "error": "secret door must be named by door id"})
    out = run(execute_set_door("open", token_id="t1", foundry=f))
    assert out["success"] is False and "secret" in out["error"]


def test_list_doors_dedupes_coordinate_twins():
    f = F([
        {"id": "d1", "c": [100, 100, 200, 100], "door": 1, "ds": 0},
        {"id": "d2", "c": [100, 100, 200, 100], "door": 1, "ds": 0},
        {"id": "d3", "c": [300, 100, 300, 200], "door": 2, "ds": 2},
    ])
    out = run(list_doors(f))
    assert out == [
        {"id": "d1", "x": 150.0, "y": 100.0, "state": "closed", "secret": False},
        {"id": "d3", "x": 300.0, "y": 150.0, "state": "locked", "secret": True},
    ]


# ── focus_camera / show_image ────────────────────────────────────────────

def test_focus_camera_hidden_token_is_error():
    out = run(execute_focus_camera(token_id="t1", foundry=F({"ok": False, "error": "token is hidden"})))
    assert out["success"] is False and "hidden" in out["error"]


def test_focus_camera_moves_and_zooms_players_through_the_pulling_ping():
    f = F({"ok": True, "x": 500, "y": 600})
    out = run(execute_focus_camera(token_id="t1", scale=1.5, foundry=f))
    assert out["success"] is True
    js = f.execute_js.await_args.args[0]
    assert "pull: true, zoom: scale" in js and '"scale": 1.5' in js
    assert "animatePan" not in js  # moves only the GM's own browser


def test_show_image_rejects_external_urls_without_foundry():
    f = F({"ok": True})
    out = run(execute_show_image(src="https://example.com/x.png", foundry=f))
    assert out["success"] is False and "external" in out["error"]
    f.execute_js.assert_not_called()


def test_show_image_shares_popout():
    f = F({"ok": True, "src": "worlds/x.png", "title": "Map"})
    out = run(execute_show_image(src="worlds/x.png", foundry=f))
    assert out["success"] is True and "ImagePopout" in f.execute_js.await_args.args[0]


# ── place_token count / reveal / link / snap ─────────────────────────────

def _place_client(actors, js_tokens):
    c = FoundryClient()
    c.get_actors = AsyncMock(return_value=actors)
    c.get_scene_tokens = AsyncMock(return_value=[
        {**t, "actorUuid": f"Actor.{t['actorId']}"} for t in js_tokens])
    c.move_token = AsyncMock(return_value={"ok": True})
    created = []

    async def execute_js(code, _timeout=None):
        if "sceneRect" in code:
            return {"result": {"grid": 100, "rect": {"x": 0, "y": 0, "width": 1000, "height": 1000}, "level": None}}
        if "hidden:false" in code:
            return {"result": True}
        return {"result": None}

    async def canvas_create(doc_type, data):
        created.append(data)
        items = data if isinstance(data, list) else [data]
        return {"data": [{"_id": f"n{i}"} for i, _ in enumerate(items)]}

    c.execute_js, c.canvas_create = execute_js, canvas_create
    c._created = created
    return c


def test_place_token_count_places_copies_on_free_squares():
    c = _place_client([{"name": "Goblin", "uuid": "Actor.g1", "has_player_owner": False}],
                      [{"id": "pc", "actorId": "hero", "hidden": False, "x": 100, "y": 100, "width": 1, "height": 1}])
    out = run(c.place_token("Goblin", 100, 100, count=3))
    batch = c._created[0]
    assert len(batch) == 3 and out["count"] == 3
    assert {(d["x"], d["y"]) for d in batch}.isdisjoint({(100, 100)})
    assert all(d["actorLink"] is False for d in batch)


def test_place_token_keeps_out_of_a_large_creatures_whole_footprint():
    c = _place_client([{"name": "Goblin", "uuid": "Actor.g1", "has_player_owner": False}],
                      [{"id": "big", "actorId": "ogre", "hidden": False, "x": 300, "y": 300, "width": 3, "height": 3}])
    run(c.place_token("Goblin", 400, 400, count=2))
    spots = [(d["x"], d["y"]) for d in c._created[0]]
    assert len(set(spots)) == 2
    assert not any(300 <= x < 600 and 300 <= y < 600 for x, y in spots)


def test_place_token_moves_a_large_creature_clear_of_others():
    c = _place_client([{"name": "Ogre", "uuid": "Actor.o1", "has_player_owner": False}],
                      [{"id": "ogre", "actorId": "o1", "hidden": False, "x": 0, "y": 0, "width": 2, "height": 2},
                       {"id": "pc", "actorId": "hero", "hidden": False, "x": 500, "y": 500, "width": 1, "height": 1}])
    run(c.place_token("Ogre", 400, 400))
    _, x, y = c.move_token.await_args.args
    assert not (x <= 500 < x + 200 and y <= 500 < y + 200)


def test_place_token_pc_never_duplicated_and_linked():
    c = _place_client([{"name": "Hero", "uuid": "Actor.h1", "has_player_owner": True}], [])
    run(c.place_token("Hero", 0, 0, count=4))
    assert len(c._created[0]) == 1 or c._created[0]["actorLink"] is True
    data = c._created[0] if isinstance(c._created[0], dict) else c._created[0][0]
    assert data["actorLink"] is True


def test_place_token_reveals_hidden_existing_token():
    c = _place_client([{"name": "Goblin", "uuid": "Actor.g1", "has_player_owner": False}],
                      [{"id": "T9", "actorId": "g1", "hidden": True, "x": 0, "y": 0, "width": 1, "height": 1}])
    out = run(c.place_token("Goblin", 500, 500))
    assert out["moved"] is True and out["revealed"] is True
    assert c._created == []


def test_place_token_count_reveals_waiting_creatures_before_making_more():
    waiting = [{"id": f"T{i}", "actorId": "g1", "hidden": True, "x": 0, "y": 0, "width": 1, "height": 1}
               for i in range(2)]
    c = _place_client([{"name": "Goblin", "uuid": "Actor.g1", "has_player_owner": False}], waiting)
    out = run(c.place_token("Goblin", 500, 500, count=3))
    assert out["token_ids"][:2] == ["T0", "T1"] and out["count"] == 3
    created = c._created[0] if isinstance(c._created[0], list) else [c._created[0]]
    assert len(created) == 1


def test_snap_clamp_inside_map_rect():
    geo = {"grid": 100, "rect": {"x": 25, "y": 16, "width": 1000, "height": 800}}
    assert FoundryClient._snap_clamp(99999, -5, geo) == (900, 0)
    assert FoundryClient._snap_clamp(130, 130, geo) == (100, 100)


def test_move_token_js_snaps_and_clamps():
    c = FoundryClient()
    c.execute_js = AsyncMock(return_value={"result": {"ok": True}})
    run(c.move_token("t1", 130, 130))
    js = c.execute_js.await_args.args[0]
    assert "sceneRect" in js and "getTopLeftPoint" in js


# ── executors: tokenVision / set_time ─────────────────────────────────────

def test_configure_scene_omitted_token_vision_leaves_scene_alone():
    f = MagicMock()
    f.configure_scene = AsyncMock(return_value={})
    out = run(ex.execute_configure_scene(darkness=0.5, foundry=f))
    assert out["updates"] == {"darkness": 0.5}
    out2 = run(ex.execute_configure_scene(tokenVision=True, foundry=f))
    assert out2["updates"] == {"tokenVision": True}


def test_set_time_changes_scene_darkness_and_world_time():
    app = SimpleNamespace(ambient_manager=MagicMock())
    app.ambient_manager.set_time.return_value = {"time": "night"}
    f = F({"locked": False, "indoor": False})
    f.execute_js = AsyncMock(side_effect=[{"result": {"locked": False, "indoor": False}}, {"result": True}])
    out = run(ex.execute_set_time("night", app_state=app, foundry=f))
    assert out["scene_darkness"] == 0.9 and out["world_time_advanced"] is True
    f.configure_scene.assert_awaited_once_with({"darkness": 0.9})


def test_set_time_reports_a_rejected_lighting_change():
    app = SimpleNamespace(ambient_manager=MagicMock())
    f = F(None)
    f.execute_js = AsyncMock(side_effect=[{"result": {}}, {"result": True}])
    f.configure_scene = AsyncMock(return_value={"error": "no permission"})
    out = run(ex.execute_set_time("night", app_state=app, foundry=f))
    assert "no permission" in out["error"] and out["scene_darkness"] is None
    assert out["world_time_advanced"] is True


def test_scene_settings_report_a_rejected_write():
    f = F(None)
    f.configure_scene = AsyncMock(return_value={"error": "no permission"})
    assert run(ex.execute_configure_scene(darkness=0.5, foundry=f))["error"] == "no permission"


def test_set_time_darkness_locked_scene_keeps_darkness():
    app = SimpleNamespace(ambient_manager=MagicMock())
    app.ambient_manager.set_time.return_value = {"time": "night"}
    f = F(None)
    f.execute_js = AsyncMock(side_effect=[{"result": {"locked": True, "indoor": False}}, {"result": True}])
    out = run(ex.execute_set_time("night", app_state=app, foundry=f))
    assert out["scene_darkness"] is None
    f.configure_scene.assert_not_called()


def test_set_time_never_jumps_most_of_a_day():
    app = SimpleNamespace(ambient_manager=MagicMock())
    f = F(None)
    f.execute_js = AsyncMock(side_effect=[{"result": {}}, {"result": False}])
    out = run(ex.execute_set_time("night", app_state=app, foundry=f))
    assert "d >= 64800" in f.execute_js.await_args.args[0] and out["world_time_advanced"] is False


def test_start_encounter_without_ids_takes_only_those_in_the_fight():
    def tok(i, x, **kw):
        return {"id": i, "x": x, "y": 500, "width": 1, "height": 1, "disposition": -1, "hidden": True, **kw}
    f = F({"grid": {"size": 100}, "rect": {"x": 0, "y": 0, "width": 5000, "height": 1000},
           "party": [{"id": "pc", "x": 500, "y": 500}]})
    f.get_scene_tokens = AsyncMock(return_value=[
        tok("pc", 500, disposition=1), tok("near", 900), tok("other_room", 4000), tok("parked", 6000, hidden=False),
        tok("bystander", 600, disposition=0), tok("seen", 3000, hidden=False)])
    f.start_encounter = AsyncMock(return_value={})
    out = run(ex.execute_start_encounter(foundry=f))
    assert out["token_ids"] == ["pc", "seen"]
    f.get_scene_tokens.return_value = [tok("pc", 500, disposition=1), tok("near", 900)]
    out = run(ex.execute_start_encounter(foundry=f))
    assert out["retry"] is True and "token_ids" in out["error"]
    run(ex.execute_start_encounter(token_ids=["pc", "near"], foundry=f))
    assert "hidden:false" in f.execute_js.await_args.args[0]        # whoever joins the fight steps out of hiding


def test_scene_time_reads_legacy_flags_without_registered_scope():
    import subprocess

    app = SimpleNamespace(ambient_manager=MagicMock())
    f = F(None)
    f.execute_js = AsyncMock(side_effect=[{"result": {"indoor": True}}, {"result": True}])
    out = run(ex.execute_set_time("night", app_state=app, foundry=f))
    assert out["world_time_advanced"] and out["scene_darkness"] is None
    script = f.execute_js.await_args_list[0].args[0]
    subprocess.run(["node", "-e", """
        const assert = require("node:assert/strict");
        const read = new Function("canvas", process.argv[1]);
        const scene = {getFlag() { throw Error("Flag scope ai-gm is not active"); }};
        assert.deepEqual(read({scene}), {locked:false, indoor:false});
        scene.flags = {"ai-gm": {darknessLocked:true, indoor:true}};
        assert.deepEqual(read({scene}), {locked:true, indoor:true});
    """, script], check=True)
