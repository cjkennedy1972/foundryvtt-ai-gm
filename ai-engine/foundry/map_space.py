"""Where things are on the active map, and what that means for the characters.

Pure functions over what map_brief.read_map returns: which room a token stands in, what light reaches it, which
hidden dangers are close, and whether its character would notice one. Distances are in the map's own units (feet on
every map with rooms); points are canvas pixels.
"""

import math
import re
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from foundry.journal_text import key, room_text
from immersion.ambient import OBSCURING

Point = Tuple[float, float]

ROOM_STEPS = 20         # how many spaces' walk from its pin still counts as a room
NOTICE_FEET = 10        # how close a passive score works when the adventure gives no distance
SEARCH_FEET = 30        # how far a deliberate search reaches
DEFAULT_DC = 15         # the rules' "medium", for a danger whose difficulty the adventure never prints
EXPLORED = "aigm-explored"      # scene flag. Not under "ai-gm": campaign teardown deletes scenes flagged there

# Hidden drawings also hold stage directions ("Once battle starts, …"); only these name something that can hurt.
_DANGER = re.compile(r"\b(pits?|traps?|drop|quicksand|snares?|trip ?wires?|glyphs?|hazards?|chasm|sinkhole|collaps\w*|"
                     r"pressure plates?|spikes?)\b", re.I)
_SKILLS = {"perception": "prc", "prc": "prc", "investigation": "inv", "inv": "inv", "survival": "sur", "sur": "sur"}


def is_danger(text: str) -> bool:
    return bool(_DANGER.search(text))


def slug(text: str) -> str:
    return key(text).replace(" ", "-")


def centre(data: Dict[str, Any], token: Dict[str, Any]) -> Point:
    half = _size(data) / 2
    return ((token.get("x") or 0) + half * (token.get("width") or 1),
            (token.get("y") or 0) + half * (token.get("height") or 1))


def _size(data: Dict) -> float:
    return (data.get("grid") or {}).get("size") or 100


def _pixels(data: Dict, units: float) -> float:
    return units * _size(data) / ((data.get("grid") or {}).get("distance") or 5)


def _in_feet(data: Dict) -> bool:
    return ((data.get("grid") or {}).get("units") or "ft").lower().startswith(("f", "'"))


def _shares_level(thing: Dict, level: Optional[str]) -> bool:
    """Foundry leaves a placeable's levels empty when it is on all of them."""
    return not level or not thing.get("levels") or level in thing["levels"]


# ─── walls ────────────────────────────────────────────────────────────────

def _side(a: Point, b: Point, p: Point) -> float:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _crosses(a: Point, b: Point, wall: Dict) -> bool:
    c, d = (wall["c"][0], wall["c"][1]), (wall["c"][2], wall["c"][3])
    # A line through a wall's end counts as blocked, or it would slip through corners.
    return _side(c, d, a) * _side(c, d, b) < 0 and _side(a, b, c) * _side(a, b, d) <= 0


def _walls(data: Dict, stops: str, level: Optional[str], open_doors: bool = True) -> List[Dict]:
    """Walls that stop `stops` ("move" or "light"); an open door does not, unless open_doors is False."""
    return [w for w in data.get("walls") or [] if _shares_level(w, level) and (
        w.get("door") and not open_doors
        or w.get(stops) and not (w.get("door") and w.get("ds") == 1))]


def _clear(walls: List[Dict], a: Point, b: Point) -> bool:
    return not any(_crosses(a, b, w) for w in walls)


def blocked_approaches(data: Dict, token: Dict) -> List[str]:
    """Only rule out straight approaches. A clear ray does not establish a walkable route."""
    level = token.get("level")
    walls = _walls(data, "move", level)
    start = centre(data, token)
    return [pin["label"] for pin in data.get("notes") or []
            if pin.get("label") and _shares_level(pin, level)
            and not _clear(walls, start, (pin["x"], pin["y"]))]


def _visible(walls: List[Dict], a: Point, b: Point) -> bool:
    """Foundry's "limited" walls (10: rubble, tree lines) let sight and light past one of them, not two."""
    crossed = [w["light"] for w in walls if _crosses(a, b, w)]
    return len(crossed) <= 1 and all(kind == 10 for kind in crossed)


# ─── rooms ────────────────────────────────────────────────────────────────

