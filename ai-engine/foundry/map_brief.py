"""What a human GM sees on the active map that the model otherwise cannot.

Published maps carry their adventure on them: a numbered pin per room, linked
to the text for that room, plus GM-only drawings marking pits and secrets. The
model got none of it and narrated a place with two hidden pits as having none.

read_map fetches it in one call; the render functions turn it into the
GM-only part of a turn's context, sized to where the party is.
"""

import html
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ROOMS_SHOWN = 3
DOORS_SHOWN = 10
ROOM_CHARS = 2600
ABOUT_CHARS = 1600
PLAYER_CHARS = 1200

_READ_JS = """
const s = game.scenes.active; if (!s) return null;
const d = s.dimensions, g = s.grid;
const pages = {};
const notes = s.notes.contents.map(n => {
  const p = n.page;
  if (p?.text?.content) pages[p.id] = p.text.content;
  return {label: n.text || p?.name || n.entry?.name || '', x: n.x, y: n.y, page: p?.id ?? null};
});
const secrets = s.drawings.contents.filter(q => q.hidden && q.text).map(q => ({
  text: q.text, x: Math.round(q.x + (q.shape?.width || 0) / 2), y: Math.round(q.y + (q.shape?.height || 0) / 2)}));
const party = s.tokens.contents.filter(t => t.actor?.hasPlayerOwner && t.actor.type === 'character')
  .map(t => ({id: t.id, name: t.name, uuid: t.actor.uuid, x: t._source.x, y: t._source.y}));
const pcs = [...new Map(game.users.filter(u => u.character && u.role < 4).map(u => [u.character.id, u])).values()]
  .map(u => { const a = u.character, b = a.system.details ?? {}; return {name: a.name, uuid: a.uuid, player: u.name,
    species: typeof b.race === 'string' ? b.race : (b.race?.name ?? ''),
    classes: (a.items?.filter(i => i.type === 'class') ?? []).map(i => `${i.name} ${i.system.levels ?? ''}`.trim()).join(', '),
    trait: b.trait ?? '', ideal: b.ideal ?? '', bond: b.bond ?? '', flaw: b.flaw ?? '', biography: b.biography?.value ?? ''}; });
return {name: s.name, grid: {size: g.size, distance: g.distance, units: g.units, type: g.type},
  rect: {x: d.sceneX, y: d.sceneY, width: d.sceneWidth, height: d.sceneHeight},
  darkness: s.environment?.darknessLevel ?? null, globalLight: s.environment?.globalLight?.enabled ?? null,
  tokenVision: s.tokenVision, notes, pages, secrets, party, pcs,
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


# ─── journal text ─────────────────────────────────────────────────────────

def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", html.unescape(text).lower().replace("’", "").replace("'", "")).strip()


def plain_text(markup: str) -> str:
    """Journal HTML as plain text: enrichers reduced to what they display, and
    the boxed text a GM reads aloud marked as such."""
    t = re.sub(r"<figure.*?</figure>", "", markup or "", flags=re.S)
    t = re.sub(r"<(aside|blockquote)\b[^>]*>(.*?)</\1>", r"\nREAD ALOUD: \2\n", t, flags=re.S)
    t = re.sub(r"</(p|h\d|li|tr|div)>|<br\s*/?>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"(?:@|&)\w+\[[^\]]*\]\{([^}]*)\}", r"\1", t)
    t = re.sub(r"\[\[/\w+[^\]]*\]\]\{([^}]*)\}", r"\1", t)
    t = re.sub(r"\[\[/(?:check|save|skill)\s+(\w+)\s+(\d+)[^\]]*\]\]", r"DC \2 \1 check", t)
    t = re.sub(r"\[\[/\w+\s*([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"READ ALOUD:\s+", "READ ALOUD: ", t)
    return "\n".join(line.strip() for line in t.splitlines() if line.strip())


def _sections(page: str) -> List[Tuple[int, str, int, int]]:
    """(heading level, heading key, where its body starts, where the heading starts)."""
    return [(int(m.group(1)), _key(re.sub(r"<[^>]+>", "", m.group(2))), m.end(), m.start())
            for m in re.finditer(r"<h([1-6])\b[^>]*>(.*?)</h\1>", page, re.S)]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def room_text(page: str, label: str) -> str:
    """The part of a journal page about the pin `label`: from its heading to
    the next one of the same rank. "" when the page has no such heading."""
    heads = _sections(page)
    for i, (level, key, body, _start) in enumerate(heads):
        if key == _key(label):
            end = next((s for lv, _k, _b, s in heads[i + 1:] if lv <= level), len(page))
            return plain_text(page[body:end])
    return ""


def place_text(page: str, labels: List[str]) -> str:
    """What the page says about the whole place, ahead of its first room:
    ceilings, light, flooding. "" when the page isn't split into these rooms."""
    keys = {_key(x) for x in labels}
    heads = _sections(page)
    first = next((i for i, h in enumerate(heads) if h[1] in keys), None)
    if first is None:
        return ""
    chapter = next((h for h in reversed(heads[:first]) if h[0] <= 2), None)
    return plain_text(page[chapter[2] if chapter else 0:heads[first][3]])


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
    near = sorted(doors or [], key=lambda d: min((distance(d, t) for t in party), default=0))[:DOORS_SHOWN]
    if near:
        lines.append(f"Doors{' nearest the party' if party and len(doors) > DOORS_SHOWN else ''}: " + "; ".join(
            f"{'SECRET, not found yet, ' if d.get('secret') else ''}{d['state']} at ({d['x']:g}, {d['y']:g}) "
            f"[door_id: {d['id']}]" for d in near))
    secrets = _unique(data.get("secrets") or [], "text", "x", "y")
    if secrets:
        lines.append("SECRETS the players have not found: " + "; ".join(
            f"{s['text']} at ({s['x']:g}, {s['y']:g})" for s in secrets))
    return "\n".join(lines) if len(lines) > 1 else ""


