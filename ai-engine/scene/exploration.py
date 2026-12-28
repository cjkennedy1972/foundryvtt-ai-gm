"""What happens as the characters walk around the map.

Foundry reports every token that moves. Once the movement settles, look() works out which room each character has
come to, which hidden dangers they notice in passing and which they blunder into, and changes the ambience to suit
the room. What the party has seen and found is kept on the scene itself, so it survives a restart and stays with
that map. A danger they find is shown to the players: its drawing appears, a secret door becomes a door.

The results wait as "beats" for the GM's next turn (take_beats). on_beat, when set, is called so the GM can speak
up without waiting for a player.
"""

import asyncio
import json
import logging
import re
from collections import deque
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from foundry import map_space
from foundry.map_brief import on_map, read_map
from immersion.soundscape import place_named, play_soundscape

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 0.75   # one drag arrives as several updates

PROMPT = (
    "[THE CHARACTERS HAVE MOVED] Nobody has typed: the players moved their tokens. Play out what is listed under "
    "JUST HAPPENED ON THE MAP, and only that. For a place seen for the first time, give what the characters see on "
    "arrival, one sound or smell, and one detail that invites a closer look, in two to four sentences. For a place "
    "they return to, one sentence on what is different. For a danger that goes off, resolve it now. "
    "Do not move anyone, decide what a character does, or open a new scene."
)

_SAVE_JS = """
const {scene, flags, drawings, doors} = %s;
const s = game.scenes.get(scene); if (!s) return false;

const show = drawings.filter(id => s.drawings.has(id)).map(_id => ({_id, hidden: false}));
if (show.length) await s.updateEmbeddedDocuments('Drawing', show);
const open = doors.filter(id => s.walls.get(id)?.door === 2).map(_id => ({_id, door: 1}));
if (open.length) await s.updateEmbeddedDocuments('Wall', open);
await s.update(flags);
return true;
"""


def _names(names: List[str]) -> str:
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


