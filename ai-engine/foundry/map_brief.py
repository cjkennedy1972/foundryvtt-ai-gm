"""What a human GM sees on the active map that the model otherwise cannot.

Published maps carry their adventure on them: a numbered pin per room, linked
to the text for that room, plus GM-only drawings marking pits and secrets. The
model got none of it and narrated a place with two hidden pits as having none.

read_map fetches it in one call; the render functions turn it into the
GM-only part of a turn's context, sized to where the party is.
"""

import logging
import math
import re
from typing import Any, Dict, List, Optional

from foundry import map_space
from foundry.journal_text import clip, key, place_text, plain_text, room_text, sections

logger = logging.getLogger(__name__)

ROOMS_SHOWN = 3
DOORS_SHOWN = 10
TILES_SHOWN = 8
ROOM_CHARS = 2600
ABOUT_CHARS = 1600
PLAYER_CHARS = 1200

_READ_JS = """
const s = game.scenes.active; if (!s) return null;
const d = s.dimensions, g = s.grid;
const pages = {}, on = q => [...(q.levels ?? [])], dark = s.environment?.darknessLevel ?? 0;
const notes = s.notes.contents.map(n => {
  const p = n.page;
  if (p?.text?.content) pages[p.id] = p.text.content;
  return {label: n.text || p?.name || n.entry?.name || '', x: n.x, y: n.y, page: p?.id ?? null, levels: on(n)};
});
const secrets = s.drawings.contents.filter(q => q.text).map(q => ({
  id: q.id, shown: !q.hidden, elevation: q.elevation, levels: on(q), width: q.shape?.width, height: q.shape?.height,
  text: q.text, x: Math.round(q.x + (q.shape?.width || 0) / 2), y: Math.round(q.y + (q.shape?.height || 0) / 2)}));
const party = s.tokens.contents.filter(t => t.actor?.hasPlayerOwner && t.actor.type === 'character')
  .map(t => ({id: t.id, name: t.name, uuid: t.actor.uuid, x: t._source.x, y: t._source.y,
    width: t._source.width, height: t._source.height, elevation: t._source.elevation, level: t._source.level,
    passive: t.actor.system.skills?.prc?.passive ?? null,
    darkvision: Math.max(0, ...['darkvision', 'blindsight', 'truesight'].map(k => t.actor.system.attributes?.senses?.ranges?.[k] ?? 0)),
    regions: [...(t.regions ?? [])].map(r => ({name: r.name,
      does: r.behaviors.contents.filter(b => !b.disabled).map(b => b.type)}))}));
const walls = s.walls.contents.filter(w => w.move || w.light || w.door)
  .map(w => ({id: w.id, c: w.c, move: w.move, light: w.light, door: w.door, ds: w.ds, levels: on(w)}));
const lights = s.lights.contents.filter(l => !l.hidden && !l.config.negative
    && dark >= (l.config.darkness?.min ?? 0) && dark <= (l.config.darkness?.max ?? 1))
  .map(l => ({x: l.x, y: l.y, bright: l.config.bright, dim: l.config.dim, levels: on(l)}))
  .concat(s.tokens.contents.filter(t => !t.hidden && !t.light?.negative && (t.light?.bright || t.light?.dim)).map(t => ({
    x: t._source.x + t.width * g.size / 2, y: t._source.y + t.height * g.size / 2,
    bright: t.light.bright, dim: t.light.dim, levels: t._source.level ? [t._source.level] : []})));
const sounds = s.sounds.contents.filter(q => !q.hidden && q.path)
  .map(q => ({name: q.name || q.path, x: q.x, y: q.y, radius: q.radius, levels: on(q)}));
const spot = t => ({id: t.id, x: t.x - t.width * (t.texture?.anchorX ?? 0), y: t.y - t.height * (t.texture?.anchorY ?? 0),
  width: t.width, height: t.height, elevation: t.elevation, levels: on(t)});
const active = game.modules.get('monks-active-tiles')?.active ? s.tiles.contents.filter(t => t.flags['monks-active-tiles']?.active) : [];
const traps = s.tiles.contents.filter(t => t.flags['aigm-trap']).map(t => ({...spot(t), name: t.flags['aigm-trap'].name || 'Trap',
  detail: t.flags['monks-active-tiles']?.actions?.find(a => a.action === 'chatmessage')?.data?.text ?? ''}));
const triggers = active.filter(t => !t.flags['aigm-trap']).map(t => ({...spot(t),
  name: t.name || t.flags['monks-active-tiles'].name || 'tile', when: [t.flags['monks-active-tiles'].trigger ?? []].flat(),
  does: (t.flags['monks-active-tiles'].actions ?? []).map(a => a.action)}));
const pcs = [...new Map(game.users.filter(u => u.character && u.role < 4).map(u => [u.character.id, u])).values()]
  .map(u => { const a = u.character, b = a.system.details ?? {}; return {name: a.name, uuid: a.uuid, player: u.name,
    species: typeof b.race === 'string' ? b.race : (b.race?.name ?? ''),
    classes: (a.items?.filter(i => i.type === 'class') ?? []).map(i => `${i.name} ${i.system.levels ?? ''}`.trim()).join(', '),
    trait: b.trait ?? '', ideal: b.ideal ?? '', bond: b.bond ?? '', flaw: b.flaw ?? '', biography: b.biography?.value ?? ''}; });
return {id: s.id, name: s.name, world: game.world.id, grid: {size: g.size, distance: g.distance, units: g.units, type: g.type},
  rect: {x: d.sceneX, y: d.sceneY, width: d.sceneWidth, height: d.sceneHeight},
  darkness: s.environment?.darknessLevel ?? null, globalLight: s.environment?.globalLight?.enabled ?? null,
  tokenVision: s.tokenVision, notes, pages, secrets, party, pcs, walls, lights, sounds, traps, triggers,
  floors: Object.fromEntries((s.levels?.contents ?? []).map(l => [l.id, l.name])),
  weather: s.flags['ai-gm']?.weather ?? null, explored: s.flags['aigm-explored'] ?? {},
  combatants: (game.combat?.combatants.contents ?? []).filter(c => c.sceneId === s.id).map(c => c.tokenId)};
"""


