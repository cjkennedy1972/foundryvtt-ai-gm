"""Regression tests for the 14 suggestions of the December 2026 code review."""

import asyncio
import json
import os
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backup_db
from actions import executors as ex
from api.deps import get_app_state
from api.routes import procedural, setup
from api.routes.session_control import create_session_control_router
from campaign import obsidian_sync as sync
from campaign.orchestrator import CampaignOrchestrator
from campaign.vault import CampaignStore
from combat.loop import CombatLoop, _limit_multiattack_actions
from config import settings
from foundry.client import FoundryClient
from tts import playback


def run(coro):
    return asyncio.run(coro)


def _api(router, state=None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_app_state] = lambda: state
    return TestClient(app, raise_server_exceptions=False)


# 1. A GET is outside the cross-site check, so nothing that places monsters may be one.

def test_encounter_generation_is_post_only():
    state = SimpleNamespace(action_dispatcher=AsyncMock(), foundry_client=object())
    state.action_dispatcher.execute.return_value = {"success": True}
    api = _api(procedural.router, state)
    assert api.get("/api/procedural/encounter").status_code == 405
    state.action_dispatcher.execute.assert_not_awaited()
    assert api.post("/api/procedural/encounter", params={"difficulty": "hard"}).json() == {"success": True}


# 2. The setup wizard

def test_write_env_changes_only_the_submitted_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = tmp_path / ".env"
    env.write_text("# mine\nADMIN_TOKEN=secret\nFOUNDRY_PASSWORD='p w'\nMODEL=old\nAI_NAME=Bob\nexport llm_api_key=old\n")
    r = _api(setup.router).post("/api/setup/write-env", json={
        "llm_api_key": "a\\1#b", "model": "new", "campaign_vault_path": "/v"})
    assert r.status_code == 200
    from dotenv import dotenv_values
    assert dotenv_values(env) == {"ADMIN_TOKEN": "secret", "FOUNDRY_PASSWORD": "p w", "MODEL": "new", "AI_NAME": "Bob",
                                  "LLM_API_KEY": "a\\1#b", "CAMPAIGN_VAULT_PATH": "/v"}
    assert env.read_text().startswith("# mine\n")
    backup = next(tmp_path.glob(".env.bak.*"))
    assert "MODEL=old" in backup.read_text() and oct(backup.stat().st_mode & 0o777) == "0o600"


# 3. Session controls

def _session_api(listener, **kw):
    state = SimpleNamespace(db=AsyncMock(), chat_listener=listener, **kw)
    state.db.get_active_session.return_value = "s1"
    state.db.get_active_session_info.return_value = {"session_id": "s1", "campaign": "C"}
    return _api(create_session_control_router(state))


def test_session_controls_use_the_listeners_own_methods():
    listener = MagicMock(pause=AsyncMock(), resume=AsyncMock(), _process_proactive_action=AsyncMock(),
                         _run_proactive_action=AsyncMock())
    api = _session_api(listener)
    assert api.post("/api/session/pause").json() == {"status": "paused"}
    listener.pause.assert_awaited_once()
    assert api.post("/api/session/resume").json() == {"status": "running"}
    listener.resume.assert_awaited_once()
    api.post("/api/session/idle-beat")
    listener._process_proactive_action.assert_awaited_once_with(reason="gm-triggered-idle-beat")
    listener._run_proactive_action.assert_not_awaited()


# 4. Recap export

def test_recap_export_makes_a_text_page_and_reports_success():
    foundry = MagicMock(create_entity=AsyncMock(return_value={"type": "create-result", "uuid": "JournalEntry.j1"}))
    memory = MagicMock(session_notes=AsyncMock(return_value="They won."))
    r = _session_api(MagicMock(), campaign_memory=memory, foundry_client=foundry).post("/api/session/export-recap")
    assert r.status_code == 200 and r.json()["journal_id"] == "j1"
    kind, data = foundry.create_entity.await_args.args
    assert kind == "JournalEntry" and data["pages"][0]["text"]["content"] == "They won."


# 5. Scene changes

def test_scene_activation_waits_for_the_canvas_in_the_page_not_for_an_event():
    client = FoundryClient()
    client.execute_js = AsyncMock(return_value={"result": {"ok": True, "name": "Crypt"}})
    started = datetime.now()
    assert run(client.activate_scene_and_wait("Crypt", timeout=7))["ok"]
    assert (datetime.now() - started).total_seconds() < 2
    js = client.execute_js.await_args.args[0]
    assert js.index("sc.activate()") < js.index("canvas.ready") and "7000" in js


