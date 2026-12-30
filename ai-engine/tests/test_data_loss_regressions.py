"""Campaign operations must not destroy content they do not own, or lose their own silently."""

import asyncio
import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from campaign.obsidian_sync import link_world_to_campaign, list_campaigns, sync_campaign_to_vault
from campaign.orchestrator import CampaignOrchestrator
from config import settings
from context.loader import CampaignLoader
from events import types as ev
from persistence.db import Database

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "vault"
    path.mkdir()
    monkeypatch.setattr(settings, "campaign_vault_path", str(path))
    return path


def _campaign(vault, name, world=None, deployment=None, **data):
    asyncio.run(sync_campaign_to_vault({"campaign": {"name": name}, "scenes": [], **data}, str(vault)))
    if world:
        assert link_world_to_campaign(name, world, f"{world}-id", str(vault))
    if deployment is not None:
        folder = vault.parent / "campaign_assets" / name.lower()
        folder.mkdir(parents=True)
        (folder / "deployment_state.json").write_text(json.dumps(deployment))


# ── teardown ─────────────────────────────────────────────────────────────────

ACTORS = {
    "a_npc": {"campaign": "Camp A", "npc_type": "combat"},
    "b_npc": {"campaign": "Camp B", "npc_type": "combat"},
    "unattributed": {"npc_type": "combat"},
    "hero": {"player_character": True, "concept": "x"},
    "users_guard": {"needs_portrait": True},
}


class _NodeFoundry:
    """Runs each script for real against a fake `game`, and records what it deleted."""
    is_connected = True

    def __init__(self):
        self.gone = []

    async def execute_js(self, code, _timeout=None):
        docs = [{"id": k, "uuid": f"Actor.{k}", "flags": {"ai-gm": v}} for k, v in ACTORS.items()]
        js = """
          const gone = [], col = (...d) => Object.assign(d, {documentClass: {deleteDocuments: async ids => gone.push(...ids)}});
          globalThis.game = {actors: col(...DOCS), journal: col(), tables: col(), playlists: col(), scenes: col()};
          (async () => { CODE })().then(result => console.log(JSON.stringify({gone, result})));
        """.replace("DOCS", json.dumps(docs)).replace("CODE", code)
        out = json.loads(subprocess.check_output(["node", "-e", js], text=True, timeout=30))
        self.gone += out["gone"]
        return {"result": out["result"]}


def _teardown(name="Camp A"):
    foundry = _NodeFoundry()
    result = asyncio.run(CampaignOrchestrator().teardown_campaign(name, foundry))
    assert result["status"] == "ok", result
    return set(foundry.gone)


@needs_node
def test_teardown_in_a_shared_world_deletes_only_what_is_provably_this_campaigns(vault):
    _campaign(vault, "Camp A", world="W")
    _campaign(vault, "Camp B", world="W")
    assert _teardown() == {"a_npc"}


class _WorldWithJournals(_NodeFoundry):
    """Answers a create the way the Playwright transport does: the fields sit at the top level."""

    def __init__(self):
        super().__init__()
        self.created = []

    async def create_entity(self, entity_type, data):
        self.created.append((entity_type, data))
        return {"type": "create-result", "uuid": f"{entity_type}.j{len(self.created)}", "entity": data}


def test_an_encounter_journal_names_its_campaign_and_records_its_id():
    foundry, orch, result = _WorldWithJournals(), CampaignOrchestrator(), {"errors": []}
    orch._deploying_campaign = "Camp A"
    asyncio.run(orch._encounter_write_brief({"name": "Ambush"}, "Ambush", result, foundry, "Road", {}))
    (_, journal), = foundry.created
    assert journal["flags"]["ai-gm"]["campaign"] == "Camp A"
    assert result["journal_uuid"] == "JournalEntry.j1"


def test_teardown_removes_recorded_encounter_journals(vault):
    _campaign(vault, "Camp A", world="W", deployment={"encounters": [
        {"name": "Ambush", "journal_uuid": "JournalEntry.j1"}, {"name": "Unrecorded", "journal_uuid": ""}]})
    foundry = _NodeFoundry()
    foundry.execute_js = AsyncMock(return_value={"result": {}})
    asyncio.run(CampaignOrchestrator().teardown_campaign("Camp A", foundry))
    by_uuid = foundry.execute_js.await_args_list[-1].args[0]
    assert '{"JournalEntry": ["JournalEntry.j1"]}' in by_uuid