def room_of(data: Dict[str, Any], token: Dict[str, Any]) -> str:
    """The label of the room `token` stands in: the nearest pin on foot without going through a doorway. ""
    in a corridor, or on a map without pins."""
    level = token.get("level")
    pins = [n for n in data.get("notes") or [] if n.get("label") and _shares_level(n, level)]
    if not pins:
        return ""
    size, start = _size(data), centre(data, token)
    walls: Dict[Tuple[int, int], List[Dict]] = {}

    def cell(x: float, y: float) -> Tuple[int, int]:
        return round((x - start[0]) / size), round((y - start[1]) / size)

    def point(at: Tuple[int, int]) -> Point:
        return start[0] + at[0] * size, start[1] + at[1] * size

    for w in _walls(data, "move", level, open_doors=False):
        (x1, y1), (x2, y2) = cell(*w["c"][:2]), cell(*w["c"][2:])
        for i in range(min(x1, x2), max(x1, x2) + 1):
            for j in range(min(y1, y2), max(y1, y2) + 1):
                walls.setdefault((i, j), []).append(w)

    rect = data.get("rect")

    def outside(p: Point) -> bool:
        return bool(rect) and not (rect["x"] <= p[0] <= rect["x"] + rect["width"]
                                   and rect["y"] <= p[1] <= rect["y"] + rect["height"])

    # On a map counted in miles a space is a day's walk, so only the pin's own surroundings are the place.
    steps = ROOM_STEPS if _in_feet(data) else 1
    seen, queue, best = {(0, 0)}, deque([((0, 0), 0)]), None
    while queue:
        at, depth = queue.popleft()
        if best and depth > best[0]:
            break
        here = point(at)
        for pin in pins:
            spot = (pin["x"], pin["y"])
            away = math.dist(here, spot)
            if away <= size and _clear([w for i in (-1, 0, 1) for j in (-1, 0, 1)
                                        for w in walls.get((at[0] + i, at[1] + j), ())], here, spot):
                rank = (depth, math.dist(start, spot), pin["label"])
                best = min(best or rank, rank)
        if depth == steps:
            continue
        for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            to = (at[0] + di, at[1] + dj)
            if to not in seen and not outside(point(to)) and _clear(walls.get(at, []) + walls.get(to, []), here, point(to)):
                seen.add(to)
                queue.append((to, depth + 1))
    return best[2] if best else ""


# ─── light ────────────────────────────────────────────────────────────────

def light_on(data: Dict[str, Any], token: Dict[str, Any]) -> str:
    """"bright", "dim" or "dark" where `token` stands; "" when the map was never lit, so nothing can be said."""
    return _light_at(data, centre(data, token), token.get("level"))


def _light_at(data: Dict, at: Point, level: Optional[str]) -> str:
    darkness, lights = data.get("darkness") or 0, data.get("lights") or []
    found = "dark"
    if data.get("tokenVision") is False or data.get("globalLight"):
        if darkness < 0.25:
            return "bright"
        if darkness < 0.75:
            found = "dim"
    elif not lights and not darkness:
        return ""
    walls = _walls(data, "light", level)
    for light in lights:
        spot = (light["x"], light["y"])
        away = math.dist(at, spot)
        if away > _pixels(data, max(light.get("dim") or 0, light.get("bright") or 0)):
            continue
        if _shares_level(light, level) and _visible(walls, at, spot):
            if (light.get("bright") or 0) > 0 and away <= _pixels(data, light["bright"]):
                return "bright"
            found = "dim"
    return found


# ─── dangers ──────────────────────────────────────────────────────────────

def _printed(data: Dict, label: str, at: Point) -> Dict[str, Any]:
    """What the adventure says about noticing `label`, from the nearest room whose text mentions it."""
    pages, name = data.get("pages") or {}, key(label)
    for pin in sorted((n for n in data.get("notes") or [] if n.get("page") in pages),
                      key=lambda n: math.dist(at, (n["x"], n["y"]))):
        for line in room_text(pages[pin["page"]], pin["label"]).splitlines():
            if name not in key(line):
                continue
            within = re.search(r"within (\d+) f", line, re.I)
            out = {"within": int(within.group(1))} if within else {}
            passive = re.search(r"\bpassive\b[^.\d]{0,60}?(\d+)", line, re.I)
            if passive:
                return {**out, "dc": int(passive.group(1))}
            for check in re.finditer(r"\bDC (\d+)([^.]{0,90})", line):
                skills = {_SKILLS[w] for w in re.findall(r"[a-z]+", check.group(2).lower()) if w in _SKILLS}
                if skills:
                    return {**out, "dc": int(check.group(1)), "skills": skills, "passive": False}
    return {}


