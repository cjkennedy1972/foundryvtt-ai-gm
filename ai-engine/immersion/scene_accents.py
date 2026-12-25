"""Place authored light and spatial sound cues once on a matching live map."""
import json
import logging
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "campaign_assets" / "atmosphere"
logger = logging.getLogger(__name__)

_APPLY = r"""
const {world, id, profile} = %s;
const s=game.scenes.active;
if (game.world.id!==world || s?.id!==id || s.name!==profile.scene ||
    !s.background.src?.endsWith('/'+profile.background)) return false;
for (const [kind, collection] of [['AmbientLight',s.lights],['AmbientSound',s.sounds]]) {
  const batch=[];
  for (const [i, spec] of (profile[kind]??[]).entries()) {
    const key=kind+'-'+i;
    if (collection.some(d=>d.flags?.['aigm-control-panel']?.accent===key ||
          (d.x===spec.x && d.y===spec.y))) continue;
    if (kind==='AmbientSound') {
      if (!/^ai-gm-soundscapes\/[a-z0-9-]+\.ogg$/.test(spec.path)) continue;
      if (!(await fetch(spec.path,{method:'HEAD'})).ok) continue;
    }
    batch.push({...spec, flags:{'aigm-control-panel':{accent:key}}});
  }
  if (batch.length && game.scenes.active?.id===id) await s.createEmbeddedDocuments(kind,batch);
}
return true;
"""


async def apply_accents(foundry, data):
    world, scene = data.get("world"), data.get("id")
    if not isinstance(world, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", world):
        return
    path = ROOT / f"{world}.json"
    if not path.is_file():
        return
    try:
        profile = json.loads(path.read_text()).get(scene)
        if profile and data.get("name") == profile.get("scene"):
            await foundry.execute_js(_APPLY % json.dumps(dict(world=world, id=scene, profile=profile)))
    except Exception:
        logger.warning("Could not apply scene accents", exc_info=True)