def render_rooms(data: Dict[str, Any], conversation: str = "") -> str:
    """The adventure's own text for the rooms that matter this turn: the ones
    the conversation names, then those nearest the party."""
    pins = _unique([n for n in (data or {}).get("notes") or [] if n.get("label")], "label")
    pages = (data or {}).get("pages") or {}
    pins = [p for p in pins if p.get("page") in pages]
    if not pins:
        return ""
    said = " " + _key(conversation) + " "

    def named(pin: Dict) -> bool:
        name = _key(pin["label"].split(":", 1)[-1])
        return bool(name) and f" {name} " in said

    party = data.get("party") or []
    # With nobody on the map yet, the first numbered room is where one enters.
    near = sorted(pins, key=lambda p: (min((distance(p, t) for t in party), default=0), p["label"]))
    chosen = _unique([p for p in near if named(p)] + near[:2], "label")[:ROOMS_SHOWN]

    out, about = [], {}
    for pin in chosen:
        page = pages[pin["page"]]
        labels = [p["label"] for p in pins if p["page"] == pin["page"]]
        if pin["page"] not in about:
            about[pin["page"]] = _clip(place_text(page, labels), ABOUT_CHARS)
            if about[pin["page"]]:
                out.append("### The whole place\n" + about[pin["page"]])
        text = room_text(page, pin["label"])
        if not text and not _sections(page):
            text = plain_text(page)
        if text:
            out.append(f"### {pin['label']}\n" + _clip(text, ROOM_CHARS))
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
                parts.append(f"{field.title()}: {_clip(text, 400)}")
        story = plain_text(pc.get("biography") or "")
        if story:
            parts.append("Backstory: " + _clip(story, PLAYER_CHARS))
        if len(parts) > 1:
            out.append("\n".join(parts))
    if not out:
        return ""
    return ("## THE HEROES\nTie threats, offers and quiet moments to these people. Their feelings and choices "
            "belong to their players.\n\n" + "\n\n".join(out))