# 6. Foundry's pause button

def test_pause_does_not_wait_for_the_event_being_handled():
    async def scenario():
        client, seen, release = FoundryClient(), [], asyncio.Event()

        async def turn(_):
            await release.wait()

        async def hook(event):
            await asyncio.sleep(0 if seen else 0.01)
            seen.append(event["data"]["paused"])

        client.subscribe("chat-events", turn)
        client.subscribe("hooks", hook)
        worker = asyncio.create_task(client._event_worker())
        await client._dispatch_event({"type": "chat-event"})
        for paused in (True, False):
            await client._dispatch_event({"type": "hook", "hook": "pauseGame", "data": {"paused": paused}})
        await asyncio.sleep(0.1)
        worker.cancel()
        return seen

    assert run(scenario()) == [True, False]


# 7. Speech timing

@pytest.mark.parametrize("header,samples,rate,size", [
    (b"\xff\xfb\x90\x00", 1152, 44100, 417),   # MPEG-1 layer III, 128 kbps
    (b"\xff\xf3\x84\x00", 576, 24000, 192),    # MPEG-2 layer III, 64 kbps
])
def test_mp3_duration_is_read_from_its_frames(tmp_path, header, samples, rate, size):
    path = tmp_path / "line.mp3"
    tag = b"ID3\x04\x00\x00\x00\x00\x01\x00" + b"\xff" * 128
    path.write_bytes(tag + (header + b"\x00" * (size - 4)) * 400)
    assert playback._audio_duration(path) == pytest.approx(400 * samples / rate)


