"""Snapshot and rollback for a campaign restart.

A restart deletes the campaign's Foundry documents before it can redeploy them,
so what play did to them (HP, moved tokens, chronicles) is saved first. The
snapshot is also written to campaign_assets/, so it outlives an engine crash or
a Foundry connection that drops before the rollback can run.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from campaign.vault import CampaignStore

logger = logging.getLogger(__name__)

# Whole scenes travel over the connection; the default reply timeout is too short.
_JS_TIMEOUT = 180.0

# Actors first: scene tokens refer to them.
_COLLECTIONS = """
const collections = {actors: game.actors, journal: game.journal, tables: game.tables,
                     playlists: game.playlists, scenes: game.scenes};
"""


def snapshot_js(uuids: list) -> str:
    """Copy every document a teardown could delete: all that carry an engine flag, plus the UUIDs
    recorded by the last deploy. A superset is safe, because a restore only recreates missing ones."""
    return f"const recorded = new Set({json.dumps(uuids)});" + _COLLECTIONS + """
const out = {};
for (const [label, col] of Object.entries(collections)) {
  out[label] = {
    ids: col.map(d => d.id),
    docs: col.filter(d => d.flags?.["ai-gm"] || d.flags?.["aigm-control-panel"] || recorded.has(d.uuid))
             .map(d => d.toObject()),
  };
}
return {world: game.world.id, collections: out};
"""


def restore_js(snapshot: Dict[str, Any]) -> str:
    """Recreate the snapshot's missing documents under their old ids, then remove what the failed
    deploy added. In that order, so a failure part-way never leaves less than there was."""
    return f"const snap = {json.dumps(snapshot)};" + _COLLECTIONS + """
if (game.world.id !== snap.world) throw new Error("Foundry is serving a different world");
for (const [label, col] of Object.entries(collections)) {
  const missing = snap.collections[label].docs.filter(d => !col.get(d._id));
  if (missing.length) await col.documentClass.createDocuments(missing, {keepId: true, keepEmbeddedIds: true});
  const lost = missing.filter(d => !col.get(d._id));
  if (lost.length) throw new Error(`${lost.length} ${label} could not be restored`);
}
for (const [label, col] of Object.entries(collections)) {
  const before = new Set(snap.collections[label].ids);
  const added = col.filter(d => d.flags?.["ai-gm"] && !before.has(d.id)).map(d => d.id);
  if (added.length) await col.documentClass.deleteDocuments(added);
}
return true;
"""


async def take_backup(store: CampaignStore, foundry_client) -> Dict[str, Any]:
    """Snapshot the campaign's world documents and engine files. Raises if any of it can't be saved."""
    deployment = await store.load_deployment()
    uuids = [item["uuid"] for section in deployment.values() if isinstance(section, list)
             for item in section if isinstance(item, dict) and item.get("uuid")]
    reply = await foundry_client.execute_js(snapshot_js(uuids), _timeout=_JS_TIMEOUT)
    world = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(world, dict) or not world.get("collections"):
        raise RuntimeError("Foundry returned no snapshot of the campaign's documents")

    def _write() -> Dict[str, Any]:
        files = {str(p): p.read_text(encoding="utf-8") if p.exists() else None
                 for p in (store.campaign_file, store.deployment_file)}
        store.assets_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        path = store.assets_dir / f"restart_backup_{stamp}.json"
        path.write_text(json.dumps({"world": world, "files": files}, ensure_ascii=False), encoding="utf-8")
        return {"path": path, "world": world, "files": files}

    return await asyncio.to_thread(_write)


async def restore_backup(backup: Dict[str, Any], foundry_client) -> None:
    """Put the files and world documents back. Raises if the world could not be fully restored."""
    def _write() -> None:
        for name, text in backup["files"].items():
            if text is None:
                Path(name).unlink(missing_ok=True)
            else:
                Path(name).write_text(text, encoding="utf-8")

    await asyncio.to_thread(_write)
    reply = await foundry_client.execute_js(restore_js(backup["world"]), _timeout=_JS_TIMEOUT)
    if not isinstance(reply, dict) or reply.get("result") is not True:
        raise RuntimeError("Foundry did not confirm the restore")


def discard_backup(backup: Dict[str, Any]) -> None:
    """Remove a backup that is no longer needed. A leftover file is harmless, so never raises."""
    try:
        backup["path"].unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"[Restart] Could not remove {backup['path']}: {e}")


def deploy_failures(deployment: Dict[str, Any]) -> list:
    """Names of what a deploy failed to create. deploy_to_foundry catches each failure and still
    reports status 'complete', so the entries are the only place it shows."""
    failed = [str(item.get("name") or item.get("title") or section)
              for section, items in deployment.items() if isinstance(items, list)
              for item in items if isinstance(item, dict) and item.get("status") == "failed"]
    if (deployment.get("prologue") or {}).get("status") == "failed":
        failed.append("prologue")
    return failed
