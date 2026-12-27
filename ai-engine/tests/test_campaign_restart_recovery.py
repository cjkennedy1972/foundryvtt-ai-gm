"""A campaign restart either completes or leaves the old game as it was.

Real database, tracker, vault files and NPC registry; only Foundry, the teardown and the deploy are faked.
"""

import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from api.deps import ApiError, AppState, ErrorResponse, get_app_state
from api.routes import campaign as routes
from campaign import restart_backup
from npc import persistence as npc_persistence
from npc.goals import Goal
from npc.registry import NPCRegistry
from persistence.db import Database
from state.tracker import GameStateTracker

CAMPAIGN = {"campaign": {"name": "A"}, "scenes": [{"name": "Gate"}], "npcs": [{"name": "Mira"}]}
WORLD = {"world": "w1", "collections": {"actors": {"ids": ["m"], "docs": [{"_id": "m"}]}}}
DEPLOYED = {"scenes": [{"name": "Gate", "status": "created"}], "npcs": [{"name": "Mira", "status": "created"}]}


class Game:
    """One engine with campaign A in play (Mira has an acquired goal) and campaign B on file."""

    def __init__(self, db, store):
        self.db, self.store = db, store
        self.events = []
        self.restore_reply = {"result": True}
        self.snapshot_reply = {"result": WORLD}
        self.teardown_result = {"deleted": {"flag_pass": {"actors": 1}}, "errors": []}
        self.deploy = AsyncMock(side_effect=self._deploy)
        self.state = s = AppState()
        s.db, s.state_tracker = db, GameStateTracker(db)
        s.foundry_client = MagicMock(is_connected=True, execute_js=AsyncMock(side_effect=self._js))
        s.chat_listener = SimpleNamespace(_running=True)
        s.chat_listener.pause = AsyncMock(side_effect=lambda: setattr(s.chat_listener, "_running", False))
        s.chat_listener.resume = AsyncMock(side_effect=lambda: setattr(s.chat_listener, "_running", True))
        s.npc_registry = NPCRegistry()
        s.campaign_loader = MagicMock(current_campaign_name="A")
        s.campaign_loader.register_vault_npcs.side_effect = (
            lambda reg: reg.register_npc(npc_id="Mira", npc_name="Mira", description="authored"))

    async def _js(self, code, _timeout=None):
        if "const recorded" in code:
            self.events.append("snapshot")
            return self.snapshot_reply
        self.events.append("restore")
        return self.restore_reply

    async def _teardown(self, name, client):
        self.events.append("teardown")
        return self.teardown_result

    async def _deploy(self, name, state):
        self.events.append("deploy")
        self.store.campaign_file.write_text("rewritten by deploy")
        self.store.deployment_file.write_text("{}")
        return DEPLOYED

    async def seed(self):
        for name in ("A", "B"):
            await self.db.create_session(f"s-{name}", name)
            await self.db.save_conversation(f"s-{name}", name, "user", "hello")
            reg = NPCRegistry()
            reg.register_npc(npc_id="Mira", npc_name="Mira", description="d").goals.append(
                Goal(description="revenge"))
            await npc_persistence.save(self.db, name, reg)
        await self.db.create_session("s-live", "A")
        self.state.npc_registry.npcs = (await npc_persistence.load(self.db, "A")).npcs
        await self.state.state_tracker.set_campaign("A")
        await self.state.state_tracker.set_scene("Crypt")

    async def restart(self):
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_app_state] = lambda: self.state

        @app.exception_handler(ApiError)
        async def _h(request, exc):
            return JSONResponse(status_code=exc.status, content=ErrorResponse(error=exc.error, code=exc.code).model_dump())

        with patch.object(routes, "_select_campaign_world", AsyncMock(return_value=None)), \
             patch.object(routes, "broadcast_state_update", AsyncMock()), \
             patch.object(routes, "CampaignStore", return_value=self.store), \
             patch.object(routes, "_deploy_campaign_to_world", self.deploy), \
             patch("campaign.prologue.reset_prologue_shown", AsyncMock()), \
             patch("campaign.orchestrator.CampaignOrchestrator",
                   return_value=SimpleNamespace(teardown_campaign=self._teardown)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return await c.post("/api/campaign/restart", json={"campaign_name": "A"})

    def backups(self):
        return list(self.store.assets_dir.glob("restart_backup_*.json"))

    async def assert_old_game_intact(self):
        assert self.store.campaign_file.read_text() == json.dumps(CAMPAIGN)
        assert not self.store.deployment_file.exists()
        assert len(await self.db.get_conversation_history("A")) == 1
        assert await self.db.get_active_session() == "s-live"
        assert (await npc_persistence.load(self.db, "A")).npcs["Mira"].goals
        assert self.state.npc_registry.npcs["Mira"].goals
        assert self.state.state_tracker.state.current_scene == "Crypt"
        assert (await self.db.load_state("game_state"))["current_scene"] == "Crypt"


@pytest_asyncio.fixture
async def game(tmp_path):
    store = routes.CampaignStore("A", vault_path=str(tmp_path / "vault"))
    store.assets_dir = tmp_path / "assets"
    store.assets_dir.mkdir()
    store.deployment_file = store.assets_dir / "deployment_state.json"
    store.folder.mkdir(parents=True, exist_ok=True)
    store.campaign_file.write_text(json.dumps(CAMPAIGN))
    async with Database(str(tmp_path / "t.db")) as db:
        g = Game(db, store)
        await g.seed()
        yield g


@pytest.mark.asyncio
async def test_success_clears_acquired_npc_state_for_this_campaign_only(game):
    r = await game.restart()
    assert r.status_code == 200 and r.json()["sessions_deleted"] == 2
    assert game.events == ["snapshot", "teardown", "deploy"]
    assert (await npc_persistence.load(game.db, "A")).npcs == {}
    assert await game.db.get_conversation_history("A") == []
    assert await game.db.get_active_session() is None
    live = game.state.npc_registry.npcs["Mira"]
    assert live.goals == [] and live.description == "authored"
    assert game.state.state_tracker.state.current_scene != "Crypt"
    assert game.backups() == []
    # Campaign B has an NPC with the same id
    assert (await npc_persistence.load(game.db, "B")).npcs["Mira"].goals
    assert len(await game.db.get_conversation_history("B")) == 1
    assert "A" not in routes._deploys_in_progress


@pytest.mark.asyncio
async def test_another_campaigns_live_state_is_filed_away_not_overwritten(game):
    await game.state.state_tracker.set_campaign("B")
    await game.state.state_tracker.set_scene("Harbour")
    game.state.campaign_loader.current_campaign_name = "B"
    assert (await game.restart()).status_code == 200
    assert game.state.state_tracker.state.campaign == "A"
    assert game.state.npc_registry.npcs == {}
    await game.state.state_tracker.set_campaign("B")
    assert game.state.state_tracker.state.current_scene == "Harbour"
    await game.state.state_tracker.set_campaign("A")
    assert game.state.state_tracker.state.current_scene != "Crypt"


@pytest.mark.parametrize("break_it, status, code", [
    (lambda g: g.store.campaign_file.unlink(), 404, "CAMPAIGN_NOT_FOUND"),
    (lambda g: g.store.campaign_file.write_text("{oops"), 500, "RESTART_FAILED"),
    (lambda g: g.store.campaign_file.write_text('{"campaign": {}}'), 422, "CAMPAIGN_INVALID"),
    (lambda g: setattr(g, "snapshot_reply", {"result": None}), 500, "RESTART_FAILED"),
    (lambda g: routes._deploys_in_progress.add("A"), 409, "DEPLOY_IN_PROGRESS"),
])
@pytest.mark.asyncio
async def test_nothing_is_touched_when_validation_or_backup_fails(game, break_it, status, code):
    break_it(game)
    try:
        r = await game.restart()
    finally:
        routes._deploys_in_progress.discard("A")
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert "teardown" not in game.events and "restore" not in game.events
    assert game.state.chat_listener._running is True
    assert await game.db.get_active_session() == "s-live"
    assert (await npc_persistence.load(game.db, "A")).npcs["Mira"].goals


def _fail_deploy(g):
    g.deploy.side_effect = RuntimeError("/v/secret")


def _fail_one_npc(g):
    g.deploy.side_effect = None
    g.deploy.return_value = {"status": "complete", "npcs": [{"name": "Mira", "status": "failed"}]}


def _fail_teardown(g):
    g.teardown_result = {"deleted": {}, "errors": ["flag_pass: x"]}


def _fail_wipe(g):
    # The last delete of the wipe: everything before it has already run in the transaction.
    real = g.db._conn.execute

    def execute(sql, *a):
        if sql.startswith("DELETE FROM session_info"):
            raise OSError("disk full")
        return real(sql, *a)
    g.db._conn.execute = execute


@pytest.mark.parametrize("break_it", [_fail_deploy, _fail_one_npc, _fail_teardown, _fail_wipe])
@pytest.mark.asyncio
async def test_a_failure_part_way_restores_the_old_game(game, break_it):
    break_it(game)
    r = await game.restart()
    assert r.status_code == 500 and r.json()["code"] == "RESTART_FAILED"
    assert "previous game was restored" in r.json()["error"] and "secret" not in r.text
    assert game.events[-1] == "restore"
    await game.assert_old_game_intact()
    assert game.state.chat_listener._running is True
    assert game.backups() == []


@pytest.mark.asyncio
async def test_a_failed_rollback_keeps_the_backup_file_and_the_history(game):
    _fail_deploy(game)
    game.restore_reply = {"result": None}
    r = await game.restart()
    assert r.status_code == 500 and "could not be fully restored" in r.json()["error"]
    [backup] = game.backups()
    assert backup.name in r.json()["error"]
    saved = json.loads(backup.read_text())
    assert saved["world"] == WORLD
    assert saved["files"][str(game.store.campaign_file)] == json.dumps(CAMPAIGN)
    await game.assert_old_game_intact()
    assert game.state.chat_listener._running is False


@pytest.mark.asyncio
async def test_an_engine_without_a_tracker_or_registry_still_restarts(game):
    game.state.state_tracker = game.state.npc_registry = None
    assert (await game.restart()).json()["status"] == "restarted"
    assert (await npc_persistence.load(game.db, "A")).npcs == {}


@pytest.mark.asyncio
async def test_cleanup_trouble_after_the_wipe_does_not_undo_a_finished_restart(game):
    game.db.close_session = AsyncMock(side_effect=OSError("x"))
    assert (await game.restart()).json()["status"] == "restarted"
    assert "restore" not in game.events


@pytest.mark.asyncio
async def test_restore_puts_an_existing_deployment_file_back(game):
    game.store.deployment_file.write_text('{"npcs": [{"uuid": "Actor.m"}, 3], "status": "complete"}')
    backup = await restart_backup.take_backup(game.store, game.state.foundry_client)
    assert '["Actor.m"]' in game.state.foundry_client.execute_js.await_args.args[0]
    game.store.deployment_file.write_text("{}")
    await restart_backup.restore_backup(backup, game.state.foundry_client)
    assert "Actor.m" in game.store.deployment_file.read_text()


def test_a_backup_that_cannot_be_removed_is_only_logged(caplog):
    path = MagicMock()
    path.unlink.side_effect = PermissionError("denied")
    restart_backup.discard_backup({"path": path})
    assert "denied" in caplog.text


def test_deploy_failures_reads_every_section():
    assert restart_backup.deploy_failures({
        "status": "complete", "npcs": [{"name": "ok", "status": "created"}, {"name": "Mira", "status": "failed"}],
        "quest_logs": [{"title": "Q", "status": "failed"}], "encounters": [{"status": "failed"}],
        "prologue": {"status": "failed"},
    }) == ["Mira", "Q", "encounters", "prologue"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_world_scripts_round_trip_documents():
    """Snapshot, delete and partially redeploy in a stub world, then restore it."""
    js = """
      const doc = (_id, flags = {}, type = 'Actor') =>
        ({id: _id, uuid: `${type}.${_id}`, flags, toObject: () => ({_id, flags})});
      const col = (...docs) => ({docs, get: id => docs.find(d => d.id === id), map: f => docs.map(f),
        filter: f => docs.filter(f), documentClass: {
          createDocuments: async (data, opts) => { if (!opts.keepId) throw 1; docs.push(...data.map(d => doc(d._id, d.flags))); },
          deleteDocuments: async ids => { for (const i of ids) docs.splice(docs.findIndex(d => d.id === i), 1); }}});
      const actors = col(doc('users'), doc('mira', {'ai-gm': {}}), doc('recorded'), doc('kept', {'ai-gm': {}}));
      globalThis.game = {world: {id: 'w'}, actors, journal: col(doc('recap', {'aigm-control-panel': {}})),
                         tables: col(), playlists: col(), scenes: col()};
      const run = code => new (Object.getPrototypeOf(async function(){}).constructor)(code)();
      (async () => {
        const snap = await run(SNAPSHOT);
        const saved = snap.collections.actors.docs.map(d => d._id).join();
        await actors.documentClass.deleteDocuments(['mira', 'recorded']);
        actors.docs.push(doc('new', {'ai-gm': {}}), doc('users-new'));
        await run(RESTORE.replace('"SNAP"', JSON.stringify(snap)));
        console.log(saved + '|' + actors.docs.map(d => d.id).sort().join());
        game.world.id = 'other';
        await run(RESTORE.replace('"SNAP"', JSON.stringify(snap))).catch(e => console.log(e.message));
      })();
    """.replace("SNAPSHOT", json.dumps(restart_backup.snapshot_js(["Actor.recorded"]))).replace(
        "RESTORE", json.dumps(restart_backup.restore_js("SNAP")))
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert out.stdout.splitlines() == [
        "mira,recorded,kept|kept,mira,recorded,users,users-new", "Foundry is serving a different world"], out.stderr


@pytest.mark.asyncio
async def test_restart_refuses_shared_world_before_teardown(game):
    game.state.connected_world = {"id": "w1"}
    with patch("campaign.obsidian_sync.list_campaigns", return_value=[{"name": "B", "world_id": "w1"}]):
        result = await game.restart()
    assert result.status_code == 409 and result.json()["code"] == "SHARED_WORLD"
    assert not game.events
    await game.assert_old_game_intact()