def test_wav_and_unreadable_audio_durations(tmp_path):
    with wave.open(str(tmp_path / "a.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * 4000)
    (tmp_path / "junk.mp3").write_bytes(b"not audio at all")
    assert playback._audio_duration(tmp_path / "a.wav") == pytest.approx(0.5)
    assert playback._audio_duration(tmp_path / "junk.mp3") == 3.0


# 8. Scene enrichment

def _enrich(switch):
    client = MagicMock(is_connected=True, activate_scene_and_wait=switch, configure_scene=AsyncMock(),
                       execute_js=AsyncMock(return_value={"result": {}}), canvas_create=AsyncMock(return_value={}))
    data = {"scenes": [{"name": "Crypt", "scene_setup": {"walls": [[0, 0, 1, 0]], "darkness": 0.5}}]}
    deployment = {"scenes": [{"name": "Crypt", "uuid": "Scene.abc", "status": "created"}]}
    return client, run(CampaignOrchestrator().enrich_scenes(data, client, deployment))


@pytest.mark.parametrize("switch", [
    AsyncMock(side_effect=RuntimeError("gone")), AsyncMock(return_value={"ok": False, "error": "Scene not found"})])
def test_a_failed_scene_switch_leaves_the_active_map_alone(switch):
    client, summary = _enrich(switch)
    client.canvas_create.assert_not_awaited()
    client.configure_scene.assert_not_awaited()
    assert summary["skipped"] == 1 and summary["enriched"] == 0 and "scene switch" in summary["errors"][0]


def test_enrichment_targets_its_own_scene():
    client, _ = _enrich(AsyncMock(return_value={"ok": True}))
    assert client.canvas_create.await_args_list[0].kwargs == {"scene_id": "abc"}
    assert client.configure_scene.await_args.kwargs == {"scene_name": "Crypt"}


def test_canvas_create_sends_the_scene():
    client = FoundryClient()
    client._send = AsyncMock(return_value={})
    run(client.canvas_create("walls", {"c": [0, 0, 1, 1]}, scene_id="abc"))
    assert client._send.await_args.kwargs["sceneId"] == "abc"
    run(client.canvas_create("walls", {}))
    assert "sceneId" not in client._send.await_args.kwargs


def test_encounter_tokens_are_not_put_on_another_map():
    orch = CampaignOrchestrator()
    orch._ensure_monster_actor = AsyncMock(return_value="Actor.m")
    client = MagicMock(is_connected=True, get_actors=AsyncMock(return_value=[]), create_entity=AsyncMock(return_value={}),
                       activate_scene_and_wait=AsyncMock(return_value={"ok": False}), canvas_create=AsyncMock())
    data = {"scenes": [{"name": "S", "scene_setup": {"grid_width": 10, "grid_height": 10}}],
            "encounters": [{"name": "E", "linked_scene": "S", "monsters": [{"name": "Orc"}]}]}
    run(orch.deploy_encounters(data, client, {"scenes": [{"name": "S", "uuid": "Scene.abc", "status": "created"}]}, mods={}))
    assert client.canvas_create.await_args.kwargs == {"scene_id": "abc"}


# 9. Names and edited notes

def test_the_requested_campaign_name_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for imported in (None, {"campaign": {"name": "Model's Title"}, "scenes": []}):
        orch = CampaignOrchestrator()
        orch.generate_campaign_data = AsyncMock(return_value={"campaign": {"name": "Model's Title"}, "scenes": []})
        orch.save_to_vault = AsyncMock(side_effect=RuntimeError("stop here"))
        run(orch.build_campaign("p", campaign_name="My Title", llm_client=MagicMock(), vault_path=str(tmp_path),
                                campaign_data=imported))
        assert orch.save_to_vault.await_args.args[0]["campaign"]["name"] == "My Title"


CAMPAIGN = {"campaign": {"name": "C"}, "npcs": [{"name": "Ann", "description": "One"}, {"name": "Bo", "description": "One"}]}


def _npcs(tmp_path):
    return sync.get_campaign_folder(tmp_path, "C") / "NPCs"


def test_resync_keeps_edited_notes_and_updates_the_others(tmp_path):
    run(sync.sync_campaign_to_vault(CAMPAIGN, str(tmp_path)))
    ann, bo = _npcs(tmp_path) / "Ann.md", _npcs(tmp_path) / "Bo.md"
    ann.write_text("my own words")
    changed = {**CAMPAIGN, "npcs": [{**n, "description": "Two"} for n in CAMPAIGN["npcs"]]}
    for _ in range(2):
        run(sync.sync_campaign_to_vault(changed, str(tmp_path)))
        assert ann.read_text() == "my own words"
        assert "Two" in bo.read_text()


def test_a_note_of_unknown_origin_is_copied_before_it_is_replaced(tmp_path):
    ann = _npcs(tmp_path) / "Ann.md"
    ann.parent.mkdir(parents=True)
    ann.write_text("from an older version")
    (ann.parent / "Ann.md.bak").write_text("an earlier copy")
    run(sync.sync_campaign_to_vault(CAMPAIGN, str(tmp_path)))
    assert "One" in ann.read_text()
    assert {p.read_text() for p in ann.parent.glob("Ann.md.bak*")} == {"an earlier copy", "from an older version"}


def test_an_unreadable_note_record_loses_nothing(tmp_path):
    run(sync.sync_campaign_to_vault(CAMPAIGN, str(tmp_path)))
    ann = _npcs(tmp_path) / "Ann.md"
    ann.write_text("my own words")
    (ann.parent.parent / ".generated.json").write_text("{broken")
    run(sync.sync_campaign_to_vault(CAMPAIGN, str(tmp_path)))
    assert (ann.parent / "Ann.md.bak").read_text() == "my own words"


def test_an_unedited_index_still_updates_after_an_arc_is_added(tmp_path):
    run(sync.sync_campaign_to_vault(CAMPAIGN, str(tmp_path)))
    merged = {**CAMPAIGN, "npcs": CAMPAIGN["npcs"] + [{"name": "Cy", "description": "New"}]}
    run(sync.add_arc_to_vault(merged, {"npcs": merged["npcs"][2:]}, str(tmp_path)))
    renamed = {**merged, "campaign": {"name": "C", "description": "Fresh summary"}}
    run(sync.sync_campaign_to_vault(renamed, str(tmp_path)))
    assert "Fresh summary" in (_npcs(tmp_path).parent / "Index.md").read_text()
    assert not list(tmp_path.rglob("*.bak"))


def test_notes_written_at_the_same_time_are_all_recorded(tmp_path):
    notes = [tmp_path / f"{i}.md" for i in range(200)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda note: sync._write_note(tmp_path, note, note.name), notes))
    assert set(json.loads((tmp_path / ".generated.json").read_text())) == {n.name for n in notes}


def test_a_note_outside_the_campaign_folder_is_refused(tmp_path):
    (tmp_path / "c").mkdir()
    with pytest.raises(ValueError):
        sync._write_note(tmp_path / "c", tmp_path / "c" / ".." / "x.md", "text")
    assert not (tmp_path / "x.md").exists()


# 10. Long jobs. The import checkpoint case is in test_orchestrator_import_review_cov.py.

def test_enrichment_keeps_edits_made_while_it_runs(tmp_path):
    folder = sync.get_campaign_folder(tmp_path, "C")
    folder.mkdir(parents=True)
    (folder / "campaign.json").write_text(json.dumps({"campaign": {"name": "C"}, "npcs": [{"name": "Ann"}]}))
    (folder / "Worldbuilding.md").write_text("Old world.\n")
    src = tmp_path / "gazetteer.md"
    src.write_text("Lore about Zed. " * 40)
    entities = {"npcs": [{"name": "Zed", "description": "A smith"}]}

    async def post(url, headers=None, json=None, timeout=None):
        system = json["messages"][0]["content"]
        text = "notes"
        if "extending the world lore" in system:
            text = "===WORLD===\nZed runs the forge.\n===HISTORY===\n===CONFLICTS===\n===END==="
        elif "Extract the lore entities" in system:
            import json as j
            text = j.dumps(entities)
            data = j.loads((folder / "campaign.json").read_text())
            data["npcs"].append({"name": "Added by hand"})
            (folder / "campaign.json").write_text(j.dumps(data))
            (folder / "Worldbuilding.md").write_text("Old world, edited by hand.\n")
        reply = MagicMock(status_code=200, text="")
        reply.json.return_value = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
        return reply

    result = run(CampaignOrchestrator().enrich_campaign(
        "C", MagicMock(post=AsyncMock(side_effect=post)), vault_path=str(tmp_path), source_path=str(src)))
    assert result["status"] == "ok"
    assert {n["name"] for n in run(CampaignStore("C", str(tmp_path)).load())["npcs"]} == {"Ann", "Added by hand", "Zed"}
    world = (folder / "Worldbuilding.md").read_text()
    assert "edited by hand" in world and "Zed runs the forge." in world


# 11. Image paths from the model

def test_image_paths_cannot_leave_the_assets_folder(tmp_path):
    assets, vault = tmp_path / "assets", tmp_path / "vault"
    (assets / "portraits").mkdir(parents=True)
    (tmp_path / "secret.png").write_bytes(b"x")
    data = {"campaign": {"name": "C"}, "scenes": [{"name": "S", "map_file": "../secret.png"}],
            "locations": [{"name": "L", "map_file": str(tmp_path / "secret.png")}],
            "npcs": [{"name": "N", "portrait_file": "../../secret.png"}]}
    result = run(sync.sync_assets_to_vault("C", data, assets, str(vault)))
    assert result["copied"] == 0 and len(result["missing"]) == 3
    assert not list(vault.rglob("secret.png"))


def test_an_upload_name_must_be_a_bare_filename(tmp_path):
    from campaign.assets import upload_image
    (tmp_path / "a").mkdir()
    (tmp_path / "secret.png").write_bytes(b"x")
    foundry = MagicMock(upload_file=AsyncMock())
    result = run(upload_image(foundry, tmp_path / "a" / ".." / "secret.png", "maps", "../secret.png", "x"))
    assert result["ok"] is False
    foundry.upload_file.assert_not_awaited()


# 12. Combat limits

def _tok(tid, hp=10, disp=-1, **kw):
    return {"id": tid, "name": tid, "disposition": disp, "actorUuid": f"Actor.{tid}", "hp": hp, **kw}


def _loop():
    state = AsyncMock()
    state.get_snapshot = MagicMock(return_value="")
    state.clear_combat_snapshot = MagicMock()
    loop = CombatLoop(foundry=AsyncMock(), llm=MagicMock(generate=AsyncMock(return_value={"actions": []})),
                      dispatcher=MagicMock(execute_batch=AsyncMock(return_value=[])), state_tracker=state, db=AsyncMock())
    loop.foundry.execute_js.return_value = {"result": None}
    return loop


def test_a_legendary_creature_killed_this_turn_does_not_act():
    loop = _loop()
    loop._npc_tokens = [_tok("dragon", hp=200)]
    loop.foundry.execute_js.return_value = {"result": {"value": 3, "max": 3}}
    loop._live_tokens = AsyncMock(return_value=[_tok("dragon", hp=0)])
    run(loop._maybe_legendary_actions(_tok("hero", disp=1)))
    loop.llm.generate.assert_not_awaited()


def test_a_skipped_combatant_at_the_end_of_the_order_still_meets_the_round_cap(monkeypatch):
    monkeypatch.setattr(settings, "combat_round_cap", 2)
    loop, rounds = _loop(), []
    loop._npc_tokens, loop._dead_pc_tokens = [_tok("n")], {"p": _tok("p", hp=0, disp=1)}
    loop._turn_order, loop._running = ["n", "p"], True
    for name in ("_process_npc_turn", "_maybe_legendary_actions", "_turn_gap", "_admit_arrivals",
                 "_sync_foundry_combat_turn", "_announce_current_turn"):
        setattr(loop, name, AsyncMock())
    loop._maybe_death_save = loop._check_combat_end = AsyncMock(return_value=False)
    loop._maybe_lair_actions = AsyncMock(side_effect=lambda: rounds.append(loop._round_number))

    async def end():
        loop._running = False
    loop._end_combat = AsyncMock(side_effect=end)
    run(asyncio.wait_for(loop._process_turns(), 5))
    assert "stalemate" in loop.foundry.chat_message.await_args.args[0]
    assert rounds == [2]


@pytest.mark.parametrize("reply,asked", [(["dragon"], True), (["someone-else"], False), ([], False), (None, False)])
def test_lair_actions_need_a_living_creature_with_a_lair(reply, asked):
    loop = _loop()
    loop._npc_tokens = [_tok("dragon")]
    loop.foundry.execute_js.return_value = {"result": reply}
    run(loop._maybe_lair_actions())
    assert loop.llm.generate.await_count == int(asked)


def test_lair_actions_only_narrate():
    loop = _loop()
    loop._npc_tokens = [_tok("dragon")]
    loop.foundry.execute_js.return_value = {"result": ["dragon"]}
    loop.llm.generate.return_value = {"actions": [
        {"type": "environmental_save", "damage_formula": "20d10"}, {"type": "narrate", "text": "Stone cracks."}]}
    run(loop._maybe_lair_actions())
    assert [a["type"] for a in loop.dispatcher.execute_batch.await_args.args[0]] == ["narrate"]


@pytest.mark.parametrize("offered,kept", [
    (["use_save_item", "use_save_item", "attack_with_item"], ["use_save_item"]),
    (["attack_with_item", "use_save_item", "attack_with_item"], ["attack_with_item", "attack_with_item"]),
    (["attack_with_item", "grapple", "attack_with_item"], ["attack_with_item", "grapple"]),
    (["cast_spell", "use_save_item", "move_token"], ["cast_spell", "use_save_item", "move_token"]),
    # A spell slot is only spent when the spell's effect survives.
    (["attack_with_item", "cast_spell", "use_save_item"], ["attack_with_item"]),
    (["attack_with_item", "use_save_item", "cast_spell"], ["attack_with_item"]),
    (["use_save_item", "cast_spell"], ["use_save_item", "cast_spell"]),
    (["cast_spell", "narrate"], ["cast_spell", "narrate"]),
])
def test_an_npc_turn_is_one_action_group(offered, kept):
    assert [a["type"] for a in _limit_multiattack_actions([{"type": t} for t in offered], 2)] == kept


# 13. Rules

def _grapple(error):
    foundry = MagicMock(chat_message=AsyncMock(), apply_condition=AsyncMock(side_effect=error), contested_check=AsyncMock(
        return_value={"initiatorName": "Ogre", "targetName": "Ann", "initiatorSuccess": True}))
    return run(ex.execute_grapple("Actor.o", "Actor.a", foundry=foundry)), foundry.chat_message.await_args.args[0]


def test_a_grapple_is_announced_only_once_the_condition_is_on():
    result, message = _grapple(RuntimeError("Foundry timed out"))
    assert result["success"] is False and "Foundry timed out" in result["error"]
    assert "is grappled" not in message
    for error in (None, RuntimeError("Actor 'Ann' already has status 'grappled'")):
        result, message = _grapple(error)
        assert result["success"] is True and "Ann is grappled" in message


@pytest.mark.parametrize("advantage,sent", [(True, {"advantage": True}), (False, {"disadvantage": True}), (None, {})])
def test_skill_checks_roll_with_the_advantage_that_was_announced(advantage, sent):
    client = FoundryClient()
    client._send = AsyncMock(return_value={})
    run(client.request_skill_check("Actor.a", "stealth", advantage=advantage))
    assert client._send.await_args.kwargs == {"actorUuid": "Actor.a", "skill": "ste", **sent}


# 14. Backups

def test_backups_default_to_the_engines_database(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SQLITE_DB", raising=False)
    env = tmp_path / "engine.env"
    env.write_text("SQLITE_DB=mine.db\n")
    monkeypatch.setenv("AIGM_ENV_FILE", str(env))
    monkeypatch.chdir(tmp_path)     # cron starts somewhere else
    engine = Path(backup_db.__file__).resolve().parent
    assert backup_db.get_backup_config()[0] == str(engine / "mine.db")
    monkeypatch.setenv("SQLITE_DB", str(tmp_path / "abs.db"))
    assert backup_db.get_backup_config()[0] == os.path.join(tmp_path, "abs.db")