@needs_node
def test_teardown_in_a_dedicated_world_spares_player_characters_and_the_users_actors(vault):
    _campaign(vault, "Camp A", world="W")
    _campaign(vault, "Camp B", world="Elsewhere", deployment={"npcs": []})
    assert _teardown() == {"a_npc", "unattributed"}


@needs_node
@pytest.mark.parametrize("a_world", ["W", None])
def test_teardown_treats_a_deployed_campaign_with_no_known_world_as_sharing(vault, a_world):
    _campaign(vault, "Camp A", world=a_world)
    _campaign(vault, "Camp B", deployment={"npcs": []})
    assert _teardown() == {"a_npc"}


def test_deploy_marks_what_it_creates_with_the_campaign_name():
    orch, foundry = CampaignOrchestrator(), MagicMock()
    foundry.create_entity = AsyncMock(return_value={"uuid": "JournalEntry.1"})
    foundry.execute_js = AsyncMock(return_value={"result": []})
    orch._generate_placeholder_portraits = AsyncMock(return_value={})
    asyncio.run(orch.deploy_to_foundry(
        {"campaign": {"name": "Camp A"}, "journal_entries": [{"title": "Lore", "body": "x"}]}, foundry, {}))
    assert foundry.create_entity.await_args.args[1]["flags"]["ai-gm"]["campaign"] == "Camp A"


# ── Extend Arc ───────────────────────────────────────────────────────────────

ARC = {"campaign": {"name": "The LLM Title", "arc_title": "Second Dawn"},
       "scenes": [{"name": "New Scene"}],
       "npcs": [{"name": "New NPC"}, {"name": "Mara", "description": "rewritten by the arc"}],
       "encounters": [{"name": "New Fight", "linked_scene": "New Scene"}]}
OLD_DEPLOYMENT = {"scenes": [{"name": "Old Scene", "uuid": "Scene.old", "status": "linked"}],
                  "npcs": [{"name": "Mara", "uuid": "Actor.mara", "status": "created"}], "status": "complete"}


def _extend(vault, monkeypatch, **overrides):
    monkeypatch.setattr("campaign.map_generator.MapGenerator", lambda **kw: MagicMock(close=AsyncMock()))
    orch = CampaignOrchestrator()
    orch.scan_foundry_world = AsyncMock(return_value={"active_modules": {"item-piles": {}}})
    orch.generate_assets = AsyncMock(return_value={"total_maps": 0, "total_portraits": 0})
    orch.deploy_encounters = AsyncMock(return_value=[])
    orch.enrich_scenes = AsyncMock(return_value={"enriched": 1})
    orch._post_and_parse_campaign_json = AsyncMock(return_value=json.loads(json.dumps(ARC)))

    async def deploy(data, client, asset_info, scan_result=None):
        data["scenes"][0]["existing_uuid"] = "Scene.new"
        return {"scenes": [{"name": "New Scene", "uuid": "Scene.new", "status": "created"}],
                "npcs": [], "encounters": [{"name": "New Fight"}], "status": "complete"}

    orch.deploy_to_foundry = AsyncMock(side_effect=deploy)
    for name, value in overrides.items():
        setattr(orch, name, value)
    result = asyncio.run(orch.extend_campaign_arc(
        "Camp A", 5, MagicMock(), foundry_client=MagicMock(), vault_path=str(vault)))
    return orch, result


@pytest.fixture
def built(vault):
    """A campaign as a normal build leaves it, with a note the user then edited."""
    _campaign(vault, "Camp A", world="W", deployment=OLD_DEPLOYMENT,
              campaign={"name": "Camp A", "description": "Rain over Oakhaven"},
              scenes=[{"name": "Old Scene"}], npcs=[{"name": "Mara"}],
              encounters=[{"name": "Old Fight", "linked_scene": "Old Scene"}])
    folder = vault / "Campaigns" / "Camp A"
    for note in ("NPCs/Mara.md", "Index.md", "Encounters.md"):
        with (folder / note).open("a") as f:
            f.write("\nMY OWN NOTE\n")
    return folder


