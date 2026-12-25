"""Stage helpers: doors on the current scene.

Imported maps contain exact duplicate door walls (same coordinates), so
callers must act on every wall sharing a coordinate set, not just one.

Positions come from _source: a token's own x and y are mid-animation while it moves.
"""

from __future__ import annotations

import json

_STATE = {0: "closed", 1: "open", 2: "locked"}


async def list_doors(foundry) -> list[dict]:
    """Doors on the active scene, one per distinct coordinate set.

    Returns dicts with id, x, y (midpoint), state, secret.
    """
    js = (
        "const s=canvas?.scene; if(!s) return [];"
        "return s.walls.contents.filter(w=>w.door>0)"
        ".map(w=>({id:w.id,c:w.c,door:w.door,ds:w.ds}));"
    )
    res = await foundry.execute_js(js)
    raw = res.get("result") if isinstance(res, dict) else None
    if not isinstance(raw, list):
        return []
    seen: dict[tuple, dict] = {}
    for w in raw:
        c = w.get("c") or []
        if len(c) != 4:
            continue
        key = tuple(c)
        if key in seen:
            continue
        seen[key] = {
            "id": w.get("id"),
            "x": (c[0] + c[2]) / 2,
            "y": (c[1] + c[3]) / 2,
            "state": _STATE.get(w.get("ds"), "closed"),
            "secret": w.get("door") == 2,
        }
    return list(seen.values())


def door_update_js(door_id, token_id, operation: str) -> str:
    """JS that sets every wall with the target door's coordinates to a state."""
    payload = json.dumps({"doorId": door_id, "tokenId": token_id, "op": operation})
    return f"""
const {{doorId, tokenId, op}} = {payload};
const s = canvas?.scene;
if (!s) return {{ok:false, error:'no active scene'}};
const doors = s.walls.contents.filter(w=>w.door>0);
if (!doors.length) return {{ok:false, error:'no doors on this scene'}};
let target = null;
if (doorId) {{
  target = doors.find(w=>w.id===doorId) || null;
  if (!target) return {{ok:false, error:'no door with id '+doorId}};
}}
if (!target && tokenId) {{
  const wl = tokenId.toLowerCase(), short = wl.split('.').pop();
  const tok = s.tokens.find(t=>t.id===tokenId)
    || s.tokens.find(t=>t.actorId && (t.actorId.toLowerCase()===short || ('actor.'+t.actorId.toLowerCase())===wl))
    || s.tokens.find(t=>t.actor?.uuid && t.actor.uuid.toLowerCase()===wl)
    || s.tokens.find(t=>(t.name||'').toLowerCase()===wl);
  if (!tok) return {{ok:false, error:'token not found'}};
  const gs = s.grid?.size || 100;
  const cx = tok._source.x + tok.width*gs/2, cy = tok._source.y + tok.height*gs/2;
  let best = null, bestD = Infinity;
  for (const w of doors) {{
    const mx=(w.c[0]+w.c[2])/2, my=(w.c[1]+w.c[3])/2;
    const d=(mx-cx)**2+(my-cy)**2;
    if (d<bestD) {{bestD=d; best=w;}}
  }}
  target = best;
}}
if (!target) return {{ok:false, error:'door not found'}};
if (target.door===2 && !doorId) return {{ok:false, error:'secret door must be named by door id'}};
const key = target.c.join(',');
const twins = doors.filter(w=>w.c.join(',')===key);
const ds = {{open:1, close:0, lock:2, unlock:0}}[op];
await s.updateEmbeddedDocuments('Wall', twins.map(w=>({{_id:w.id, ds}})));
return {{ok:true, door_id: target.id, updated: twins.length, state: {{0:'closed',1:'open',2:'locked'}}[ds], secret: target.door===2, x:(target.c[0]+target.c[2])/2, y:(target.c[1]+target.c[3])/2}};
"""