async def read_map(foundry) -> Dict[str, Any]:
    """The active map's grid, bounds, pins, secrets and party. {} when it can't be read."""
    try:
        res = await foundry.execute_js(_READ_JS)
        data = res.get("result") if isinstance(res, dict) else None
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"[Map] Could not read the active map: {e}")
        return {}


def scene_topic(data: Dict[str, Any]) -> str:
    """What the active map is of, for searching lore about it."""
    return re.sub(r"^\s*map\s*[\d.]*\s*:\s*", "", (data or {}).get("name") or "", flags=re.I)


# ─── rendering ────────────────────────────────────────────────────────────

def on_map(data: Dict[str, Any], token: Dict[str, Any]) -> bool:
    """Whether a token's middle lies on the map image. Published maps park spare
    tokens in the padding around it; they are not in the scene."""
    rect = (data or {}).get("rect")
    if not rect:
        return True
    half = ((data.get("grid") or {}).get("size") or 0) / 2
    x = (token.get("x") or 0) + half * (token.get("width") or 1)
    y = (token.get("y") or 0) + half * (token.get("height") or 1)
    return (rect["x"] <= x < rect["x"] + rect["width"]) and (rect["y"] <= y < rect["y"] + rect["height"])


def fighters(data: Dict[str, Any], tokens: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Who a fight on this map involves when nobody has said: the party and
    everyone in view. Not the spare tokens parked beside the map, and nobody
    hidden: an ambusher has to be named, or a whole dungeon would step out."""
    party = {p.get("id") for p in (data or {}).get("party") or []}
    return [t for t in tokens if t.get("id") and on_map(data, t) and (not t.get("hidden") or t["id"] in party)]


async def fight_tokens(foundry) -> List[Dict[str, Any]]:
    """The tokens in Foundry's combat, or those a fight here would involve if it has none yet."""
    tokens = await foundry.get_scene_tokens()
    data = await read_map(foundry)
    combatants = data.get("combatants")
    return [t for t in tokens if t.get("id") in combatants] if combatants else fighters(data, tokens)


def grid_text(data: Dict[str, Any]) -> str:
    grid = data.get("grid") or {}
    if not grid.get("size"):
        return ""
    return f"one grid space = {grid['size']}px = {grid.get('distance', 5):g} {grid.get('units') or 'ft'}"


def _unique(items: List[Dict], *keys: str) -> List[Dict]:
    return list({tuple(i.get(k) for k in keys): i for i in items}.values())


def distance(a: Dict, b: Dict) -> float:
    return math.hypot((a.get("x") or 0) - (b.get("x") or 0), (a.get("y") or 0) - (b.get("y") or 0))


def _difficulty(danger: Dict[str, Any]) -> str:
    skills = " or ".join(n for s, n in (("prc", "Perception"), ("inv", "Investigation"), ("sur", "Survival"))
                         if s in danger["skills"])
    return f"{skills} DC {danger['dc']}" + ("" if danger["passive"] else ", only by searching")


_LIGHT = {"bright": "in bright light", "dim": "in dim light", "dark": "in darkness"}
_REGION_DOES = {
    "modifyMovementCost": "changes how far one can move", "dnd5e.difficultTerrain": "difficult terrain",
    "suppressWeather": "sheltered from the weather", "adjustDarknessLevel": "its own light level",
    "teleportToken": "leads somewhere else", "changeLevel": "leads to another floor", "dnd5e.antimagic": "antimagic",
}


def _standing(data: Dict[str, Any], risks: List[Dict[str, Any]]) -> List[str]:
    """One line per player character: room, height, light, sounds, and the regions they stand in."""
    out, floors, grid = [], data.get("floors") or {}, data.get("grid") or {}
    per_unit = (grid.get("size") or 100) / (grid.get("distance") or 5)
    for pc in data.get("party") or []:
        if not pc.get("name") or not on_map(data, pc):
            continue
        here, level = map_space.centre(data, pc), pc.get("level")
        bits = [map_space.room_of(data, pc)]
        if len(floors) > 1 and level in floors:
            bits.append(f'on the floor "{floors[level]}"')
        if pc.get("elevation"):
            bits.append(f"{abs(pc['elevation']):g} {grid.get('units') or 'ft'} {'up' if pc['elevation'] > 0 else 'down'}")
        light = map_space.light_on(data, pc)
        if light:
            sees = f", with darkvision to {pc['darkvision']:g} ft" if light == "dark" and pc.get("darkvision") else ""
            bits.append(_LIGHT[light] + sees)
        for region in pc.get("regions") or []:
            does = [_REGION_DOES[b] for b in region.get("does") or [] if b in _REGION_DOES]
            bits.append(f'inside "{region["name"]}"' + (f" ({', '.join(does)})" if does else ""))
        heard = {re.sub(r"[-_%\d]+", " ", q["name"].rsplit("/", 1)[-1].rsplit(".", 1)[0]).strip()
                 for q in data.get("sounds") or []
                 if (not q.get("levels") or not level or level in q["levels"])
                 and math.dist(here, (q["x"], q["y"])) <= (q.get("radius") or 0) * per_unit} - {""}
        if heard:
            bits.append("hearing " + ", ".join(sorted(heard)))
        bits += [f"standing on {d['label']}" for d in risks if map_space.steps_on(data, pc, d)]
        if any(bits):
            out.append(f"- {pc['name']}: " + "; ".join(filter(None, bits)))
    return ["Where the characters are:"] + out if out else []


def render_map(data: Dict[str, Any], doors: Optional[List[Dict[str, Any]]] = None) -> str:
    """The map's layout: bounds, scale, light, rooms, the doors nearest the
    party, and secrets. GM eyes only."""
    if not data:
        return ""
    rect = data.get("rect") or {}
    lines = ["## MAP LAYOUT — GM EYES ONLY\n"
             "The players see the picture, not this list. Never say a room code, a coordinate or a "
             "secret aloud; let play uncover it."]
    if rect:
        lines.append(f"Playable area: x {rect['x']:g} to {rect['x'] + rect['width']:g}, "
                     f"y {rect['y']:g} to {rect['y'] + rect['height']:g}; {grid_text(data)}. North is smaller y.")
    light = []
    if data.get("darkness") is not None:
        light.append(f"darkness {data['darkness']:g}")
    if data.get("globalLight") is not None:
        light.append("lit everywhere" if data["globalLight"] else "lit only by its light sources")
    if data.get("tokenVision") is not None:
        light.append("players see what their token sees" if data["tokenVision"] else "players see the whole map")
    if light:
        lines.append("Light: " + ", ".join(light) + ".")
    pins = _unique([n for n in data.get("notes") or [] if n.get("label")], "label", "x", "y")
    if pins:
        lines.append("Rooms and places: " + "; ".join(
            f"{p['label']} ({p['x']:g}, {p['y']:g})" for p in sorted(pins, key=lambda p: p["label"])))
    party = data.get("party") or []
    if pins and party:
        lines.append("Locations do not establish paths. Keep map markers out of narration. "
                     "Never reveal undiscovered places or infer safe passage from missing walls.")
        for token in party:
            blocked = map_space.blocked_approaches(data, token)
            if blocked:
                lines.append(f"Straight approach blocked for {token.get('name', 'PC')} toward "
                             + ", ".join(dict.fromkeys(blocked)) + ". A detour may exist.")
    near = sorted(doors or [], key=lambda d: min((distance(d, t) for t in party), default=0))[:DOORS_SHOWN]
    if near:
        lines.append(f"Doors{' nearest the party' if party and len(doors) > DOORS_SHOWN else ''}: " + "; ".join(
            f"{'SECRET, not found yet, ' if d.get('secret') else ''}{d['state']} at ({d['x']:g}, {d['y']:g}) "
            f"[door_id: {d['id']}]" for d in near))
    risks = map_space.dangers(data)
    lines += _standing(data, risks)
    unfound = [f"{s['text']} at ({s['x']:g}, {s['y']:g})" for s in _unique(data.get("secrets") or [], "text", "x", "y")
               if not s.get("shown") and not map_space.is_danger(s["text"])]
    # Secret doors are already in the doors above, with the id that opens them.
    unfound += [f"{d['label']} at ({d['at'][0]:g}, {d['at'][1]:g}) [{_difficulty(d)}]" for d in risks
                if not d["known"] and d["kind"] != "door"]
    if unfound:
        lines.append("SECRETS the players have not found: " + "; ".join(unfound))
    found = [f"{d['label']} at ({d['at'][0]:g}, {d['at'][1]:g}){', already sprung' if d['known'] == 'sprung' else ''}"
             for d in risks if d["known"]]
    if found:
        lines.append("Found, so the characters know of it: " + "; ".join(found))
    tiles = [f"{t['name']} at ({t['x'] + t['width'] / 2:g}, {t['y'] + t['height'] / 2:g}): "
             f"on {', '.join(t['when']) or 'trigger'}, {', '.join(t['does'])}"
             for t in data.get("triggers") or [] if t.get("does")]
    if tiles:
        lines.append("Tiles Foundry runs by itself (never do their work a second time): " + "; ".join(tiles[:TILES_SHOWN]))
    rooms = (data.get("explored") or {}).get("rooms") or {}
    been = [p["label"] for p in _unique(pins, "label") if rooms.get(map_space.slug(p["label"]))]
    if been:
        lines.append("Places the party has been: " + "; ".join(been) + ". When they come back to one, say what has "
                     "changed or what they missed, not the whole description again.")
    return "\n".join(lines) if len(lines) > 1 else ""


def render_rooms(data: Dict[str, Any], conversation: str = "") -> str:
    """The adventure's own text for the rooms that matter this turn: the ones
    the conversation names, then those nearest the party."""
    pins = _unique([n for n in (data or {}).get("notes") or [] if n.get("label")], "label")
    pages = (data or {}).get("pages") or {}
    pins = [p for p in pins if p.get("page") in pages]
    if not pins:
        return ""
    said = " " + key(conversation) + " "

    def named(pin: Dict) -> bool:
        name = key(pin["label"].split(":", 1)[-1])
        return bool(name) and f" {name} " in said

    party = data.get("party") or []
    # With nobody on the map yet, the first numbered room is where one enters.
    near = sorted(pins, key=lambda p: (min((distance(p, t) for t in party), default=0), p["label"]))
    # Through a wall, the nearest pin is another room's: the rooms the characters stand in come first.
    inside = {map_space.room_of(data, t) for t in party}
    chosen = _unique([p for p in near if named(p)] + [p for p in near if p["label"] in inside] + near[:2],
                     "label")[:ROOMS_SHOWN]

    out, about = [], {}
    if re.search(r"\b(escape|escaping|evacuate|flee|way out|way down|stairs?|stairwell|exit|trapped|flying down)\b",
                 conversation, re.I):
        # Escape instructions can have their own heading beyond the room excerpt.
        for page_id in dict.fromkeys(p["page"] for p in chosen):
            page = pages[page_id]
            routes = [room_text(page, title) for _, title, *_ in sections(page)
                      if re.match(r"^(escape routes?$|escaping |evacuation$|exits?$)", title)]
            if any(routes):
                out.append("### Escape options (GM only, respect prerequisites)\n" +
                           clip(" ".join(routes), ROOM_CHARS))
                break
    for pin in chosen:
        page = pages[pin["page"]]
        labels = [p["label"] for p in pins if p["page"] == pin["page"]]
        if pin["page"] not in about:
            about[pin["page"]] = clip(place_text(page, labels), ABOUT_CHARS)
            if about[pin["page"]]:
                out.append("### The whole place\n" + about[pin["page"]])
        text = room_text(page, pin["label"])
        if not text and not sections(page):
            text = plain_text(page)
        if text:
            out.append(f"### {pin['label']}\n" + clip(text, ROOM_CHARS))
    if not out:
        return ""
    return ("## ADVENTURE TEXT FOR WHERE THE PARTY IS — GM EYES ONLY\n"
            "The published adventure for this spot. It is the truth of the place: use its details, creatures, "
            "difficulties and treasure instead of inventing. READ ALOUD passages are what the characters see on "
            "arrival: put them in your own words. Everything else stays hidden until play reveals it.\n\n"
            + "\n\n".join(out))


def render_players(data: Dict[str, Any]) -> str:
    """Who the heroes are, so scenes can be aimed at them."""
    out = []
    for pc in (data or {}).get("pcs") or []:
        parts = [f"### {pc.get('name', '?')}" + (
            f" — {' '.join(filter(None, [pc.get('species'), pc.get('classes')]))}"
            if pc.get("species") or pc.get("classes") else "")]
        for field in ("trait", "ideal", "bond", "flaw"):
            text = plain_text(pc.get(field) or "").replace("\n", " ")
            if text:
                parts.append(f"{field.title()}: {clip(text, 400)}")
        story = plain_text(pc.get("biography") or "")
        if story:
            parts.append("Backstory: " + clip(story, PLAYER_CHARS))
        if len(parts) > 1:
            out.append("\n".join(parts))
    if not out:
        return ""
    return ("## THE HEROES\nTie threats, offers and quiet moments to these people. Their feelings and choices "
            "belong to their players.\n\n" + "\n\n".join(out))