def _state(vault):
    return json.loads((vault.parent / "campaign_assets" / "camp a" / "deployment_state.json").read_text())


def test_extend_reads_and_saves_the_campaign_not_the_deployment_record(vault, built, monkeypatch):
    orch, result = _extend(vault, monkeypatch)
    assert result["status"] == "complete"
    prompt = orch._post_and_parse_campaign_json.await_args.args[3]["messages"][0]["content"]
    assert "Rain over Oakhaven" in prompt
    saved = json.loads((built / "campaign.json").read_text())
    assert saved["campaign"]["name"] == "Camp A"
    assert [s["name"] for s in saved["scenes"]] == ["Old Scene", "New Scene"]
    assert saved["scenes"][1]["existing_uuid"] == "Scene.new"     # a later redeploy must not duplicate it
    assert [p.name for p in (vault / "Campaigns").iterdir() if p.is_dir()] == ["Camp A"]


def test_extend_adds_to_the_deployment_record(vault, built, monkeypatch):
    _extend(vault, monkeypatch)
    state = _state(vault)
    assert state["scenes"] == OLD_DEPLOYMENT["scenes"] + [
        {"name": "New Scene", "uuid": "Scene.new", "status": "created"}]
    assert state["npcs"] == OLD_DEPLOYMENT["npcs"]
    assert state["last_arc"] == 2


def test_extend_keeps_the_users_notes_and_world_link(vault, built, monkeypatch):
    before = (built / "NPCs" / "Mara.md").read_text()
    _extend(vault, monkeypatch)
    assert (built / "NPCs" / "Mara.md").read_text() == before
    assert (built / "NPCs" / "New NPC.md").exists()
    for note, new in (("Index.md", "New NPC"), ("Encounters.md", "New Fight")):
        text = (built / note).read_text()
        assert "MY OWN NOTE" in text and new in text
    [entry] = list_campaigns(str(vault))
    assert (entry["world_name"], entry["world_id"], entry["total_scenes"]) == ("W", "W-id", 2)


def test_extend_uses_the_deployment_it_gets_back(vault, built, monkeypatch):
    orch, result = _extend(vault, monkeypatch)
    call = orch.deploy_to_foundry.await_args
    assert call.args[0]["campaign"]["name"] == "Camp A"
    assert call.kwargs["scan_result"] == {"active_modules": {"item-piles": {}}}
    orch.deploy_encounters.assert_not_awaited()                   # deploy_to_foundry already did them
    assert orch.enrich_scenes.await_args.args[2]["scenes"][0]["uuid"] == "Scene.new"
    assert result["deployment"]["encounters"] == [{"name": "New Fight"}]


def test_extend_never_overwrites_an_unreadable_deployment_record(vault, built, monkeypatch):
    path = vault.parent / "campaign_assets" / "camp a" / "deployment_state.json"
    path.write_text('{"scenes": [{"uuid": "Scene.o')
    _, result = _extend(vault, monkeypatch)
    assert path.read_text() == '{"scenes": [{"uuid": "Scene.o'
    assert result["status"] == "error" and "could not be saved" in result["error"]
    assert json.loads((built / "campaign.json").read_text())["scenes"][1]["existing_uuid"] == "Scene.new"


def test_extend_keeps_a_campaign_copy_that_an_older_extension_left_in_the_record(vault, built, monkeypatch):
    path = vault.parent / "campaign_assets" / "camp a" / "deployment_state.json"
    path.write_text(json.dumps({"campaign_data": {"scenes": [{"name": "Misfiled Arc"}]}, "last_arc": 2}))
    _extend(vault, monkeypatch)
    assert _state(vault)["campaign_data"] == {"scenes": [{"name": "Misfiled Arc"}]}


# ── settlements ──────────────────────────────────────────────────────────────