class Exploration:
    """Follows the party around the active map. `is_playing` says whether a session is running."""

    def __init__(self, foundry: Any, is_playing: Callable[[], Awaitable[Any]]):
        self.foundry = foundry
        self.on_beat: Optional[Callable[[], Awaitable[None]]] = None
        self._is_playing = is_playing
        self.is_gm = lambda message: False
        self._beats: deque = deque()
        self._presented = ()
        self._at: Dict[Tuple[str, str], Tuple[map_space.Point, float, Optional[str]]] = {}     # (scene, token) -> centre, elevation
        self._room: Dict[Tuple[str, str], str] = {}     # the last room each was in; a corridor does not change it
        self._unsaved: Dict[str, Dict[str, Any]] = {}   # scene -> what Foundry refused to store, tried again next time
        self._ambience = ""
        self._lock = asyncio.Lock()
        self._moved = False
        self._watcher: Optional[asyncio.Task] = None
        self._telling: Optional[asyncio.Task] = None
        foundry.subscribe("scene-events", self._on_scene_event)
        foundry.subscribe("chat-events", self._on_chat_event)

    # ─── events ───────────────────────────────────────────────────────────

    async def _on_scene_event(self, envelope: dict) -> None:
        """A token moved or appeared. Returns at once: the event queue must not wait for the map to be read."""
        inner = envelope.get("data") or {}
        inner = inner.get("data") if isinstance(inner.get("data"), dict) else inner
        if inner.get("eventType") not in ("token-update", "token-create"):
            return
        if not await self._is_playing():
            self._at.clear()
            self._room.clear()
            return
        self._moved = True
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        while self._moved:
            self._moved = False
            await asyncio.sleep(SETTLE_SECONDS)
            if self._moved:
                continue
            try:
                if not await self._is_playing():
                    self._at.clear()
                    self._room.clear()
                    continue
                if await self.look() and self.on_beat:
                    if self._telling is None or self._telling.done():
                        self._telling = asyncio.create_task(self._tell())
            except Exception as e:
                logger.error(f"[Explore] Could not follow the party: {e}", exc_info=True)

    async def _tell(self) -> None:
        """Let the GM speak, again if more happened meanwhile, until it leaves the beats for a later turn."""
        waiting = None
        while self._beats and waiting != list(self._beats):
            waiting = list(self._beats)
            try:
                await self.on_beat()
            except Exception as e:
                logger.error(f"[Explore] The GM could not describe what happened: {e}", exc_info=True)

    async def _on_chat_event(self, envelope: dict) -> None:
        """A Perception, Investigation or Survival roll is a search. This runs before the GM's turn for the same
        message, because Foundry's events are handled one after the other."""
        event = envelope.get("data") or {}
        message = event.get("data") or {}
        if message.get("whisper") or message.get("blind") or self.is_gm(message):
            return
        if event.get("eventType") != "create" or not message.get("isRoll") or not message.get("rolls"):
            return
        # dnd5e 6 names the skill in the flavor ("Wisdom (Perception) Check"); older cards carry it in a flag.
        roll = ((message.get("flags") or {}).get("dnd5e") or {}).get("roll")
        skill = (roll.get("skillId") if isinstance(roll, dict) else None) or next(
            (code for word, code in (("perception", "prc"), ("investigation", "inv"), ("survival", "sur"))
             if re.search(rf"\b{word}\b", message.get("flavor") or "", re.I)), None)
        total = message["rolls"][0].get("total")
        if skill in ("prc", "inv", "sur") and isinstance(total, (int, float)) and await self._is_playing():
            await self.searched(message.get("speaker") or {}, skill, total)

    # ─── what the party meets ─────────────────────────────────────────────

    async def arrive(self) -> None:
        """Note where everyone stands on a newly shown map. Only in play: a GM looking through maps between
        sessions must not uncover anything."""
        try:
            if await self._is_playing():
                from immersion.scene_accents import apply_accents
                await apply_accents(self.foundry, await read_map(self.foundry))
                await self.look()
        except Exception as e:
            logger.warning(f"[Explore] Could not look around the new map: {e}")

    async def look(self) -> bool:
        """Catch up with where the characters are now. True when something happened that the GM should tell."""
        async with self._lock:
            data = await read_map(self.foundry)
            scene = data.get("id")
            if not scene:
                return False
            party = [pc for pc in data.get("party") or [] if pc.get("id") and on_map(data, pc)]
            flags: Dict[str, Any] = {}
            met: List[Dict] = []
            told = list(self._beats)
            self._recall(scene, data)

            movers = []
            for pc in party:
                now = (map_space.centre(data, pc), pc.get("elevation") or 0, pc.get("level"))
                before = self._at.get((scene, pc["id"]))
                self._at[(scene, pc["id"])] = now
                if now != before:
                    # A floor transition is an arrival, not a walk across the new floor.
                    if before and before[2] != now[2]:
                        before = (now[0], before[1], before[2])
                    movers.append((pc, before))
            if not movers:
                return False

            self._enter_rooms(data, scene, party, movers, flags)
            risks = [d for d in map_space.dangers(data) if not d["known"]]
            for d in risks:
                near = [pc for pc, before in movers if map_space.in_reach(data, pc, d, d["within"])
                        or before and map_space.steps_on(data, pc, d, before[0])]
                seen_by = next((pc for pc in near if map_space.notices(data, pc, d)), None)
                # Someone already standing there when we started watching has had their fall.
                victims = [pc for pc, before in movers if before and map_space.steps_on(data, pc, d, before[0])]
                if seen_by:
                    self._find(d, "found", flags, met)
                    self._beats.append(
                        f"{seen_by['name']} notices {self._what(d)}, {map_space.distance_to(data, seen_by, d):.0f} ft "
                        "away, before it can do harm. Describe the telltale sign they see, and let them decide.")
                elif victims:
                    self._find(d, "sprung", flags, met)
                    who = _names([f"{pc['name']} [token_id: {pc['id']}]" for pc in victims])
                    self._beats.append(
                        f"{who} stepped on {self._what(d)}, which nobody had noticed. It goes off NOW. Resolve it with "
                        "environmental_save, using the adventure's own save and damage" + self._harm(d) + ".")
            await self._save(scene, flags, met)
            await self._change_ambience(scene, party)
            return list(self._beats) != told

    def _enter_rooms(self, data: Dict, scene: str, party: List[Dict], movers: List[Tuple], flags: Dict) -> None:
        rooms = (data.get("explored") or {}).get("rooms") or {}
        moved = {pc["id"] for pc, _ in movers}
        occupied = {self._room.get((scene, pc["id"])) for pc in party if pc["id"] not in moved}
        entered: Dict[str, List[str]] = {}
        for pc, before in movers:
            room = map_space.room_of(data, pc)
            if not room or room == self._room.get((scene, pc["id"])):
                continue
            self._room[(scene, pc["id"])] = room
            entered.setdefault(room, [])
            if before:                          # the first sight of a token is not an arrival
                entered[room].append(pc["name"])
        for room, names in entered.items():
            visits = rooms.get(map_space.slug(room)) or 0
            if visits and (room in occupied or not names):
                continue                        # joining the others, or simply still there
            flags[f"rooms.{map_space.slug(room)}"] = visits + 1
            if names and not data.get("combatants"):
                self._beats.append(f"{_names(names)} came back to {room}." if visits else
                                   f"{_names(names)} entered {room} for the first time.")

    async def searched(self, speaker: Dict[str, Any], skill: str, total: float) -> List[str]:
        """What a character's search roll turns up around them. The names of what was found."""
        async with self._lock:
            data = await read_map(self.foundry)
            pc = next((p for p in data.get("party") or [] if p.get("id") and (
                p["id"] == speaker.get("token")
                or not speaker.get("token") and speaker.get("actor") and (p.get("uuid") or "").endswith(speaker["actor"])
            )), None)
            if not pc or not data.get("id") or not on_map(data, pc):
                return []
            self._recall(data["id"], data)
            near = [d for d in map_space.dangers(data)
                    if not d["known"] and map_space.in_reach(data, pc, d, map_space.SEARCH_FEET)]
            found = [d for d in near if skill in d["skills"] and total >= d["dc"]
                     and map_space.perceived_light(data, pc, d) != "dark"]
            flags: Dict[str, Any] = {}
            met: List[Dict] = []
            for d in found:
                self._find(d, "found", flags, met)
                self._beats.append(f"{pc['name']}'s search finds {self._what(d)}, "
                                   f"{map_space.distance_to(data, pc, d):.0f} ft away. Tell them what gives it away.")
            if near and not found:
                self._beats.append(f"{pc['name']}'s search found none of the secrets listed near them. Say what they "
                                   "do make out, and do not hint that something was missed.")
            await self._save(data["id"], flags, met)
            return [d["label"] for d in found]

    # ─── telling and remembering ──────────────────────────────────────────

    @staticmethod
    def _what(danger: Dict) -> str:
        return f"{danger['label']} at ({danger['at'][0]:g}, {danger['at'][1]:g})"

    @staticmethod
    def _harm(danger: Dict) -> str:
        if danger["detail"]:
            return f" ({' '.join(danger['detail'].split())})"
        fall = re.search(r"(\d+)\s*(?:ft|feet|foot)\b", danger["label"], re.I)
        if fall:
            return f" (a fall of {fall.group(1)} ft is {min(20, max(1, int(fall.group(1)) // 10))}d6 bludgeoning)"
        return ""

    @staticmethod
    def _find(danger: Dict, how: str, flags: Dict, met: List[Dict]) -> None:
        danger["known"] = how
        flags[f"dangers.{danger['key']}"] = how
        met.append(danger)

    def _recall(self, scene: str, data: Dict) -> None:
        """Add what could not be saved earlier to what the map remembers."""
        explored = data["explored"] = dict(data.get("explored") or {})
        for path, value in self._unsaved.get(scene, {}).get("flags", {}).items():
            kind, name = path.split(".", 1)
            explored[kind] = {**(explored.get(kind) or {}), name: value}

    async def _save(self, scene: str, flags: Dict[str, Any], met: List[Dict]) -> None:
        prior = self._unsaved.get(scene, {})
        flags = {**prior.get("flags", {}), **flags}
        met = prior.get("met", []) + met
        if not flags:
            return
        payload = {
            "scene": scene, "flags": {f"flags.{map_space.EXPLORED}.{k}": v for k, v in flags.items()},
            "drawings": [i for d in met if d["kind"] == "drawing" for i in d["ids"]],
            "doors": [i for d in met if d["kind"] == "door" for i in d["ids"]],
        }
        try:
            res = await self.foundry.execute_js(_SAVE_JS % json.dumps(payload))
            if not (isinstance(res, dict) and res.get("result") is True):
                raise RuntimeError(f"Foundry answered {res!r}")
        except Exception as e:
            logger.warning(f"[Explore] Could not store what the party found, will try again: {e}")
            self._unsaved[scene] = {"flags": flags, "met": met}
        else:
            self._unsaved.pop(scene, None)

    async def _change_ambience(self, scene: str, party: List[Dict]) -> None:
        """Play the room most of the party is in, when its name says what it sounds like."""
        rooms = [r for r in (self._room.get((scene, pc["id"])) for pc in party) if r]
        room = max(rooms, key=rooms.count) if rooms else ""
        kind = place_named(room)
        if kind != self._ambience:
            self._ambience = kind
            await play_soundscape(self.foundry, room=room)

    @property
    def pending(self) -> bool:
        return bool(self._beats)

    def acknowledge(self, results):
        """Only retire presented events whose narration or trap save landed."""
        spoken = False
        saves = []
        for result in results or []:
            if not result.get("success"):
                continue
            if result.get("type") == "narrate":
                spoken = True
            if result.get("type") == "environmental_save":
                try:
                    params = json.loads(result["_audit"]["params"])
                    saves.append(set(params["target_token_ids"]))
                except (KeyError, TypeError, ValueError):
                    continue
        for beat in self._presented:
            if "environmental_save" in beat:
                targets = set(re.findall(r"\[token_id: ([^\]]+)\]", beat))
                match = next((s for s in saves if targets and targets <= s), None)
                if match is None:
                    continue
                saves.remove(match)
            elif not spoken:
                continue
            self._beats.remove(beat)
        self._presented = ()

    def search_feedback(self, name):
        """Present only this character's discoveries, never outstanding hazards or GM instructions."""
        self._presented = tuple(b for b in self._beats if b.startswith(f"{name}'s search "))
        return [b.split(". Tell them")[0] if "search finds " in b else "Nothing additional is apparent."
                for b in self._presented]

    def take_beats(self, *, retain=False) -> str:
        """What happened since the GM last spoke, for one turn's context. Taken once."""
        beats = list(self._beats)
        if retain:
            self._presented = tuple(beats)
        else:
            self._presented = ()
            self._beats.clear()
        if not beats:
            return ""
        return ("## JUST HAPPENED ON THE MAP — GM EYES ONLY\n"
                "The players moved or searched; Foundry has already recorded it. Work it into this turn in your own "
                "words, without coordinates, difficulties or names in this list the characters could not know. Skip "
                "anything you have already described.\n" + "\n".join(f"- {b}" for b in beats))
