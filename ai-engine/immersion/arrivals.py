"""Reinforcements arriving on the map, through the Portal module (`portal-lib`).

Portal places the creatures but draws nothing, so the effect players see comes from Sequencer and JB2A. The squares are
chosen here because Portal's own search can put a token on the far side of a wall. Without the modules the creatures
still arrive, just with no effect.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# How creatures arrive: the JB2A effect (all in the free pack), whether it lies under the tokens, and how long it plays
# before they step out. "walk" is an ordinary entrance.
ARRIVALS = {
    "portal": {"file": "jb2a.portals.horizontal.ring", "below": True, "lead": 1200},
    "smoke": {"file": "jb2a.smoke.puff.centered", "below": False, "lead": 400},
    "lightning": {"file": "jb2a.lightning_strike", "below": False, "lead": 400},
    "ground": {"file": "jb2a.ground_cracks", "below": True, "lead": 900},
    "walk": None,
}

_ARRIVE_JS = """
const {uuid, name, count, at, disposition, fx} = %s;
if (!game.scenes.active) return {error: 'there is no active map'};
if (canvas.scene?.id !== game.scenes.active.id) await game.scenes.active.view();
const scene = canvas.scene, size = canvas.grid.size, rect = canvas.dimensions.sceneRect;
const id = uuid?.split('.').pop();
const actor = (id && game.actors.get(id)) || (name && game.actors.find(a => a.name.toLowerCase() === name.toLowerCase()));
if (!actor) return {error: `no actor called '${name ?? uuid}' in this world`};
const proto = actor.prototypeToken, unique = proto.actorLink || actor.hasPlayerOwner;
if (unique && scene.tokens.some(t => t.actorId === actor.id)) {
  return {error: `${actor.name} is already on the map; use move_token`};
}
const side = disposition ?? proto.disposition, many = unique ? 1 : count;
const clamp = (v, low, high) => Math.min(Math.max(v, low), high);
const spot = {x: clamp(at.x, rect.x + size / 2, rect.x + rect.width - size / 2),
              y: clamp(at.y, rect.y + size / 2, rect.y + rect.height - size / 2)};
let effect = false;
if (fx && globalThis.Sequence && globalThis.Sequencer?.Database?.entryExists(fx.file)) {
  try {
    const squares = proto.width + 2 + Math.min(3, Math.floor(many / 2));
    new Sequence().effect().file(fx.file).atLocation(spot).size(squares, {gridUnits: true})
      .belowTokens(fx.below).fadeIn(200).fadeOut(500).play().catch(() => {});
    effect = true;
    await new Promise(r => setTimeout(r, fx.lead));
  } catch (err) { console.warn('[aigm] arrival effect failed', err); }
}
const w = proto.width, h = proto.height, start = canvas.grid.getCenterPoint(spot), corner = canvas.grid.getTopLeftPoint(spot);
const middle = (x, y) => ({x: x + w * size / 2, y: y + h * size / 2});
const isFree = (x, y) => x >= rect.x && y >= rect.y && x + w * size <= rect.x + rect.width
  && y + h * size <= rect.y + rect.height && !scene.tokens.some(t =>
    x < t.x + t.width * size && t.x < x + w * size && y < t.y + t.height * size && t.y < y + h * size)
  && !CONFIG.Canvas.polygonBackends.move.testCollision(start, middle(x, y), {type: 'move', mode: 'any'});
const nearestFree = () => {
  for (let r = 0; r < 12; r++) for (let i = -r; i <= r; i++) for (let j = -r; j <= r; j++) {
    const x = corner.x + i * size, y = corner.y + j * size;
    if (Math.max(Math.abs(i), Math.abs(j)) === r && isFree(x, y)) return {x, y};
  }
  return null;
};
const placed = [], usePortal = game.modules.get('portal-lib')?.active && globalThis.Portal;
for (let n = 0; n < many; n++) {
  const free = nearestFree();
  if (!free) break;
  let made = null;
  if (usePortal) {
    try {
      made = await new Portal().addCreature(actor.uuid, {updateData: {token: {hidden: false, disposition: side}}})
        .setLocation(middle(free.x, free.y)).spawn();
    } catch (err) { console.warn('[aigm] Portal could not place a creature', err); }
  }
  if (!made?.length) {
    const token = await actor.getTokenDocument({...free, hidden: false, disposition: side});
    if (canvas.level?.id) token.updateSource({level: canvas.level.id});
    made = await scene.createEmbeddedDocuments('Token', [token.toObject()]);
  }
  placed.push(...made.map(t => t.id));
}
if (!placed.length) return {error: `there is no room on the map for ${actor.name}`};
return {actor: actor.name, token_ids: placed, disposition: side, effect};
"""


async def arrive(foundry: Any, *, name: Optional[str], uuid: Optional[str], count: int, x: float, y: float,
                 arrival: str, disposition: Optional[int]) -> dict:
    """Bring creatures onto the active map: {actor, token_ids, disposition, effect}, or {error}."""
    res = await foundry.execute_js(_ARRIVE_JS % json.dumps({
        "name": name, "uuid": uuid, "count": count, "at": {"x": x, "y": y},
        "disposition": disposition, "fx": ARRIVALS[arrival],
    }))
    found = res.get("result") if isinstance(res, dict) else None
    if isinstance(found, dict):
        return found
    return {"error": (res.get("error") if isinstance(res, dict) else None) or "Foundry gave no answer"}