def _build(vault, monkeypatch):
    from world.settlement import Settlement

    class Settlements:
        def __init__(self, llm):
            pass

        async def generate_settlements_from_campaign(self, *a, **kw):
            return {"oak": Settlement(id="oak", name="Oak", region="r", population=9, character="quiet")}

    async def assets(data, *a):
        data["scenes"][0]["background_src"] = "maps/inn.png"
        return {"total_maps": 1, "total_portraits": 0}

    monkeypatch.setattr("campaign.settlement_integration.SettlementIntegration", Settlements)
    monkeypatch.setattr("campaign.map_generator.MapGenerator", lambda **kw: MagicMock(close=AsyncMock()))
    orch = CampaignOrchestrator()
    orch.generate_campaign_data = AsyncMock(return_value={"campaign": {"name": "Camp A"}, "scenes": [{"name": "Inn"}]})
    orch.generate_assets = AsyncMock(side_effect=assets)
    return asyncio.run(orch.build_campaign("p", "Camp A", llm_client=MagicMock(), vault_path=str(vault)))


def test_build_with_a_settlement_keeps_its_art_links(vault, monkeypatch):
    result = _build(vault, monkeypatch)
    saved = json.loads((vault / "Campaigns" / "Camp A" / "campaign.json").read_text())
    assert saved["scenes"][0]["background_src"] == "maps/inn.png"
    assert saved["settlements"]["oak"]["name"] == "Oak"
    assert "save_error" not in result


def test_build_reports_a_failed_final_save(vault, monkeypatch):
    monkeypatch.setattr("campaign.vault.CampaignStore.save", AsyncMock(side_effect=OSError("disk full")))
    result = _build(vault, monkeypatch)
    assert result["save_error"] == "disk full"
    assert any("disk full" in s["message"] for s in result["steps"])


# ── vault files ──────────────────────────────────────────────────────────────

def test_loading_notes_with_the_same_name_keeps_every_original(vault):
    for folder in "AB":
        (vault / folder).mkdir()
        (vault / folder / "notes.md").write_text(f"from {folder}")
    camp = vault / "Camp"
    camp.mkdir()
    (camp / "other.md").write_text("the GM's own")
    (vault / "A" / "other.md").write_text("from A")

    loader = CampaignLoader(vault_path=str(vault))
    files = ["A/notes.md", "B/notes.md", "A/other.md"]
    first = asyncio.run(loader.load_custom_campaign("Camp", files))
    again = asyncio.run(loader.load_custom_campaign("Camp", files))

    assert [(vault / f / "notes.md").read_text() for f in "AB"] == ["from A", "from B"]
    assert (camp / "other.md").read_text() == "the GM's own"
    assert first["linked_files"] == again["linked_files"] == ["notes.md", "notes 2.md", "other 2.md"]
    assert loader._data["notes.md"] == "from A" and loader._data["notes 2.md"] == "from B"


def test_loading_notes_copies_when_links_are_not_supported(vault, monkeypatch):
    (vault / "A").mkdir()
    (vault / "A" / "notes.md").write_text("from A")
    monkeypatch.setattr("pathlib.Path.symlink_to", MagicMock(side_effect=OSError("unsupported")))
    loader = CampaignLoader(vault_path=str(vault))
    for _ in range(2):
        assert asyncio.run(loader.load_custom_campaign("Camp", ["A/notes.md"]))["linked_files"] == ["notes.md"]
    assert (vault / "Camp" / "notes.md").read_text() == "from A"


# ── event retention ──────────────────────────────────────────────────────────

def test_retention_keeps_campaign_memory(tmp_path):
    async def go():
        db = Database(str(tmp_path / "t.db"))
        await db.init()
        old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
        kinds = {v for k, v in vars(ev).items() if k.isupper() and isinstance(v, str)}
        for kind in kinds:
            await db._conn.execute("INSERT INTO events (session_id, campaign, description, type, timestamp) "
                                   "VALUES ('s', 'C', '', ?, ?)", (kind, old))
        await db._conn.commit()
        await db.apply_retention_policy()
        rows = await (await db._conn.execute("SELECT type FROM events")).fetchall()
        await db.close()
        return kinds, {r[0] for r in rows}

    kinds, kept = asyncio.run(go())
    assert kinds - kept == {ev.ACTION_RESOLVED, ev.LEGACY_NOTE}


@pytest.mark.parametrize("module", ["persistence.db", "events", "main"])
def test_modules_import_on_their_own(module):
    """db.py needs the event types, and events/ needs the database: neither may depend on load order."""
    done = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=Path(__file__).parent.parent,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