def dangers(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every hidden danger and secret door on the map: key, label, rectangle, how hard it is to notice, and
    whether the party already knows of it ("found", "sprung" or "")."""
    out: Dict[str, Dict[str, Any]] = {}
    known = (data.get("explored") or {}).get("dangers") or {}

    def add(kind: str, label: str, thing: Dict, x: float, y: float, w: float, h: float, **more):
        name = f"{slug(label)}-{round(x)}-{round(y)}"
        levels = sorted(thing.get("levels") or [])
        elevation = thing.get("elevation") or 0
        if levels or elevation:
            # Keep unlayered ground keys stable. Dots delimit Foundry update paths.
            height = str(elevation).replace(".", "_")
            name += f"-z{height}-" + "-".join(levels)
        if name in out:                         # importers leave exact copies: one danger, several documents
            out[name]["ids"].append(thing.get("id"))
            return
        at = (x + w / 2, y + h / 2)
        out[name] = {
            "key": name, "kind": kind, "label": label, "x": x, "y": y, "width": w, "height": h, "at": at,
            "ids": [thing.get("id")], "levels": thing.get("levels"), "elevation": thing.get("elevation") or 0,
            "within": NOTICE_FEET, "dc": DEFAULT_DC, "skills": {"prc", "inv"}, "passive": True, "detail": "",
            "known": "", **more, **_printed(data, label, at), **({"known": known[name]} if name in known else {})}

    for s in data.get("secrets") or []:
        if is_danger(s["text"]):
            w, h = s.get("width") or _size(data), s.get("height") or _size(data)
            add("drawing", s["text"], s, s["x"] - w / 2, s["y"] - h / 2, w, h,
                known="found" if s.get("shown") else "")
    for t in data.get("traps") or []:
        save = re.search(r"\bDC (\d+)", t.get("detail") or "")
        add("tile", t["name"], t, t["x"], t["y"], t["width"], t["height"], detail=t.get("detail") or "",
            **({"dc": int(save.group(1))} if save else {}))
    for w in data.get("walls") or []:
        if w.get("door") == 2:
            x1, y1, x2, y2 = w["c"]
            add("door", "Secret door", w, min(x1, x2), min(y1, y2), abs(x1 - x2), abs(y1 - y2))
    return list(out.values())


def distance_to(data: Dict, token: Dict, danger: Dict) -> float:
    """From the token's edge to the danger's, in map units; 0 when they touch."""
    x, y = centre(data, token)
    dx = max(danger["x"] - x, 0, x - danger["x"] - danger["width"])
    dy = max(danger["y"] - y, 0, y - danger["y"] - danger["height"])
    gap = math.hypot(dx, dy) - _size(data) * (token.get("width") or 1) / 2
    return max(0.0, gap) * ((data.get("grid") or {}).get("distance") or 5) / _size(data)


def in_reach(data: Dict, token: Dict, danger: Dict, feet: float) -> bool:
    """Whether the token is this close and could see it, but for what hides the danger itself."""
    level = token.get("level")
    if not _in_feet(data) or not _shares_level(danger, level) or distance_to(data, token, danger) > feet:
        return False
    walls = [w for w in _walls(data, "light", level) if w.get("id") not in danger["ids"]]
    return _visible(walls, centre(data, token), danger["at"])


def steps_on(data: Dict, token: Dict, danger: Dict, before: Optional[Point] = None) -> bool:
    """Whether the token stands on the danger, or walked over it on its way from `before`. Flying over is safe."""
    grid = (data.get("grid") or {}).get("distance") or 5
    if (danger["kind"] == "door" or not _in_feet(data) or not _shares_level(danger, token.get("level"))
            or abs((token.get("elevation") or 0) - danger["elevation"]) >= grid):
        return False
    now = centre(data, token)
    path = [now]
    # ponytail: a straight line, so a walk round a corner and back checks only its end. A GM's jump through
    # walls is not a walk. Record Foundry's waypoints if players start dragging long bent paths.
    if before and _clear(_walls(data, "move", token.get("level")), before, now):
        n = max(1, math.ceil(math.dist(before, now) / (_size(data) / 4)))
        path = [(before[0] + (now[0] - before[0]) * i / n, before[1] + (now[1] - before[1]) * i / n)
                for i in range(1, n + 1)]
    return any(danger["x"] <= x < danger["x"] + danger["width"] and danger["y"] <= y < danger["y"] + danger["height"]
               for x, y in path)


def perceived_light(data: Dict, token: Dict, danger: Dict) -> str:
    """Light at the target after applying the observer's vision range."""
    light = _light_at(data, danger["at"], token.get("level"))
    reach = token.get("darkvision") or 0
    if light == "dark" and reach > 0 and distance_to(data, token, danger) <= reach:
        return "dim"
    return light


def notices(data: Dict, token: Dict, danger: Dict) -> bool:
    """Whether the character's passive Perception reveals the danger, by the light and weather they stand in."""
    score = token.get("passive")
    if not danger["passive"] or score is None:
        return False
    light = perceived_light(data, token, danger)
    if light == "dark":
        return False
    sheltered = any("suppressWeather" in (r.get("does") or []) for r in token.get("regions") or [])
    if light == "dim" or (data.get("weather") in OBSCURING and not sheltered):
        score -= 5                              # disadvantage on a passive score
    return score >= danger["dc"]
