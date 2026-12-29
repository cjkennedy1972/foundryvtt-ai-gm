"""
Action executors — each function executes one type of GM action in FoundryVTT.

Each executor receives *validated* arguments from the dispatcher (Pydantic
schemas have already ensured correct types, ranges, and field names).
"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional

from foundry.client import FoundryClient
from foundry.roll_request import roll_link
from foundry.map_brief import fighters, on_map, read_map
from foundry.turn_context import creatures_named
from config import settings
from immersion.arrivals import arrive
from immersion.cinema import CinemaDirector, reading_time
from immersion.languages import tongue
from immersion.soundscape import NONE, PLACES, play_soundscape
from immersion.weather_fx import show_weather
from tts import playback as tts_playback
from utils.tasks import spawn

logger = logging.getLogger(__name__)


# Re-exported from executors_shared so the split modules and this one share
# one definition, and every existing `from actions.executors import ...`
# keeps resolving.
from actions.executors_shared import (  # noqa: F401
    ExecutionError,
    _extract_token_id,
    _require,
)
from actions.generation_actions import (  # noqa: F401
    _resolve_scene_dimensions,
    execute_generate_encounter,
    execute_generate_npc,
    execute_generate_quest,
    execute_generate_treasure,
)
from actions.media_actions import (  # noqa: F401
    _resolve_sound_src,
    execute_play_music,
    execute_play_sound,
)
from actions.system_actions import (  # noqa: F401
    execute_execute_js,
    execute_execute_macro,
    execute_pause_game,
    execute_resume_game,
)
from actions.stage_actions import (  # noqa: F401
    execute_focus_camera,
    execute_play_effect,
    execute_set_door,
    execute_show_image,
)


def _require_foundry_connected(foundry: FoundryClient):
    """Ensure Foundry client is connected before executing action."""
    _require(
        foundry and foundry.is_connected,
        "Foundry is not connected — cannot execute action. Check the connection."
    )


async def _notify_scene_change(app_state, scene_name: str) -> None:
    """Tell SceneAwareness the scene changed after a programmatic switch.

    The scene-switch actions activate the Foundry scene directly, so we update
    awareness here rather than waiting on a Foundry scene-event round-trip — that
    event is not reliably emitted for scene.activate() from the headless client
    (and its payload key differs from what the handler reads), which left the
    scene cache empty all session. on_scene_change is idempotent (it no-ops when
    already on the scene), so this is safe to call on every switch.
    """
    # New scene, new canvas: forget which NPCs were confirmed present.
    reset_action_caches()
    if not (app_state and scene_name and getattr(app_state, "scene_awareness", None)):
        return
    try:
        await app_state.scene_awareness.on_scene_change(scene_name)
    except Exception as e:
        logger.debug(f"[Scene] on_scene_change notify failed: {e}")


async def execute_narrate(text: str, foundry: FoundryClient, source: Optional[str] = None,
                          cinematic: Optional[str] = None) -> dict:
    """Send narration as GM in Foundry chat, then play TTS audio."""
    result = await foundry.chat_message(
        text, speaker=foundry._get_speaker_name(), whisper=[],
        **({"cinematic": cinematic} if cinematic and settings.cinema_enabled else {})
    )
    logger.info(f"[Narrate] {text[:80]}...")

    if tts_playback.is_active():
        spawn(tts_playback.narrate(text, foundry))

    return {"type": "narrate", "result": result}


async def execute_speak(
    npc_name: str, text: str, whisper_to: Optional[str] = None, foundry: FoundryClient = None,
    source: Optional[str] = None, language: Optional[str] = None
) -> dict:
    """Speak as an NPC in Foundry chat, then play TTS audio with NPC-specific voice.

    Refuses to voice a player-owned actor: letting the LLM narrate dialogue
    "as" a PC (1) violates the system prompt's own rule against speaking for
    players and (2) registers that name in ChatListener's AI-controlled-speaker
    set, which then makes the echo guard treat the player's own real chat
    messages (posted under their character's name) as AI echoes and silently
    drop them.

    A line in a language other than Common reaches only the players who know it, in chat, voice and subtitles alike.
    """
    # `is not False` on purpose: None means the lookup failed, and voicing a
    # real PC poisons ChatListener's AI-speaker set (see the docstring above).
    if await _is_player_character(npc_name, foundry) is not False:
        logger.warning(f"[Speak] Refusing to voice player-owned actor '{npc_name}'")
        return {
            "type": "speak", "npc": npc_name, "success": False,
            "error": f"'{npc_name}' is a player character — the GM can't speak for them.",
        }
    whisper_list = [whisper_to] if whisper_to else []
    foreign = await tongue(foundry, npc_name, language)
    tagged = {"language": foreign["key"]} if foreign else {}
    result = await foundry.chat_message(text, speaker=npc_name, whisper=whisper_list, **tagged)
    # Set only when someone at the table does not follow the line; otherwise everyone hears it as usual.
    only = {"only": foreign["understand"]} if foreign and foreign["lost"] else {}
    whisper_note = f" (whisper to {whisper_to})" if whisper_to else ""
    logger.info(f"[{npc_name}{whisper_note}] {text[:80]}...")

    # Scene presence: a speaking NPC should be visible on the canvas, not a
    # disembodied chat voice. Runs in the background so dialogue isn't delayed.
    if not whisper_to:
        spawn(_ensure_npc_presence(npc_name, foundry))

    if not whisper_to and tts_playback.is_active():
        npc_record = tts_playback.get_npc_record(npc_name)
        spawn(tts_playback.speak(text, npc_name, npc_record, foundry, **only))

    # Storyteller's Cinema: the line on screen for everyone, with the NPC's portrait when known. Not for whispers.
    cinema = getattr(foundry, "cinema", None)
    if not whisper_to and isinstance(cinema, CinemaDirector) and settings.cinema_subtitles:
        record = tts_playback.get_npc_record(npc_name) if tts_playback.is_active() else None
        portrait = getattr(record, "portrait", None) or getattr(record, "img", None) or None
        look = {"portrait": portrait if isinstance(portrait, str) else None, "duration_s": reading_time(text)}
        spawn(cinema.say(npc_name, text, **look, **only))
        if only:
            spawn(cinema.say(npc_name, "(speaks in a language you don't know)", **look, only=foreign["lost"]))

    spoken = {"language": foreign["label"]} if foreign else {}
    return {"type": "speak", "npc": npc_name, "result": result, **spoken}


# npc_name(lower) -> loop-time of last presence check; avoids re-querying
# Foundry for every line of a multi-beat dialogue.
_npc_presence_checked: dict = {}
_PRESENCE_RECHECK_SECS = 120.0


def reset_action_caches() -> None:
    """Reset cross-scene/player caches after a world or scene change."""
    global _pc_names_cache, _pc_names_cache_at, _pc_uuid_cache_at, _pc_uuid_cache
    _npc_presence_checked.clear()
    # _pc_names_cache may be None if _is_player_character caught a Foundry
    # failure (it sets the cache to None so a stale empty result is never
    # served). Guard the .clear() so a scene change during a Foundry outage
    # doesn't raise AttributeError and crash every subsequent scene switch.
    if _pc_names_cache is not None:
        _pc_names_cache.clear()
    else:
        _pc_names_cache = set()
    _pc_names_cache_at = 0.0
    _pc_uuid_cache_at = 0.0
    _pc_uuid_cache.clear()
    # Sound cache moved to media_actions with its only reader. Imported here
    # rather than at module scope: media_actions is imported above for the
    # dispatch table, and a top-level import back would be circular.
    from actions import media_actions
    media_actions.reset_sound_cache()


async def _ensure_npc_presence(npc_name: str, foundry: FoundryClient):
    """Reveal the speaking NPC's token, or place one beside the party."""
    from foundry import scripts

    key = npc_name.strip().lower()
    now = asyncio.get_event_loop().time()
    if now - _npc_presence_checked.get(key, float("-inf")) < _PRESENCE_RECHECK_SECS:
        return
    _npc_presence_checked[key] = now
    try:
        res = await foundry.execute_js(scripts.ensure_npc_token(npc_name))
        r = res.get("result") if isinstance(res, dict) else None
        if isinstance(r, dict) and r.get("ok"):
            if r.get("revealed"):
                logger.info(f"[Presence] Revealed token for speaking NPC '{npc_name}'")
            elif r.get("placed"):
                logger.info(f"[Presence] Placed token for speaking NPC '{npc_name}' beside the party")
        else:
            reason = (r or {}).get("reason") if isinstance(r, dict) else res
            logger.debug(f"[Presence] '{npc_name}' not placed: {reason}")
    except Exception as e:
        logger.debug(f"[Presence] check failed for '{npc_name}': {e}")


def _advantage_formula(formula: str, advantage: Optional[bool]) -> str:
    """Rewrite a d20 formula for advantage/disadvantage as a single Foundry roll.

    "1d20+3" -> "2d20kh1+3" (advantage) or "2d20kl1+3" (disadvantage). Returns
    the formula unchanged when advantage is None or it isn't a leading dN term.
    """
    if advantage is None:
        return formula
    import re
    m = re.match(r"\s*(\d*)d(\d+)(.*)", (formula or "").strip(), re.IGNORECASE)
    if not m:
        return formula
    _, faces, rest = m.groups()
    keep = "kh1" if advantage else "kl1"
    return f"2d{faces}{keep}{rest}"


_pc_names_cache: Optional[set] = set()
_pc_names_cache_at: float = 0.0


async def _is_player_character(name: str, foundry: FoundryClient) -> Optional[bool]:
    """True if `name` is a player-owned actor.

    Returns None when Foundry can't be reached. Callers MUST compare against
    False rather than testing truthiness, or a Foundry hiccup silently auto-rolls
    for players (the whole point of the PC-defer pattern). The lookup uses
    get_actors(strict=True): the lenient default swallows transport errors and
    returns [], which made the except branch below unreachable and cached a
    failure as "no PCs exist". The cache is cleared after a failure so the next
    call retries instead of serving that stale empty result.

    Cached for 30s (same TTL as _player_actor_name) so a multi-action turn
    that checks several names doesn't fire one RPC per check.
    """
    global _pc_names_cache, _pc_names_cache_at
    if not name or foundry is None:
        return None
    import time as _t
    now = _t.monotonic()
    # Use the cache if it is fresh and wasn't poisoned by a prior failure
    # (_pc_names_cache is None after a Foundry error — always retry in that case).
    cache_fresh = _pc_names_cache is not None and (now - _pc_names_cache_at) <= 30
    if not cache_fresh:
        try:
            actors = await foundry.get_actors(world_only=True, strict=True)
            _pc_names_cache = {
                a.get("name", "").lower() for a in actors if a.get("has_player_owner")
            }
            _pc_names_cache_at = now
        except Exception:
            # Clear the cache so the next call doesn't serve a stale empty result.
            # An empty cache is "I've checked and there are no PCs", which is wrong
            # when the check actually failed — callers would auto-roll for players.
            _pc_names_cache = None
            _pc_names_cache_at = 0.0
            return None
    # Reaching here means the lookup succeeded (failure returns None above via
    # strict=True), so an empty set is the definite answer "this world has no
    # player-owned actors" — not "don't know". Returning None for it made every
    # NPC roll in a PC-less world defer to a player who does not exist.
    return name.strip().lower() in _pc_names_cache


async def execute_roll(
    formula: str, speaker: str, flavor: Optional[str] = None, advantage: Optional[bool] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Roll dice in Foundry with optional advantage/disadvantage.

    advantage: True for advantage (roll twice, take higher), False for disadvantage
    (roll twice, take lower), None for normal roll.
    """
    # In D&D the players roll their own dice — rolling for them removes the whole
    # point. If this roll is for a player character, defer it: prompt the player
    # to roll instead of auto-rolling. The GM still rolls for NPCs/monsters.
    # `is not False`: on an inconclusive lookup, defer rather than risk rolling
    # a player's dice for them.
    if (
        getattr(settings, "players_roll_own", True)
        and await _is_player_character(speaker, foundry) is not False
    ):
        adv = "" if advantage is None else (
            " with **advantage**" if advantage else " with **disadvantage**"
        )
        why = f" — {flavor}" if flavor else ""
        await foundry.chat_message(
            f"🎲 **{speaker}**, roll `{formula}`{adv}{why}. "
            "(Roll from your sheet, or tell me your result.)",
            speaker="GM",
        )
        logger.info(f"[Roll] Deferred {formula} to player '{speaker}' (players roll their own dice)")
        return {
            "type": "roll", "formula": formula, "speaker": speaker,
            "deferred_to_player": True, "success": True,
        }

    # Advantage/disadvantage as ONE proper Foundry roll (2d20kh1 / 2d20kl1) so
    # Foundry keeps the correct die and the 3D dice addon animates a single
    # roll — rather than two separate silent rolls the addon can't reconcile.
    roll_formula = _advantage_formula(formula, advantage)
    adv_note = "" if advantage is None else (
        " (advantage)" if advantage else " (disadvantage)"
    )
    from utils.chat_html import sanitize_chat_html
    result = await foundry.roll(roll_formula, speaker=speaker, flavor=sanitize_chat_html(flavor) if flavor else flavor)
    total = result.get("total") if isinstance(result, dict) else None
    logger.info(f"[Roll] {roll_formula} by {speaker}{adv_note} → {total if total is not None else result}")

    return {
        "type": "roll", "formula": roll_formula, "speaker": speaker,
        "advantage": advantage, "result": result,
    }


async def _resolve_token_id(identifier: str, foundry: FoundryClient) -> str:
    """Map a token id / actor uuid / name to a real scene token id.

    The LLM frequently passes an actor uuid (e.g. 'Actor.xxx') or a display name
    instead of the scene token id that move_token needs, which Foundry rejects
    with 'Entity not found'. Resolve against the live scene tokens; return the
    original identifier unchanged if nothing matches so the error still surfaces.
    """
    ident = (identifier or "").strip()
    if not ident:
        return ident
    try:
        tokens = await foundry.get_scene_tokens()
    except Exception:
        return ident
    ident_l = ident.lower()
    short = ident.split(".")[-1].lower()
    # 1. Already a real token id — use as-is.
    for t in tokens:
        if str(t.get("id", "")) == ident:
            return ident
    matches = [t for t in tokens if t.get("actorUuid")
               and str(t["actorUuid"]).split(".")[-1].lower() == short]
    if not matches:
        matches = [t for t in tokens if str(t.get("name", "")).lower() == ident_l]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous target {ident!r}. Use a specific target_token_id.")
    return str(matches[0].get("id") or ident) if matches else ident


async def execute_move_token(
    token_id: str, x: float, y: float, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Move a token on the grid.

    foundry.move_token resolves the identifier (token id / actor uuid / actor id
    / name) inside Foundry, so passing the actor uuid the LLM tends to use now
    works instead of failing 'Entity not found'.
    """
    result = await foundry.move_token(token_id, x, y)
    ok = isinstance(result, dict) and result.get("ok")
    logger.info(f"[Move] {token_id} → ({x}, {y}) {'✓ '+str(result.get('name','')) if ok else '✗ '+str(result)}")
    return {"type": "move_token", "token_id": token_id, "result": result, "success": bool(ok)}


async def _resolve_actor_uuid(identifier: str, foundry: FoundryClient) -> Optional[str]:
    """Map a uuid-or-name to a real actor uuid via the live actor list.

    The LLM frequently invents actor UUIDs (or passes a display name), so a
    direct attribute write fails. Resolve against game.actors by exact uuid,
    then by name, then by the trailing id segment. Returns None if nothing
    matches.
    """
    try:
        actors = await foundry.get_actors()
    except Exception:
        return None
    ident = (identifier or "").strip()
    ident_l = ident.lower()
    short = ident.split(".")[-1]
    for a in actors:
        if a.get("uuid") and a["uuid"] == ident:
            return a["uuid"]
    named = [a for a in actors if (a.get("name") or "").lower() == ident_l and ident_l]
    if len(named) > 1:
        raise ValueError(f"Ambiguous target {ident!r}. Use an exact uuid.")
    if named:
        return named[0].get("uuid")
    for a in actors:
        if short and a.get("uuid", "").split(".")[-1] == short:
            return a.get("uuid")
    return None


async def _resolve_hp_target(identifier: str, foundry: FoundryClient) -> Optional[str]:
    """The live actor uuid of the one creature on the scene that `identifier` means, or None if it is not there.

    An unlinked token keeps its own HP, so changing the world actor behind it does nothing on the map.
    Raises ValueError rather than pick between several creatures, or fall back to a world actor for a missing token.
    """
    try:
        creatures = await foundry.get_scene_creatures()
    except Exception as e:
        logger.warning(f"[HP] Could not read the scene's creatures: {e}")
        raise ValueError(f"Could not read the creatures on the map, so HP for '{identifier}' was not changed.") from e
    found = creatures_named(identifier, creatures)
    if len(found) > 1:
        options = "; ".join(
            f"{c['token_id']} ({c.get('name')}, HP {c.get('hp')}/{c.get('max_hp')}{', hidden' if c.get('hidden') else ''})"
            for c in found)
        raise ValueError(f"Ambiguous target '{identifier}': HP was not changed. "
                         f"Set actor_uuid to the token_id of the creature meant: {options}")
    if not found and "token" in identifier.lower().split(".")[:-1]:
        raise ValueError(f"No token on this map matches '{identifier}'; HP was not changed.")
    return found[0]["uuid"] if found else None


async def _apply_hp_once(foundry: FoundryClient, hp_path: str, damage: int, target_uuid: str) -> dict:
    # Foundry reads the path from the actor document, where dnd5e keeps HP under system.attributes.
    path = f"system.attributes.{hp_path}"
    if damage > 0:
        return await foundry.decrease_attribute(path, damage, target_uuid)
    return await foundry.increase_attribute(path, abs(damage), target_uuid)


async def _read_hp(foundry: FoundryClient, actor_uuid: str) -> tuple[Optional[int], Optional[int]]:
    """Read an actor's current and max HP for idempotency verification.

    Returns (value, max). Either element is None when it can't be read (actor
    missing, Foundry hiccup) — callers treat that as 'unknown', not a number.
    Only reflects `hp.value`/`hp.max`; other paths (e.g. temp HP) aren't
    exposed by get_actors, so callers must not verify writes to them here.
    """
    from foundry import scripts

    try:
        if ".Token." in (actor_uuid or ""):
            # A token's own actor is not in the world list; its last segment names the world actor instead.
            res = await foundry.execute_js(scripts.get_hp(actor_uuid))
            sheet = res.get("result") if isinstance(res, dict) else None
            actors = [{**sheet, "uuid": actor_uuid}] if isinstance(sheet, dict) else []
        else:
            actors = await foundry.get_actors(world_only=True)
    except Exception:
        return None, None
    short = (actor_uuid or "").split(".")[-1].lower()
    for a in actors:
        au = str(a.get("uuid", ""))
        if au.lower() == (actor_uuid or "").lower() or au.split(".")[-1].lower() == short:
            def _as_int(v):
                try:
                    return int(v) if v is not None else None
                except (TypeError, ValueError):
                    return None
            return _as_int(a.get("hp")), _as_int(a.get("max_hp"))
    return None, None


async def execute_update_hp(
    actor_uuid: str, damage: int, hp_path: str = "hp.value", foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Apply damage (positive) or healing (negative) to an actor.

    The *hp_path* parameter comes from the validated Pydantic schema and
    has been sanitized to a simple dotted attribute name (no brackets,
    no arbitrary python expressions).

    The target is first matched to a creature on the scene, so damage reaches the
    token's own actor. For anyone not on the scene, if the first write fails —
    usually because the LLM supplied a hallucinated uuid or a display name — the
    actor is resolved against the live actor list and the write is retried once
    with the canonical uuid.
    """
    try:
        on_scene = await _resolve_hp_target(actor_uuid, foundry)
    except ValueError as e:
        return {"type": "update_hp", "actor_uuid": actor_uuid, "damage": damage, "success": False, "error": str(e)}
    target = on_scene or actor_uuid
    # Snapshot HP before the write so a lost reply can be disambiguated: if the
    # Foundry applied the change but the response never arrived, the post-write
    # read shows the expected new value and we report success instead of
    # double-applying (the "transient failure, not retried" path below used to
    # leave the GM to guess whether the damage landed).
    hp_before, _ = await _read_hp(foundry, target)
    try:
        result = await _apply_hp_once(foundry, hp_path, damage, target)
        failed = isinstance(result, dict) and result.get("success") is False
    except Exception as e:
        logger.warning(f"[HP] Write to {target} failed: {e}")
        result, failed = None, True

    if failed:
        resolved = on_scene or await _resolve_actor_uuid(actor_uuid, foundry)
        if not resolved:
            return {
                "type": "update_hp", "actor_uuid": actor_uuid, "damage": damage,
                "success": False,
                "error": (
                    f"No actor matches '{actor_uuid}'. Use an exact uuid from the "
                    "actor list in the context (shown as [uuid: ...])."
                ),
            }
        if resolved == target:
            # The uuid is valid, so the write failed transiently (or the reply
            # was lost). Verify against the live sheet instead of guessing: an
            # HP change is not idempotent, and a blind retry can double-apply.
            hp_after, hp_max = await _read_hp(foundry, target)
            # Only hp.value is snapshottable via get_actors; a write to any
            # other path (e.g. hp.temp) leaves hp.value untouched, so the
            # snapshot can't confirm it — fall back to the conservative result.
            if hp_path == "hp.value" and hp_before is not None and hp_after is not None:
                # Foundry clamps hp.value to [0, max], so the raw subtraction
                # must be clamped too or a killing blow / overheal looks wrong.
                expected = max(0, hp_before - damage)
                if hp_max is not None:
                    expected = min(expected, hp_max)
                if hp_after == expected:
                    logger.info(
                        f"[HP] {target} reply lost but sheet shows {hp_before}→{hp_after} "
                        f"(expected {expected}) — write actually landed; reporting success"
                    )
                    return {
                        "type": "update_hp", "actor_uuid": target, "damage": damage,
                        "success": True, "verified_after_lost_reply": True,
                        "hp_before": hp_before, "hp_after": hp_after,
                    }
                if hp_after == hp_before:
                    # Confirmed no-op — the write genuinely did not land, safe to fail.
                    return {
                        "type": "update_hp", "actor_uuid": actor_uuid, "damage": damage,
                        "success": False,
                        "error": (
                            f"HP update for '{actor_uuid}' failed transiently and did not apply "
                            f"(sheet unchanged at {hp_after}); not retried."
                        ),
                    }
                # Sheet moved but not by `damage` — something else changed HP.
                logger.warning(
                    f"[HP] {target} sheet moved {hp_before}→{hp_after}, expected {expected} "
                    f"after {'damage' if damage > 0 else 'heal'} {abs(damage)} — NOT retrying (possible double-apply)"
                )
                return {
                    "type": "update_hp", "actor_uuid": actor_uuid, "damage": damage,
                    "success": False,
                    "error": (
                        f"HP for '{actor_uuid}' changed by an unexpected amount "
                        f"({hp_before}→{hp_after}, expected {expected}); not retried to avoid double-apply."
                    ),
                }
            # Couldn't read the sheet — fall back to the conservative behavior.
            return {
                "type": "update_hp", "actor_uuid": actor_uuid, "damage": damage,
                "success": False,
                "error": f"HP update for actor uuid '{actor_uuid}' failed transiently; not retried.",
            }
        target = resolved
        # The first write used a name or invented uuid, so hp_before above could not be read
        # and nothing was applied. Read it now, against the real uuid, so this change can be undone.
        hp_before, _ = await _read_hp(foundry, target)
        result = await _apply_hp_once(foundry, hp_path, damage, target)

    if damage > 0:
        logger.info(f"[Damage] {target} took {damage} damage")
    else:
        logger.info(f"[Heal] {target} healed {-damage} HP")
    # Foundry's reply names the exact values it changed; without them, read the sheet.
    changed = ((result.get("results") if isinstance(result, dict) else None) or [{}])[0]
    if changed.get("oldValue") is not None and changed.get("newValue") is not None:
        hp_before, hp_after = changed["oldValue"], changed["newValue"]
    else:
        hp_after, _ = await _read_hp(foundry, target)
    return {"type": "update_hp", "actor_uuid": target, "damage": damage, "result": result,
            "hp_before": hp_before, "hp_after": hp_after}








def _known_player_user_ids(app_state) -> set:
    """Foundry user IDs of currently mapped player-owned actors, or empty if unknown."""
    if not app_state or not app_state.state_tracker:
        return set()
    return set(app_state.state_tracker.state.player_actors.values())


async def execute_whisper(
    player_id: str, message: str, foundry: FoundryClient = None, app_state=None, source: Optional[str] = None
) -> dict:
    """Send a whispered message to a specific player (private message).

    The message is only visible to the specified player_id, not to the whole party.
    Use this for secret information, personal plots, or one-on-one dialogue.

    Foundry accepts any whisper target with no validation — a hallucinated or
    stale player_id (e.g. an actor ID instead of a user ID) creates the message
    but delivers it to no one. An unknown id is reported as a failure; a whisper
    is NEVER downgraded to a public message, since that would leak the secret.
    """
    known_ids = _known_player_user_ids(app_state)
    if known_ids and player_id not in known_ids:
        logger.info(f"[Whisper] '{player_id}' is not a known player user ID; not sending")
        return {
            "type": "whisper", "player_id": player_id, "success": False,
            "error": f"'{player_id}' is not a known player user ID; the whisper was not sent",
        }
    result = await foundry.chat_message(message, speaker="GM", whisper=[player_id])
    logger.info(f"[Whisper] GM → {player_id}: {message[:60]}...")
    return {"type": "whisper", "player_id": player_id, "message": message, "result": result}


async def execute_switch_scene(
    scene_name: str, foundry: FoundryClient = None, app_state=None, source: Optional[str] = None
) -> dict:
    """Change the current scene."""
    result = await foundry.set_active_scene(scene_name)
    logger.info(f"[Scene] Switched to {scene_name}")
    await _notify_scene_change(app_state, scene_name)
    return {"type": "switch_scene", "scene_name": scene_name, "result": result}


async def execute_start_encounter(
    token_ids: Optional[list] = None,
    encounter_name: Optional[str] = None,
    foundry: FoundryClient = None,
    auto_roll_initiative: bool = True,
    app_state=None,
    source: Optional[str] = None,
) -> dict:
    """Begin combat and optionally auto-roll initiative for turn order.

    token_ids is optional — when omitted, the party and everyone in view are
    used. Hidden creatures fight only when named: a published map also carries
    spare tokens parked beside it, hidden bystanders and the foes of other rooms.
    """
    if not token_ids:
        # Fall back to all tokens currently on the scene
        try:
            scene_tokens = await foundry.get_scene_tokens()
            map_data = await read_map(foundry)
            token_ids = [t["id"] for t in fighters(map_data, scene_tokens)]
            party = {p.get("id") for p in map_data.get("party") or []}
            if token_ids and party.issuperset(token_ids) and any(
                    t.get("hidden") and (t.get("disposition") or 0) < 0 and on_map(map_data, t) for t in scene_tokens):
                return {"type": "start_encounter", "success": False, "retry": True, "token_ids": [],
                        "error": "No foe is in view. Give token_ids: the party's and those of the hidden creatures "
                                 "that attack now"}
            if not token_ids:
                logger.error(f"[Combat] WARNING: No tokens found on active scene. Scene has {len(scene_tokens)} entries, but none have IDs.")
                for t in scene_tokens:
                    logger.error(f"  Token: {t.get('name', 'Unknown')}, ID: {t.get('id', 'NO_ID')}, disposition: {t.get('disposition')}")
            else:
                logger.info(f"[Combat] Found {len(token_ids)} tokens on scene for combat")
        except Exception as e:
            logger.error(f"[Combat] Could not fetch scene tokens: {e}", exc_info=True)
            token_ids = []

    if not token_ids:
        logger.error("[Combat] ERROR: Cannot start encounter with 0 tokens. Are there tokens on the scene?")
        return {
            "type": "start_encounter",
            "success": False,
            "error": "No tokens found on active scene. Please add tokens to the scene before starting combat.",
            "token_ids": [],
        }

    # Initiative is rolled as part of start-encounter via the Foundry's rollAll
    # param — there is no separate roll-initiative message type (calling one
    # errored "Unknown message type: roll-initiative" and left combat with no
    # initiative order).
    result = await foundry.start_encounter(
        tokens=token_ids, roll_all=auto_roll_initiative, name=encounter_name
    )
    # Whoever joins the fight steps out of hiding: players cannot fight what they cannot see.
    try:
        await foundry.execute_js(
            f"const s=canvas?.scene;const ids={json.dumps(token_ids)};if(!s)return 0;"
            "const u=ids.filter(id=>s.tokens.get(id)?.hidden).map(id=>({_id:id,hidden:false}));"
            "if(u.length)await s.updateEmbeddedDocuments('Token',u);return u.length;"
        )
    except Exception as e:
        logger.warning(f"[Combat] Could not reveal the combatants: {e}")
    logger.info(
        f"[Combat] Started encounter{f' {encounter_name!r}' if encounter_name else ''} "
        f"with {len(token_ids)} tokens (roll_initiative={auto_roll_initiative})"
    )

    # Sync state_tracker directly rather than waiting on the Foundry's
    # combat-event round trip (_handle_combat_event in chat_listener.py).
    # Confirmed live: combat started and rolled initiative fine in Foundry,
    # but /api/status kept reporting mode="exploration" and
    # /api/combat/status kept reporting running=false with an empty
    # turn_order — the AI's own action never told its own state tracker
    # combat had begun, so it stayed stuck narrating as if in exploration.
    if app_state and getattr(app_state, "state_tracker", None):
        await app_state.state_tracker.set_combat_mode(in_combat=True, turn_order=token_ids)

    return {
        "type": "start_encounter", "success": True, "token_ids": token_ids,
        "encounter_name": encounter_name, "result": result,
    }


async def execute_end_encounter(foundry: FoundryClient = None, app_state=None, source: Optional[str] = None) -> dict:
    """End combat."""
    result = await foundry.end_encounter()
    logger.info("[Combat] Ended encounter")
    if app_state and getattr(app_state, "state_tracker", None):
        await app_state.state_tracker.set_combat_mode(in_combat=False)
    return {"type": "end_encounter", "result": result}


async def execute_prompt_player(
    player_id: str, question: str, foundry: FoundryClient = None, app_state=None, source: Optional[str] = None
) -> dict:
    """Ask a specific player for input, by whisper.

    *player_id* must be a Foundry user ID; the LLM often passes a display name
    or actor ID instead, which Foundry would silently deliver to no one. An
    unknown id, or a whisper Foundry reports as failed, is returned as a
    failure rather than re-posted publicly.
    """
    known_ids = _known_player_user_ids(app_state)
    if known_ids and player_id not in known_ids:
        logger.info(f"[Prompt] '{player_id}' is not a known player user ID; not sending")
        return {
            "type": "prompt_player", "player_id": player_id, "success": False,
            "error": f"'{player_id}' is not a known player user ID; the prompt was not sent",
        }
    result = await foundry.chat_message(question + roll_link(question), speaker=player_id, whisper=[player_id])
    if isinstance(result, dict) and result.get("success") is False:
        logger.info(f"[Prompt] whisper to '{player_id}' failed")
        return {
            "type": "prompt_player", "player_id": player_id, "success": False,
            "error": f"whisper to '{player_id}' failed", "result": result,
        }
    logger.info(f"[Prompt] {question}")
    return {"type": "prompt_player", "player_id": player_id, "result": result}


async def execute_prompt_party(question, foundry, app_state, source=None, advance_on=None):
    return await _decision_prompt("prompt_party", question, foundry, app_state, None, advance_on)


async def execute_prompt_group(question, player_ids, foundry, app_state, source=None, advance_on=None):
    return await _decision_prompt("prompt_group", question, foundry, app_state, player_ids, advance_on)


async def _decision_prompt(kind, question, foundry, app_state, player_ids, advance_on):
    known = _known_player_user_ids(app_state) - {None, ""}
    online = await foundry.execute_js("return game.users.filter(u => u.active && !u.isGM).map(u => u.id)")
    active = online.get("result") if isinstance(online, dict) else None
    if not isinstance(active, list):
        return {"type": kind, "success": False, "error": "Cannot verify online players"}
    known = known.intersection(active)
    ids = set(player_ids) if player_ids is not None else known
    if not ids or not ids <= known or (player_ids is not None and len(ids) < 2):
        return {"type": kind, "success": False, "error": "Invalid decision recipients"}
    if app_state.state_tracker.state.mode == "combat":
        return {"type": kind, "success": False, "error": "Use individual prompts in combat"}
    result = await foundry.chat_message(question, speaker="GM", whisper=sorted(ids) if player_ids else [])
    return {"type": kind, "player_ids": sorted(ids), "advance_on": advance_on, "question": question, "result": result}


async def execute_cast_spell(
    actor_uuid: str, spell_name: str, spell_level: int, ritual: bool = False,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Cast a spell and manage spell slots.

    Spell slots are automatically decremented based on spell level.
    For cantrips (level 0), no spell slots are consumed.

    RAW: starting a new concentration spell ends any concentration the
    caster already had. Checked here (nothing else in the engine tracks
    concentration) so a caster is never narrated as maintaining two
    concentration effects at once.
    """
    from foundry import scripts

    concentration_note = None
    break_after = None
    base_level = None
    try:
        conflict_res = await foundry.execute_js(scripts.get_concentration_conflict(actor_uuid, spell_name))
        info = conflict_res.get("result") if isinstance(conflict_res, dict) else None
        if isinstance(info, dict) and isinstance(info.get("spellLevel"), int):
            base_level = info["spellLevel"]
        if isinstance(info, dict) and info.get("newSpellRequiresConcentration") and info.get("alreadyConcentrating"):
            prev = info.get("concentratingOn") or "their previous spell"
            break_after = prev
            logger.info(f"[Spell] Will break concentration on {prev} IF {spell_name} cast succeeds")
    except Exception as e:
        logger.debug(f"[Spell] Concentration check failed for {spell_name}: {e}")

    # spell_level comes from the LLM: level 0 is free, so it must not undercut the spell's real level.
    if base_level is None:
        from rules.database import SPELLS
        known = SPELLS.get(spell_name.strip().lower())
        if known:
            base_level = known["level"]
    if base_level is not None and (spell_level < base_level or (spell_level == 0 and base_level > 0)):
        return {
            "type": "cast_spell", "spell": spell_name, "level": spell_level, "success": False,
            "error": f"{spell_name} is a level {base_level} spell and cannot be cast at level {spell_level}",
        }

    # Ritual casting must be explicit. A ritual-tagged spell still consumes a
    # slot when cast normally (including in combat).
    is_ritual = False
    if ritual:
        if spell_level == 0:
            return {
                "type": "cast_spell", "spell": spell_name, "level": spell_level,
                "success": False, "error": "Cantrips cannot be cast as rituals",
            }
        try:
            ritual_check = await foundry.check_spell_ritual(actor_uuid, spell_name)
            is_ritual = ritual_check.get("isRitual", False) if isinstance(ritual_check, dict) else False
        except Exception as e:
            logger.debug(f"[Spell] Ritual check failed for {spell_name}: {e}")
        if not is_ritual:
            return {
                "type": "cast_spell", "spell": spell_name, "level": spell_level,
                "ritual": True, "success": False,
                "error": f"{spell_name} is not marked as a ritual spell",
            }

    # Consume a spell slot, unless this is a ritual cast
    result = None
    if is_ritual:
        result = {"success": True, "used": False, "slotUsed": False, "ritual": True}
    elif spell_level == 0:
        # Cantrips cost nothing. Spending "spell0" finds an empty pool (no such slot level
        # exists) and would report every cantrip as cast with no slot left.
        result = {"success": True, "used": False, "slotUsed": False, "cantrip": True}
    else:
        result = await foundry.use_spell_slot(actor_uuid, spell_level)
    # Did the cast happen? A ritual consumes no slot but is still cast;
    # otherwise the slot must actually have come off the sheet.
    #
    # This read `result.get("success", True)` against what use_spell_slot now
    # returns — {ok, used, remaining} from scripts.spend_spell_slot, which has
    # no "success" key — so the default applied and a caster with no slots
    # left counted as having cast. #178 made that path reachable: before it,
    # use_spell_slot sent a message type Foundry rejects, so the whole
    # action raised before reaching here.
    # "used" absent is not the same as used=False: spend_spell_slot always
    # reports it, but a caller stubbing an older shape may not, and a missing
    # key must not silently fail a cast that happened.
    if is_ritual or spell_level == 0:
        cast_happened = True
    elif isinstance(result, dict) and "used" in result:
        cast_happened = bool(result["used"])
    else:
        cast_happened = bool(result)

    if not cast_happened:
        remaining = result.get("remaining") if isinstance(result, dict) else None
        logger.info(f"[Spell] {spell_name} not cast: no level {spell_level} slot left")
        return {
            "type": "cast_spell", "spell": spell_name, "level": spell_level,
            "ritual": is_ritual, "success": False, "result": result,
            "error": (
                f"{actor_uuid} has no level {spell_level} spell slot left"
                + (f" ({remaining} remaining)" if remaining is not None else "")
            ),
        }

    logger.info(f"[Spell] {spell_name} (level {spell_level}) cast by {actor_uuid}")
    # Only break concentration if the cast actually happened — a failed cast
    # should NOT strip an already-concentrated spell from the caster.
    if break_after:
        try:
            await foundry.break_concentration(actor_uuid)
        except Exception as e:
            logger.warning(f"[Spell] break_concentration failed: {e}")
        concentration_note = f"Concentration on {break_after} ends as {spell_name} is cast."
    out = {
        "type": "cast_spell", "spell": spell_name, "level": spell_level,
        "ritual": is_ritual, "result": result,
    }
    if concentration_note:
        out["concentration_note"] = concentration_note
    return out


_pc_uuid_cache: dict = {}
_pc_uuid_cache_at: float = 0.0


class _PlayerLookupFailed(Exception):
    """The player-actor lookup itself failed, so "is this a PC?" is unknown."""


def _lookup_failed_result(kind: str) -> dict:
    return {
        "type": kind, "success": False,
        "error": "Could not verify whether the actor is a player character (Foundry lookup failed); "
                 "not rolling for them. Retry shortly.",
    }


async def _player_actor_name(actor_uuid: str, foundry: FoundryClient) -> Optional[str]:
    """Like _player_actor_name_strict, but a failed lookup reads as "not a player character"."""
    try:
        return await _player_actor_name_strict(actor_uuid, foundry)
    except _PlayerLookupFailed:
        return None


async def _player_actor_name_strict(actor_uuid: str, foundry: FoundryClient) -> Optional[str]:
    """Return the PC's display name if actor_uuid is a player-owned actor, else None.

    Raises _PlayerLookupFailed when the lookup failed with nothing cached, so callers
    that roll dice can refuse instead of auto-rolling for a player (fail closed).

    Matches on full uuid or its short id suffix (LLM sometimes hands back a bare
    actor id instead of the full "Actor.xxx" uuid). Cached ~30s like
    _is_player_character, to avoid a per-check RPC.
    """
    global _pc_uuid_cache, _pc_uuid_cache_at
    if not actor_uuid or foundry is None:
        return None
    import time as _t
    now = _t.monotonic()
    if not _pc_uuid_cache or now - _pc_uuid_cache_at > 30:
        try:
            # strict: the default answers [] on failure, which would read as "nobody here is a player".
            actors = await foundry.get_actors(world_only=True, strict=True)
            _pc_uuid_cache = {
                a.get("uuid", "").lower(): a.get("name", "")
                for a in actors if a.get("has_player_owner") and a.get("uuid")
            }
            _pc_uuid_cache_at = now
        except Exception as e:
            logger.warning("[PC] Could not refresh the player-actor cache; every check will retry until it succeeds", exc_info=True)
            if not _pc_uuid_cache:
                raise _PlayerLookupFailed(str(e)) from e
    key = actor_uuid.strip().lower()
    if key in _pc_uuid_cache:
        return _pc_uuid_cache[key]
    short = key.split(".")[-1]
    for u, name in _pc_uuid_cache.items():
        if u.split(".")[-1] == short:
            return name
    return None


async def execute_skill_check(
    actor_uuid: str, skill: str, dc: int, reason: Optional[str] = None,
    advantage: Optional[bool] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Request a skill check.

    Players roll their own dice — request_skill_check auto-rolls server-side
    (it applies proficiency/expertise/etc. and returns a result directly, no
    player interaction), which silently rolled FOR the player despite the
    docstring's claim otherwise. If actor_uuid is a player-owned character,
    defer to the player instead — same pattern as execute_roll. NPCs/monsters
    still auto-roll via request_skill_check.
    """
    reason_text = f" ({reason})" if reason else ""
    advantage_text = " with advantage" if advantage else (" with disadvantage" if advantage is False else "")

    if getattr(settings, "players_roll_own", True):
        try:
            pc_name = await _player_actor_name_strict(actor_uuid, foundry)
        except _PlayerLookupFailed:
            return _lookup_failed_result("skill_check")
        if pc_name:
            # The reason stays out of it: the GM writes it knowing what is there ("search for hidden pits").
            await foundry.chat_message(
                f"🎲 **{pc_name}**, make a **{skill.title()}** check"
                f"{advantage_text}." + roll_link(skill + " check") + " (Or use Argon or your sheet.)",
                speaker="GM",
            )
            logger.info(
                f"[Skill Check] Deferred {skill} DC {dc} to player '{pc_name}' "
                f"(players roll their own dice)"
            )
            return {
                "type": "skill_check", "skill": skill, "dc": dc, "advantage": advantage,
                "player_name": pc_name, "deferred_to_player": True, "success": True,
            }

    logger.info(f"[Skill Check] {skill} DC {dc}{advantage_text}{reason_text}")
    result = await foundry.request_skill_check(
        actor_uuid, skill, dc, reason=reason, advantage=advantage
    )
    return {
        "type": "skill_check",
        "skill": skill,
        "dc": dc,
        "advantage": advantage,
        "result": result,
    }


async def execute_saving_throw(
    actor_uuid: str, ability: str, dc: int, reason: Optional[str] = None,
    advantage: Optional[bool] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Request an ability saving throw. Same PC-defer pattern as execute_skill_check."""
    reason_text = f" ({reason})" if reason else ""
    advantage_text = " with advantage" if advantage else (" with disadvantage" if advantage is False else "")

    if getattr(settings, "players_roll_own", True):
        try:
            pc_name = await _player_actor_name_strict(actor_uuid, foundry)
        except _PlayerLookupFailed:
            return _lookup_failed_result("saving_throw")
        if pc_name:
            await foundry.chat_message(
                f"🎲 **{pc_name}**, make a **{ability.title()}** saving throw"
                f"{advantage_text}." + roll_link(ability + " saving throw") + " (Or use Argon or your sheet.)",
                speaker="GM",
            )
            logger.info(
                f"[Saving Throw] Deferred {ability} DC {dc} to player '{pc_name}' "
                f"(players roll their own dice)"
            )
            return {
                "type": "saving_throw", "ability": ability, "dc": dc, "advantage": advantage,
                "player_name": pc_name, "deferred_to_player": True, "success": True,
            }

    logger.info(f"[Saving Throw] {ability} DC {dc}{advantage_text}{reason_text}")
    result = await foundry.request_saving_throw(actor_uuid, ability, dc, advantage=advantage)
    outcome = {
        "type": "saving_throw",
        "ability": ability,
        "dc": dc,
        "advantage": advantage,
        "result": result,
    }
    roll = result.get("data") if isinstance(result, dict) else None
    total = roll.get("total") if isinstance(roll, dict) else None
    if isinstance(total, (int, float)) and total < dc:
        # What a bare save is for is unknown, so a legendary creature always resists it.
        spent = await foundry.spend_legendary_resistance(actor_uuid)
        if isinstance(spent, dict) and spent.get("used"):
            outcome["legendary_resistance"] = True
            await foundry.chat_message(
                f"**{spent.get('name') or 'The creature'}** fails the save, but succeeds with **Legendary Resistance**!",
                speaker="GM",
            )
    return outcome


async def get_death_save_status(actor_uuid: str, foundry: FoundryClient) -> Optional[dict]:
    """{hp, isDead, isStable, successes, failures} for actor_uuid, or None on failure.

    Used by combat/loop.py to decide whether a 0-HP creature's turn should
    trigger another death save instead of a normal turn.
    """
    from foundry import scripts
    try:
        res = await foundry.execute_js(scripts.get_death_save_status(actor_uuid))
    except Exception:
        return None
    result = res.get("result") if isinstance(res, dict) else None
    if not isinstance(result, dict) or result.get("hp") is None:
        return None
    return result


async def execute_death_save(
    actor_uuid: str, advantage: Optional[bool] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Request a death saving throw. Same PC-defer pattern as execute_saving_throw —
    players roll their own death saves too, the AI GM doesn't roll for them.
    """
    advantage_text = " with advantage" if advantage else (" with disadvantage" if advantage is False else "")

    if getattr(settings, "players_roll_own", True):
        try:
            pc_name = await _player_actor_name_strict(actor_uuid, foundry)
        except _PlayerLookupFailed:
            return _lookup_failed_result("death_save")
        if pc_name:
            await foundry.chat_message(
                f"💀 **{pc_name}** is dying — make a death saving throw{advantage_text}. "
                "(Roll from your sheet, or tell me your result.)",
                speaker="GM",
            )
            logger.info(f"[Death Save] Deferred to player '{pc_name}' (players roll their own dice)")
            return {
                "type": "death_save", "advantage": advantage, "player_name": pc_name,
                "deferred_to_player": True, "success": True,
            }

    logger.info(f"[Death Save] {actor_uuid}{advantage_text}")
    result = await foundry.request_death_save(actor_uuid, advantage=advantage)
    return {
        "type": "death_save",
        "advantage": advantage,
        "result": result,
    }


async def _rest_actors(actor_uuids: list, rest_fn) -> list:
    """Call rest_fn(actor_uuid) for each id, collecting per-actor outcomes.

    Shared by execute_short_rest/execute_long_rest — one Foundry call per
    actor, errors on one don't stop the rest of the party from resting.
    """
    results = []
    for actor_uuid in actor_uuids:
        try:
            r = await rest_fn(actor_uuid)
            results.append({"actor_uuid": actor_uuid, "result": r, "success": True})
        except Exception as e:
            results.append({"actor_uuid": actor_uuid, "error": str(e), "success": False})
    return results


async def execute_short_rest(actor_uuids: list, foundry: FoundryClient = None, source: Optional[str] = None) -> dict:
    """Short rest for one or more characters — hit dice recovery and class
    feature resets (Warlock Pact Magic recovers here, not on a long rest)
    via the real dnd5e system workflow, not reimplemented per-class here.
    """
    if not actor_uuids:
        return {"type": "short_rest", "success": False, "error": "No actors given to rest", "results": []}
    results = await _rest_actors(actor_uuids, lambda u: foundry.request_short_rest(u))
    ok = sum(1 for r in results if r["success"])
    await foundry.chat_message(
        f"🏕️ The party takes a short rest. ({ok}/{len(actor_uuids)} recovered.)", speaker="GM"
    )
    logger.info(f"[Rest] Short rest for {len(actor_uuids)} actors: {ok} succeeded")
    return {"type": "short_rest", "success": ok == len(actor_uuids), "results": results}


async def execute_long_rest(actor_uuids: list, foundry: FoundryClient = None, source: Optional[str] = None) -> dict:
    """Long rest for one or more characters — full HP, spell slots, hit
    dice, and feature resets via the real dnd5e system workflow.
    """
    if not actor_uuids:
        return {"type": "long_rest", "success": False, "error": "No actors given to rest", "results": []}
    results = await _rest_actors(actor_uuids, lambda u: foundry.request_long_rest(u))
    ok = sum(1 for r in results if r["success"])
    await foundry.chat_message(
        f"🌙 The party settles in for a long rest. ({ok}/{len(actor_uuids)} fully recovered.)", speaker="GM"
    )
    logger.info(f"[Rest] Long rest for {len(actor_uuids)} actors: {ok} succeeded")
    return {"type": "long_rest", "success": ok == len(actor_uuids), "results": results}


async def execute_apply_condition(
    actor_uuid: str, condition: str, duration: Optional[str] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Apply a condition to a creature.

    Conditions can last for specific durations or until removed.
    """
    # Read first, so undo can tell "this action added it" from "it was already there" (removing a
    # condition the character already had would be worse than not undoing). Unreadable means unknown.
    from foundry import scripts
    had_condition = None
    try:
        before = await foundry.execute_js(scripts.condition_present(actor_uuid, condition.lower()))
        inner = before.get("result") if isinstance(before, dict) else None
        if isinstance(inner, dict) and inner.get("ok"):
            had_condition = bool(inner.get("present"))
    except Exception:
        logger.debug("[Condition] could not read the prior state; this change will not be undoable", exc_info=True)

    result = await foundry.apply_condition(actor_uuid, condition, duration)
    logger.info(f"[Condition] Applied {condition} to {actor_uuid} ({duration or 'until removed'})")
    return {
        "type": "apply_condition",
        "actor_uuid": actor_uuid,
        "condition": condition,
        "duration": duration,
        "result": result,
        "had_condition": had_condition,
    }


async def execute_set_exhaustion(
    actor_uuid: str, delta: int, reason: Optional[str] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Adjust exhaustion by delta (clamped 0-6). Exhaustion is a numeric
    attribute in dnd5e 5.x, not a toggleable condition — apply_condition's
    generic status-toggle path can't set it; this writes it directly.
    """
    from foundry import scripts

    res = await foundry.execute_js(scripts.adjust_exhaustion(actor_uuid, delta))
    result = res.get("result") if isinstance(res, dict) else None
    if not (isinstance(result, dict) and result.get("ok")):
        error = (result or {}).get("error", "unknown error") if isinstance(result, dict) else str(res)
        logger.warning(f"[Exhaustion] {actor_uuid} adjustment failed: {error}")
        return {"type": "set_exhaustion", "success": False, "error": error}

    reason_text = f" ({reason})" if reason else ""
    new_level = result["newLevel"]
    if new_level != result["previousLevel"]:
        direction = "gains" if new_level > result["previousLevel"] else "recovers to"
        await foundry.chat_message(
            f"😮‍💨 Exhaustion {direction} level {new_level}{reason_text}.", speaker="GM"
        )
    logger.info(f"[Exhaustion] {actor_uuid}: {result['previousLevel']} → {new_level}{reason_text}")
    return {"type": "set_exhaustion", "success": True, **result}


async def execute_grant_inspiration(
    actor_uuid: str, reason: Optional[str] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Grant Heroic Inspiration to a PC for good roleplay."""
    from foundry import scripts

    res = await foundry.execute_js(scripts.grant_inspiration(actor_uuid))
    result = res.get("result") if isinstance(res, dict) else None
    if not (isinstance(result, dict) and result.get("ok")):
        error = (result or {}).get("error", "unknown error") if isinstance(result, dict) else str(res)
        logger.warning(f"[Inspiration] Grant to {actor_uuid} failed: {error}")
        return {"type": "grant_inspiration", "success": False, "error": error}

    reason_text = f" — {reason}" if reason else ""
    pc_name = await _player_actor_name(actor_uuid, foundry) or actor_uuid
    if not result.get("alreadyHad"):
        await foundry.chat_message(f"✨ **{pc_name}** gains Heroic Inspiration{reason_text}!", speaker="GM")
    logger.info(f"[Inspiration] Granted to {actor_uuid}{reason_text}")
    return {"type": "grant_inspiration", "success": True, **result}


async def execute_passive_check(
    actor_uuid: str, skill: str, dc: int, reason: Optional[str] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Compare a creature's passive skill score against a DC.

    Commonly used for Perception (passive vs DC to spot hidden things).
    Passive score = 10 + skill mod (+ proficiency if trained).
    Used in exploration/downtime; combat typically uses active rolls.
    """
    # Only passive Perception is commonly used; others default to active rolls
    if skill.lower() not in ["perception", "prc"]:
        logger.info(f"[Passive Check] {skill} is not typically passive — recommend active roll")
        return {
            "type": "passive_check",
            "skill": skill,
            "dc": dc,
            "note": f"{skill} is not typically resolved passively — consider using skill_check instead",
        }

    try:
        pass_info = await foundry.get_passive_perception(actor_uuid)
        passive_score = pass_info.get("passivePerception", 10) if isinstance(pass_info, dict) else 10
    except Exception as e:
        logger.warning(f"[Passive Check] Could not calculate passive score: {e}")
        passive_score = 10

    return {
        "type": "passive_check",
        "skill": skill,
        "dc": dc,
        "passive_score": passive_score,
        "success": True,
        "passed": passive_score >= dc,
        "reason": reason,
    }


async def execute_grapple(
    grappler_uuid: str, target_uuid: str, reason: Optional[str] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Attempt to grapple a target. Contested STR (Athletics) check.
    On success, applies grappled condition to target and restrains the grappler.
    On failure, narrate the miss but take no mechanical action.
    """
    try:
        contested_result = await foundry.contested_check(grappler_uuid, target_uuid, "str", "str")
        if "error" in contested_result:
            logger.warning(f"[Grapple] Contested check failed: {contested_result['error']}")
            return {"type": "grapple", "success": False, "error": contested_result["error"]}

        grappler_name = contested_result.get("initiatorName", "Creature")
        target_name = contested_result.get("targetName", "target")
        initiator_roll = contested_result.get("initiatorRoll", 0)
        target_roll = contested_result.get("targetRoll", 0)
        success = contested_result.get("initiatorSuccess", False)

        message = f"🤝 **{grappler_name}** attempts to grapple **{target_name}**! "
        message += f"({grappler_name} rolls {initiator_roll} vs {target_name} rolls {target_roll}) "

        if success:
            message += f"— **Grapple succeeds!** {target_name} is grappled."
            # Apply grappled condition to target
            try:
                await foundry.apply_condition(target_uuid, "grappled")
            except Exception as e:
                logger.debug(f"[Grapple] Could not apply grappled condition: {e}")
        else:
            message += f"— Grapple fails! {target_name} breaks free."

        if reason:
            message += f" ({reason})"

        await foundry.chat_message(message, speaker="GM")
        logger.info(f"[Grapple] {grappler_name} vs {target_name}: {'SUCCESS' if success else 'FAILURE'}")

        return {
            "type": "grapple",
            "grappler": grappler_name,
            "target": target_name,
            "success": success,
            "grappler_roll": initiator_roll,
            "target_roll": target_roll,
        }
    except Exception as e:
        logger.error(f"[Grapple] Exception: {e}", exc_info=True)
        return {"type": "grapple", "success": False, "error": str(e)}


async def execute_attack_with_item(
    attacker_uuid: str, item_name: str, target_token_id: str,
    advantage: bool = False, disadvantage: bool = False,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Resolve a real weapon/spell attack: real dnd5e attack + damage rolls
    (attacker's actual ability/proficiency/bonus, midi-qol-aware so any
    Active Effects factor in), hit determined against the target's real AC,
    damage applied via Foundry's own applyDamage (respects temp HP), one
    chat message posted narrating the result.

    Requires the item to have a real dnd5e 5.x attack Activity — items this
    engine deploys for NPCs (campaign/modules/autoanimations.py,
    campaign/modules/midi_qol.py) have one; a bare narrative "roll" action
    is still the right tool for anything without a real Item behind it.

    advantage/disadvantage can be set from tactical considerations
    (flanking, cover positioning, etc.).
    """
    from foundry import scripts

    if getattr(settings, "players_roll_own", True):
        try:
            pc_name = await _player_actor_name_strict(attacker_uuid, foundry)
        except _PlayerLookupFailed:
            return _lookup_failed_result("attack_with_item")
        if pc_name:
            await foundry.chat_message(
                f"⚔️ **{pc_name}**, make your attack with **{item_name}**. "
                "(Roll from your sheet, or tell me your result.)",
                speaker="GM",
            )
            logger.info(f"[Attack] Deferred {item_name} to player '{pc_name}' (players roll their own dice)")
            return {
                "type": "attack_with_item", "item": item_name,
                "player_name": pc_name, "deferred_to_player": True, "success": True,
            }

    try:
        resolved_target = await _resolve_token_id(target_token_id, foundry)
        res = await foundry.execute_js(
            scripts.resolve_item_attack(attacker_uuid, item_name, resolved_target, advantage=advantage, disadvantage=disadvantage)
        )
    except Exception as e:
        logger.warning(f"[Attack] {item_name} by {attacker_uuid} failed: {e}")
        return {"type": "attack_with_item", "item": item_name, "success": False, "error": str(e)}

    result = res.get("result") if isinstance(res, dict) else None
    if not (isinstance(result, dict) and result.get("ok")):
        error = (result or {}).get("error", "unknown error") if isinstance(result, dict) else str(res)
        logger.warning(f"[Attack] {item_name} by {attacker_uuid} could not resolve: {error}")
        return {"type": "attack_with_item", "item": item_name, "success": False, "error": error}

    logger.info(
        f"[Attack] {item_name}: {'HIT' if result['hit'] else 'miss'} "
        f"({result['attackTotal']} vs AC {result['targetAc']})"
        + (f", {result['damageTotal']} damage to {result.get('targetName', '?')}" if result["hit"] else "")
    )
    return {
        "type": "attack_with_item", "item": item_name, "target_token_id": resolved_target,
        "success": True, **result,
    }


async def _split_targets_by_ownership(target_token_ids: list, foundry: FoundryClient) -> tuple:
    """Resolve target token ids and split into (resolved_ids, auto_resolve_ids, deferred_pc_names).

    Shared by execute_use_save_item and execute_environmental_save:
    player-owned targets are excluded from auto-resolution so they roll
    their own save, same PC-defer convention as execute_roll/execute_skill_check.
    """
    resolved_targets = [await _resolve_token_id(t, foundry) for t in target_token_ids]

    try:
        scene_tokens = await foundry.get_scene_tokens()
    except Exception:
        scene_tokens = []
    token_actor_uuid = {str(t.get("id")): str(t.get("actorUuid", "")) for t in scene_tokens}

    auto_resolve_ids = []
    deferred_names = []
    players_roll_own = getattr(settings, "players_roll_own", True)
    for token_id in resolved_targets:
        if players_roll_own and not scene_tokens:
            # get_scene_tokens answers [] when it fails, so nobody can be shown not to be a player.
            deferred_names.append(token_id)
            continue
        try:
            pc_name = await _player_actor_name_strict(token_actor_uuid.get(token_id, ""), foundry) if players_roll_own else None
        except _PlayerLookupFailed:
            # Unknown whether this is a PC: leave the roll to the player rather than auto-rolling for them.
            pc_name = token_actor_uuid.get(token_id) or token_id
        if pc_name:
            deferred_names.append(pc_name)
        else:
            auto_resolve_ids.append(token_id)

    return resolved_targets, auto_resolve_ids, deferred_names


async def execute_use_save_item(
    caster_uuid: str, item_name: str, target_token_ids: list,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Trigger a save-based item/spell (breath weapon, AoE spell) against
    one or more targets, via the item's real dnd5e "save" Activity.

    Player-owned targets are deferred (told the ability, not auto-rolled)
    same as execute_roll/execute_skill_check/execute_saving_throw; NPC
    targets are resolved for real (see foundry/scripts.py:resolve_item_save).
    """
    from foundry import scripts

    resolved_targets, auto_resolve_ids, deferred_names = await _split_targets_by_ownership(
        target_token_ids, foundry
    )

    try:
        res = await foundry.execute_js(
            scripts.resolve_item_save(caster_uuid, item_name, resolved_targets, auto_resolve_ids)
        )
    except Exception as e:
        logger.warning(f"[SaveItem] {item_name} by {caster_uuid} failed: {e}")
        return {"type": "use_save_item", "item": item_name, "success": False, "error": str(e)}

    result = res.get("result") if isinstance(res, dict) else None
    if not (isinstance(result, dict) and result.get("ok")):
        error = (result or {}).get("error", "unknown error") if isinstance(result, dict) else str(res)
        logger.warning(f"[SaveItem] {item_name} by {caster_uuid} could not resolve: {error}")
        return {"type": "use_save_item", "item": item_name, "success": False, "error": error}

    if deferred_names:
        await foundry.chat_message(
            f"🎲 {', '.join(f'**{n}**' for n in deferred_names)}, make a "
            f"**{(result.get('ability') or '').title()}** saving throw "
            f"against {item_name}! (Roll from your sheet, or tell me your result.)",
            speaker="GM",
        )
        logger.info(f"[SaveItem] Deferred {item_name} save to players: {', '.join(deferred_names)}")

    npc_results = [r for r in result.get("results", []) if not r.get("deferred") and "error" not in r]
    logger.info(
        f"[SaveItem] {item_name} by {caster_uuid}: "
        f"{sum(1 for r in npc_results if r.get('success'))} saved, "
        f"{sum(1 for r in npc_results if not r.get('success'))} failed, "
        f"{len(deferred_names)} deferred to players"
    )
    return {
        "type": "use_save_item", "item": item_name, "success": True,
        "deferred_players": deferred_names, **result,
    }


async def execute_environmental_save(
    ability: str, dc: int, target_token_ids: list, damage_formula: Optional[str] = None,
    half_on_save: bool = True, reason: Optional[str] = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Trigger a trap/hazard saving throw against one or more targets — same
    PC-defer/NPC-autoroll split as execute_use_save_item, but for effects
    with no caster/item behind them (traps, environmental hazards). ability/
    dc/damage_formula come from the LLM's narration, not a Foundry Activity.
    """
    from foundry import scripts

    resolved_targets, auto_resolve_ids, deferred_names = await _split_targets_by_ownership(
        target_token_ids, foundry
    )

    try:
        res = await foundry.execute_js(
            scripts.resolve_environmental_save(
                ability, dc, damage_formula, half_on_save, resolved_targets, auto_resolve_ids
            )
        )
    except Exception as e:
        logger.warning(f"[EnvSave] {ability} DC {dc} failed: {e}")
        return {"type": "environmental_save", "ability": ability, "dc": dc, "success": False, "error": str(e)}

    result = res.get("result") if isinstance(res, dict) else None
    if not (isinstance(result, dict) and result.get("ok")):
        error = (result or {}).get("error", "unknown error") if isinstance(result, dict) else str(res)
        logger.warning(f"[EnvSave] {ability} DC {dc} could not resolve: {error}")
        return {"type": "environmental_save", "ability": ability, "dc": dc, "success": False, "error": error}

    if deferred_names:
        await foundry.chat_message(
            f"🎲 {', '.join(f'**{n}**' for n in deferred_names)}, make a "
            f"**{ability.title()}** saving throw. "
            "(Roll from your sheet, or tell me your result.)",
            speaker="GM",
        )
        logger.info(f"[EnvSave] Deferred {ability} DC {dc} save to players: {', '.join(deferred_names)}")

    npc_results = [r for r in result.get("results", []) if not r.get("deferred") and "error" not in r]
    logger.info(
        f"[EnvSave] {ability} DC {dc}: "
        f"{sum(1 for r in npc_results if r.get('success'))} saved, "
        f"{sum(1 for r in npc_results if not r.get('success'))} failed, "
        f"{len(deferred_names)} deferred to players"
    )
    return {
        "type": "environmental_save", "success": True,
        "deferred_players": deferred_names, **result,
    }


async def execute_opportunity_attack(
    attacker_uuid: str, target_uuid: str, reason: Optional[str] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Trigger an opportunity attack when a creature leaves an enemy's reach.

    Opportunity attacks are reactions that occur when a hostile creature moves
    away from you while you can see it.
    """
    reason_str = f" ({reason})" if reason else ""

    if getattr(settings, "players_roll_own", True):
        pc_name = await _player_actor_name(attacker_uuid, foundry)
        if pc_name:
            await foundry.chat_message(
                f"⚔️ **{pc_name}**, your target is leaving your reach{reason_str} — "
                "make your opportunity attack. (Roll from your sheet, or tell me your result.)",
                speaker="GM",
            )
            logger.info(f"[Opportunity Attack] Deferred to player '{pc_name}' (players roll their own dice)")
            return {
                "type": "opportunity_attack", "attacker": attacker_uuid, "target": target_uuid,
                "reason": reason, "player_name": pc_name, "deferred_to_player": True, "success": True,
            }

    # There is no "opportunity-attack" Foundry message type — sending one got
    # {"type":"error","error":"Unknown message type"} back, so every NPC
    # opportunity attack failed. An opportunity attack IS a melee attack, so
    # resolve it the way a normal one is resolved: real dnd5e rolls, hit
    # against real AC, damage applied. execute_attack_with_item maps the
    # target's actor uuid to a scene token on the way.
    from foundry import scripts

    item_name = None
    try:
        items_res = await foundry.execute_js(scripts.get_attack_items(attacker_uuid))
        items = items_res.get("result") if isinstance(items_res, dict) else None
        if isinstance(items, list) and items:
            item_name = str(items[0])
    except Exception as e:
        logger.warning(f"[Opportunity Attack] Could not read attack items for {attacker_uuid}: {e}")

    if not item_name:
        return {
            "type": "opportunity_attack", "attacker": attacker_uuid,
            "target": target_uuid, "reason": reason, "success": False,
            "error": (
                f"{attacker_uuid} has no weapon with a real attack to make an "
                "opportunity attack with."
            ),
        }

    logger.info(
        f"[Opportunity Attack] {attacker_uuid} attacks {target_uuid} "
        f"with {item_name}{reason_str}"
    )
    result = await execute_attack_with_item(
        attacker_uuid, item_name, target_uuid, foundry=foundry, source=source,
    )
    return {
        "type": "opportunity_attack",
        "attacker": attacker_uuid,
        "target": target_uuid,
        "item": item_name,
        "reason": reason,
        "success": result.get("success", True),
        "result": result,
    }


async def execute_tactical_analysis(
    actor_uuid: str,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Perform tactical analysis of the current battlefield.

    Analyzes distances, wall cover, and flanking from live scene geometry.
    (The old version ran CombatMechanics over an empty positions dict —
    every field it returned was permanently empty.)

    There was an `include_recommendations` flag here, defaulting True and set
    by nobody. render_snapshot weaves its advice into the per-enemy lines
    ("heavy cover, consider repositioning"), so honouring the flag meant
    rewriting the renderer to serve a switch the model never threw.
    """
    from combat.tactics import build_tactical_snapshot

    token_id = await _resolve_token_id(actor_uuid, foundry)
    snapshot = await build_tactical_snapshot(foundry, token_id or actor_uuid)

    logger.info(f"[Tactical Analysis] {actor_uuid}: {'analysis rendered' if snapshot else 'nothing tactical on scene'}")

    return {
        "type": "tactical_analysis",
        "actor": actor_uuid,
        "analysis": snapshot or "No enemies visible on the current scene.",
    }


async def execute_set_weather(
    weather: str, foundry: FoundryClient = None, app_state = None, source: Optional[str] = None
) -> dict:
    """Set weather and atmosphere, and show it on the map when FXMaster is active."""
    if not app_state or not hasattr(app_state, 'ambient_manager'):
        return {"type": "set_weather", "error": "Ambient manager not available"}

    from immersion.ambient import WeatherType
    try:
        weather_type = WeatherType(weather.lower())
        result = app_state.ambient_manager.set_weather(weather_type)
        shown = await show_weather(foundry, weather_type)
        logger.info(f"[Weather] Set to {weather} (shown on map: {shown})")
        return {"type": "set_weather", "result": result, "shown_on_map": shown}
    except ValueError:
        logger.error(f"[Weather] Invalid weather type: {weather}")
        return {"type": "set_weather", "error": f"Unknown weather type: {weather}"}


async def execute_set_soundscape(
    soundscape: str, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Play the ambience for a kind of place on the current map, and remember it for that map."""
    place = soundscape.strip().lower().replace(" ", "_")
    if place not in (*PLACES, NONE):
        return {"type": "set_soundscape", "error": f"Unknown soundscape: {soundscape}. Use one of: "
                                                   f"{', '.join((*PLACES, NONE))}"}
    return {"type": "set_soundscape", "soundscape": place, "playing": await play_soundscape(foundry, place)}


_TIME_OF_DAY = {  # name -> (hour, scene darkness)
    "dawn": (6, 0.35), "morning": (9, 0.05), "noon": (12, 0.0),
    "afternoon": (15, 0.05), "dusk": (18, 0.45), "evening": (20, 0.7), "night": (23, 0.9),
}


async def _write_scene(foundry: FoundryClient, updates: dict) -> None:
    """configure_scene reports a rejected write in its result; raise it so it isn't taken for done."""
    res = await foundry.configure_scene(updates)
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError(res["error"])


async def execute_set_time(
    time: str, app_state = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Set time of day: in-memory state, scene darkness, and world time."""
    if not app_state or not hasattr(app_state, 'ambient_manager'):
        return {"type": "set_time", "error": "Ambient manager not available"}

    from immersion.ambient import TimeOfDay
    try:
        time_type = TimeOfDay(time.lower())
    except ValueError:
        logger.error(f"[Time] Invalid time type: {time}")
        return {"type": "set_time", "error": f"Unknown time: {time}"}
    result = app_state.ambient_manager.set_time(time_type)
    hour, darkness = _TIME_OF_DAY[time_type.value]
    scene_darkness, world_time, error = None, False, None
    if foundry is not None:
        try:
            res = await foundry.execute_js(
                # Legacy scene metadata survives even when ai-gm is not an active
                # module. Foundry rejects getFlag for unregistered scopes.
                "const s = canvas?.scene; const flags = s?.flags?.['ai-gm']; "
                "return s ? {locked: !!flags?.darknessLocked, indoor: !!flags?.indoor} : null;"
            )
            info = res.get("result") if isinstance(res, dict) else None
            if not (isinstance(info, dict) and (info.get("locked") or info.get("indoor"))):
                try:
                    await _write_scene(foundry, {"darkness": darkness})
                    scene_darkness = darkness
                except Exception as e:
                    error = f"Scene lighting did not change: {e}"
                    logger.warning(f"[Time] {error}")
            # Going "back" an hour means it already is that time: a jump of most
            # of a day would end every running effect.
            target = hour * 3600
            res2 = await foundry.execute_js(
                f"try {{ const cur = game.time.worldTime % 86400; let d = {target} - cur; if (d < 0) d += 86400; if (d >= 64800) return false; await game.time.advance(d); return true; }} catch(e) {{ return false; }}"
            )
            world_time = bool(res2.get("result")) if isinstance(res2, dict) else False
        except Exception as e:
            logger.warning(f"[Time] Scene/world-time update failed: {e}")
    logger.info(f"[Time] Set to {time} (scene darkness: {scene_darkness}, world time: {world_time})")
    out = {"type": "set_time", "result": result, "scene_darkness": scene_darkness, "world_time_advanced": world_time}
    return {**out, "error": error} if error else out


async def execute_apply_token_effect(
    token_id: str, effect_type: str, effect_name: str, duration: Optional[int] = None,
    app_state = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Apply visual effects to tokens."""
    if not app_state or not hasattr(app_state, 'effects_manager'):
        return {"type": "apply_token_effect", "error": "Effects manager not available"}

    if effect_type == "condition":
        result = app_state.effects_manager.apply_condition_visual(token_id, effect_name, duration)
    elif effect_type == "aura":
        result = app_state.effects_manager.apply_aura(token_id, effect_name, duration)
    else:
        logger.warning(f"[Effect] Unknown effect type: {effect_type}")
        return {"type": "apply_token_effect", "error": f"Unknown effect type: {effect_type}"}

    # EffectsManager is in-memory bookkeeping — nothing in immersion/ talks to
    # Foundry. So this used to record a TokenEffect in a dict and report no
    # error, and the GM went on to narrate a marker nobody could see.
    #
    # A condition has a real path: "add-effect" applies an actual dnd5e status
    # to the actor, which is what apply_condition already uses. Auras have no
    # Foundry equivalent, so they stay a record and say so rather than implying
    # something appeared.
    rendered, render_error = False, None
    if effect_type == "aura" and foundry is not None:
        # Render the aura as a token light (colour/radius from the aura table);
        # a persistent Sequencer ring would need a known JB2A path per aura.
        import json as _json
        _table = getattr(app_state.effects_manager, "AURA_TYPES", {})
        aura = _table.get(effect_name.strip().lower(), {}) if isinstance(_table, dict) else {}
        if not isinstance(aura, dict):
            aura = {}
        color, radius = aura.get("color", "#ffffff"), aura.get("radius", 15)
        js = (
            f"const want={_json.dumps(str(token_id))}; const s=canvas?.scene; if(!s) return {{ok:false,error:'no active scene'}};"
            "const tok=s.tokens.find(t=>t.id===want)||s.tokens.find(t=>(t.name||'').toLowerCase()===want.toLowerCase());"
            "if(!tok) return {ok:false,error:'token not found'}; if(tok.hidden) return {ok:false,error:'token is hidden'};"
            f"await tok.update({{'light.bright':{_json.dumps(radius / 2)},'light.dim':{_json.dumps(radius)},'light.color':{_json.dumps(color)},'light.alpha':0.4}});"
            "return {ok:true};"
        )
        try:
            res = await foundry.execute_js(js)
            outcome = res.get("result") if isinstance(res, dict) else None
            if isinstance(outcome, dict) and outcome.get("ok"):
                rendered = True
            else:
                render_error = (outcome or {}).get("error", "aura render failed") if isinstance(outcome, dict) else "aura render failed"
        except Exception as e:
            render_error = f"{type(e).__name__}: {e}"
    if effect_type == "condition" and foundry is not None:
        actor_uuid = await _actor_uuid_for_token(token_id, foundry)
        if not actor_uuid:
            render_error = f"No actor found for token {token_id}; effect recorded but not shown."
        else:
            try:
                await foundry.add_effect(actor_uuid, effect_name.strip().lower())
                rendered = True
            except Exception as e:
                render_error = f"{type(e).__name__}: {e}"
                logger.warning(f"[Effect] {effect_name} on {token_id} not applied in Foundry: {e}")

    if not rendered and not render_error:
        render_error = "effect recorded but not rendered (no Foundry connection)"
    logger.info(
        f"[Effect] Applied {effect_name} ({effect_type}) to {token_id} "
        f"(rendered_in_foundry={rendered})"
    )
    out = {"type": "apply_token_effect", "result": result, "rendered_in_foundry": rendered}
    if render_error:
        out["error"] = render_error
    return out


async def _actor_uuid_for_token(token_id: str, foundry: FoundryClient) -> Optional[str]:
    """The actor uuid behind a scene token id, or None."""
    try:
        tokens = await foundry.get_scene_tokens()
    except Exception:
        return None
    wanted = str(token_id)
    for t in tokens or []:
        if str(t.get("id")) == wanted and t.get("actorUuid"):
            return str(t["actorUuid"])
    return None


async def execute_update_vision(
    token_id: str, vision_range: Optional[float] = None, has_light: bool = False,
    light_radius: Optional[float] = None, app_state = None, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Update vision and fog of war."""
    if not app_state or not hasattr(app_state, 'vision_manager'):
        return {"type": "update_vision", "error": "Vision manager not available"}

    light = light_radius if has_light or light_radius == 0 else None
    if vision_range is None and light is None:
        return {"type": "update_vision", "error": "Give a vision_range, or has_light with a light_radius"}
    result = {} if vision_range is None else app_state.vision_manager.set_vision_range(token_id, vision_range)

    if light:
        result["light"] = app_state.vision_manager.apply_light_source(token_id, light_radius)

    # VisionManager is in-memory bookkeeping — nothing in immersion/ reaches
    # Foundry. This said it updated vision and fog of war, recorded a range in
    # a dict and reported no error, so the GM narrated a torch being lit and
    # the map stayed dark. Write the Token document through execute-js, the
    # way move_token does.
    from foundry import scripts

    rendered, render_error = False, None
    if foundry is not None:
        try:
            res = await foundry.execute_js(
                scripts.set_token_vision(
                    token_id, vision_range, light,
                )
            )
            outcome = res.get("result") if isinstance(res, dict) else None
            if isinstance(outcome, dict) and outcome.get("ok"):
                rendered = True
            else:
                render_error = (outcome or {}).get("error", "vision update failed") \
                    if isinstance(outcome, dict) else "vision update failed"
        except Exception as e:
            render_error = f"{type(e).__name__}: {e}"

    if render_error:
        logger.warning(f"[Vision] {token_id} not updated in Foundry: {render_error}")
    else:
        logger.info(
            f"[Vision] {token_id}:"
            + (f" vision {vision_range}ft" if vision_range is not None else "")
            + (f" light {light}ft" if light is not None else "")
        )

    out = {"type": "update_vision", "result": result, "rendered_in_foundry": rendered, "success": rendered}
    if render_error:
        out["error"] = render_error
    return out




def _legacy_sense_to_sight(wall):
    """The model used to be taught `sense`, which is not a Foundry wall field (it is `sight`) and was
    silently dropped, so a wall meant to be see-through still blocked sight. Map it, keeping an
    explicit `sight` if both are given."""
    if not isinstance(wall, dict) or "sense" not in wall:
        return wall
    fixed = {k: v for k, v in wall.items() if k != "sense"}
    fixed.setdefault("sight", wall["sense"])
    return fixed


async def execute_place_walls(
    walls: list, clear_existing: bool = False, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Place wall segments on the current Foundry scene.

    Each wall dict: {c:[x0,y0,x1,y1], move:20, sight:20, door:0, ds:0}
    move: 0=none, 20=blocks.  sight/light/sound: 0=none, 10=limited, 20=normal, 30=proximity, 40=distance
    door: 0=wall, 1=door, 2=secret door
    ds (door state): 0=closed, 1=open, 2=locked
    """
    walls = [_legacy_sense_to_sight(w) for w in walls]
    if clear_existing:
        try:
            await foundry.clear_canvas_layer("walls")
            logger.info("[Walls] Cleared existing walls")
        except Exception as e:
            logger.warning(f"[Walls] Failed to clear existing walls: {e}")

    result = await foundry.canvas_create("walls", walls)
    logger.info(f"[Walls] Placed {len(walls)} wall segments")
    return {"type": "place_walls", "count": len(walls), "result": result}


async def execute_place_lights(
    lights: list, clear_existing: bool = False, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Place ambient light sources on the current scene.

    Each light dict: {x, y, config:{bright:30, dim:60, color:'#ff4400', alpha:0.5}}
    bright/dim are in Foundry distance units (not pixels).
    """
    if clear_existing:
        try:
            await foundry.clear_canvas_layer("lights")
            logger.info("[Lights] Cleared existing lights")
        except Exception as e:
            logger.warning(f"[Lights] Failed to clear existing lights: {e}")

    result = await foundry.canvas_create("lights", lights)
    logger.info(f"[Lights] Placed {len(lights)} light sources")
    return {"type": "place_lights", "count": len(lights), "result": result}


async def execute_place_sounds(
    sounds: list, clear_existing: bool = False, foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Place ambient sound emitters on the current scene."""
    if clear_existing:
        try:
            await foundry.clear_canvas_layer("sounds")
        except Exception as e:
            logger.warning(f"[Sounds] Failed to clear existing sounds: {e}")

    result = await foundry.canvas_create("sounds", sounds)
    if isinstance(result, dict) and result.get("error"):
        return {"type": "place_sounds", "count": 0, "success": False, "error": str(result["error"]), "result": result}
    logger.info(f"[Sounds] Placed {len(sounds)} sound emitters")
    return {"type": "place_sounds", "count": len(sounds), "result": result}


def _join_fight(app_state, token_ids: list) -> bool:
    """Give creatures that turn up mid-fight a place in the turn order. False when no fight is running."""
    loop = getattr(app_state, "combat_loop", None)
    return bool(loop and token_ids and loop.add_arrivals(token_ids))


async def execute_bring_reinforcements(
    x: float, y: float, actor_name: Optional[str] = None, uuid: Optional[str] = None, count: int = 1,
    arrival: str = "portal", disposition: Optional[int] = None,
    foundry: FoundryClient = None, app_state=None, source: Optional[str] = None
) -> dict:
    """Bring creatures onto the current map with a visible arrival, and into the fight if one is running."""
    result = await arrive(foundry, name=actor_name, uuid=uuid, count=count, x=x, y=y,
                          arrival=arrival, disposition=disposition)
    _require("error" not in result, f"Reinforcements did not arrive: {result.get('error')}")
    # A neutral bystander takes no turns; everyone else fights.
    joined = result["disposition"] != 0 and _join_fight(app_state, result["token_ids"])
    logger.info(f"[Token] {len(result['token_ids'])}x '{result['actor']}' arrived ({arrival}, joined fight: {joined})")
    return {"type": "bring_reinforcements", "success": True, "joined_fight": joined, **result}


async def execute_place_token(
    actor_name: Optional[str] = None, x: float = 0.0, y: float = 0.0,
    disposition: int = 0, hidden: bool = False,
    uuid: Optional[str] = None, count: int = 1,
    foundry: FoundryClient = None, source: Optional[str] = None, app_state=None
) -> dict:
    """Place an actor's token on the current scene (by name or uuid)."""
    result = await foundry.place_token(
        actor_name, x, y, disposition=disposition, hidden=hidden, uuid=uuid, count=count
    )
    logger.info(f"[Token] Placed '{actor_name}' at ({x}, {y}) disposition={disposition}")

    if disposition < 0 and not hidden:
        ids = result.get("token_ids") if isinstance(result, dict) else None
        _join_fight(app_state, ids or ([tid] if (tid := _extract_token_id(result)) else []))

    return {"type": "place_token", "actor": actor_name, "x": x, "y": y, "result": result}


async def execute_configure_scene(
    darkness: Optional[float] = None,
    global_illumination: Optional[bool] = None,
    fog_exploration: Optional[bool] = None,
    tokenVision: Optional[bool] = None,
    grid_size: Optional[int] = None,
    scene_name: Optional[str] = None,
    foundry: FoundryClient = None, source: Optional[str] = None
) -> dict:
    """Update scene-level settings (darkness, fog, vision, grid)."""
    updates = {}
    if darkness is not None:
        updates["darkness"] = darkness
    if global_illumination is not None:
        updates["globalLight"] = global_illumination
    if fog_exploration is not None:
        updates["fogExploration"] = fog_exploration
    if tokenVision is not None:
        updates["tokenVision"] = tokenVision
    if grid_size is not None:
        updates["grid"] = {"size": grid_size}

    result = await foundry.configure_scene(updates, scene_name=scene_name)
    if isinstance(result, dict) and result.get("error"):
        return {"type": "configure_scene", "updates": updates, "error": result["error"]}
    logger.info(f"[Scene] Configured: {list(updates.keys())}")
    return {"type": "configure_scene", "updates": updates, "result": result}


async def execute_setup_scene(
    scene_name: Optional[str] = None,
    background_src: Optional[str] = None,
    walls: Optional[list] = None,
    lights: Optional[list] = None,
    sounds: Optional[list] = None,
    tokens: Optional[list] = None,
    darkness: Optional[float] = None,
    grid_size: Optional[int] = None,
    fog_exploration: Optional[bool] = None,
    global_illumination: Optional[bool] = None,
    tokenVision: Optional[bool] = None,
    clear_walls: bool = False,
    clear_lights: bool = False,
    clear_tokens: bool = False,
    narrate: Optional[str] = None,
    foundry: FoundryClient = None,
    app_state=None,
    source: Optional[str] = None,
) -> dict:
    """Full scene setup — walls, lights, sounds, tokens, and scene config in sequence."""
    results = {}

    # Switch to named scene first if provided
    if scene_name:
        try:
            await foundry.set_active_scene(scene_name)
            results["scene_switch"] = "ok"
            logger.info(f"[Setup] Switched to scene: {scene_name}")
            # Wait for canvas to be ready instead of sleeping. canvasReady is the
            # only scene-activation hook the Foundry's REST API module actually
            # forwards (see FORWARDED_HOOKS in its eventChannels.ts); fall back
            # to a short sleep if it doesn't fire for some other reason.
            hook_fired = await foundry.wait_for_hook("canvasReady", timeout=10)
            if not hook_fired:
                await asyncio.sleep(1)  # fallback if the hook doesn't fire
        except Exception as e:
            logger.warning(f"[Setup] Could not switch to scene '{scene_name}': {e}")
            results["scene_switch_error"] = str(e)

    # Set background image if provided
    if background_src:
        try:
            await _write_scene(foundry, {"background": {"src": background_src}})
            results["background"] = background_src
            logger.info(f"[Setup] Set background: {background_src}")
        except Exception as e:
            logger.warning(f"[Setup] Background set failed: {e}")
            results["background_error"] = str(e)

    # Configure scene-level settings
    scene_updates = {}
    if darkness is not None:
        scene_updates["darkness"] = darkness
    if global_illumination is not None:
        scene_updates["globalLight"] = global_illumination
    if fog_exploration is not None:
        scene_updates["fogExploration"] = fog_exploration
    if tokenVision is not None:
        scene_updates["tokenVision"] = tokenVision
    if grid_size is not None:
        scene_updates["grid"] = {"size": grid_size}
    try:
        await _write_scene(foundry, scene_updates)
        results["scene_config"] = scene_updates
        logger.info(f"[Setup] Scene config: {scene_updates}")
    except Exception as e:
        logger.warning(f"[Setup] Scene config failed: {e}")
        results["scene_config_error"] = str(e)

    # Place walls
    if walls:
        try:
            if clear_walls:
                await foundry.clear_canvas_layer("walls")
            await foundry.canvas_create("walls", [_legacy_sense_to_sight(w) for w in walls])
            results["walls"] = len(walls)
            logger.info(f"[Setup] Placed {len(walls)} walls")
        except Exception as e:
            logger.warning(f"[Setup] Wall placement failed: {e}")
            results["walls_error"] = str(e)

    # Place lights
    if lights:
        try:
            if clear_lights:
                await foundry.clear_canvas_layer("lights")
            await foundry.canvas_create("lights", lights)
            results["lights"] = len(lights)
            logger.info(f"[Setup] Placed {len(lights)} lights")
        except Exception as e:
            logger.warning(f"[Setup] Light placement failed: {e}")
            results["lights_error"] = str(e)

    # Place sounds
    if sounds:
        try:
            await foundry.canvas_create("sounds", sounds)
            results["sounds"] = len(sounds)
            logger.info(f"[Setup] Placed {len(sounds)} sounds")
        except Exception as e:
            logger.warning(f"[Setup] Sound placement failed: {e}")
            results["sounds_error"] = str(e)

    # Place tokens
    if tokens:
        placed = 0
        try:
            # Honor the caller's clear_tokens flag (default False). place_token
            # dedupes by actor, so skipping the clear won't create duplicates —
            # and it preserves PC tokens already on the scene (e.g. auto-placed
            # by set_active_scene), which an unconditional clear would wipe.
            if clear_tokens:
                await foundry.clear_canvas_layer("tokens")
                logger.info("[Setup] Cleared existing tokens before placement")
            for tok in tokens:
                actor_name = tok.get("actor_name") or tok.get("name")
                x = tok.get("x", 0)
                y = tok.get("y", 0)
                disposition = tok.get("disposition", 0)
                hidden = tok.get("hidden", False)
                if actor_name:
                    try:
                        tok_result = await foundry.place_token(actor_name, x, y, disposition=disposition, hidden=hidden, count=tok.get("count", 1))
                        if isinstance(tok_result, dict) and tok_result.get("error"):
                            logger.warning(f"[Setup] Failed to place token '{actor_name}': {tok_result['error']}")
                        else:
                            placed += 1
                    except Exception as e:
                        logger.warning(f"[Setup] Failed to place token '{actor_name}': {e}")
            results["tokens"] = placed
            logger.info(f"[Setup] Placed {placed}/{len(tokens)} tokens")
        except Exception as e:
            logger.warning(f"[Setup] Token placement failed: {e}")
            results["tokens_error"] = str(e)

    # Narrate after setup — goes through the full narrate executor so TTS fires
    if narrate:
        try:
            await execute_narrate(narrate, foundry)
            results["narrated"] = True
        except Exception as e:
            logger.warning(f"[Setup] Narration failed: {e}")
            results["narrate_error"] = str(e)

    # Refresh scene awareness now that the switch + token placement are done, so
    # the cache/familiarity/encounter-context reflect the final scene state.
    if scene_name:
        await _notify_scene_change(app_state, scene_name)

    logger.info(f"[Setup] Scene setup complete: {results}")
    errors = {k: v for k, v in results.items() if k.endswith("_error")}
    steps_ok = [k for k in results if not k.endswith("_error")]
    if errors and not steps_ok:
        return {"type": "setup_scene", "results": results, "errors": errors, "success": False,
                "error": "Every scene setup step failed: " + "; ".join(f"{k}: {v}" for k, v in errors.items())}
    out = {"type": "setup_scene", "results": results, "success": True}
    if errors:
        out["errors"] = errors  # partial: some steps failed
    return out


MAP_GRID_PX = 64  # 1024/768/1536/1152/2048 all divide by it: 16x12, 24x18, 32x24 squares


async def execute_generate_map(
    prompt: str,
    scene_name: str,
    style: str = "battlemap",
    size: str = "medium",
    switch_to_scene: bool = True,
    narration: Optional[str] = None,
    app_state=None,
    foundry: FoundryClient = None,
    source: Optional[str] = None,
) -> dict:
    """Generate an AI battle map via ComfyUI and create a Foundry scene from it."""
    if not app_state or not hasattr(app_state, "map_generator") or not app_state.map_generator:
        return {"type": "generate_map", "error": "Map generator not available (ComfyUI required)"}

    import asyncio

    size_map = {"small": (1024, 768), "medium": (1536, 1152), "large": (2048, 1536)}
    width, height = size_map.get(size, (1536, 1152))
    # The scene grid matches the dimensions of the saved map.
    scale = max(1, int(getattr(app_state.map_generator, "hires_scale", 1) or 1))

    output_dir = Path(getattr(app_state, "map_output_dir", "/tmp/ai-gm-maps"))
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"[MapGen] Generating '{scene_name}': {prompt[:80]}")
    gen_result = {}
    for attempt in range(2):
        try:
            gen_result = await app_state.map_generator.generate_map(
                prompt=prompt,
                output_dir=output_dir,
                width=width,
                height=height,
                style=style,
            )
        except Exception as e:
            logger.error(f"[MapGen] ComfyUI generation failed: {e}", exc_info=True)
            return {"type": "generate_map", "error": str(e)}
        # One retry (fresh random seed) for a generation that ran and failed; an
        # unreachable backend (provider "none") will not recover in a second.
        if gen_result.get("status") == "success" or gen_result.get("provider") == "none":
            break
        logger.warning(f"[MapGen] Attempt {attempt + 1} failed: {gen_result.get('error')}")

    if gen_result.get("status") != "success" or not gen_result.get("output_file"):
        return {"type": "generate_map", "error": gen_result.get("error", "generation failed")}

    output_file = Path(gen_result["output_file"])

    # Upload to Foundry's data directory
    foundry_path = "worlds/maps"
    filename = output_file.name
    try:
        file_bytes = output_file.read_bytes()
        upload_result = await foundry.upload_file(
            file_bytes=file_bytes,
            path=foundry_path,
            filename=filename,
            mime_type="image/png",
        )
        background_src = upload_result.get("path", f"{foundry_path}/{filename}")
    except Exception as e:
        logger.warning(f"[MapGen] Upload failed: {e}")
        return {"type": "generate_map", "error": f"Map upload failed: {e}"}

    # Create the Foundry scene
    scene_data = {
        "name": scene_name,
        "background": {"src": background_src},
        "width": width * scale,
        "height": height * scale,
        # Every size above is a multiple of MAP_GRID_PX, so the grid divides the
        # image exactly; padding must be 0 or walls drift off the artwork.
        "padding": 0,
        "grid": {"size": MAP_GRID_PX * scale, "padding": 0},
        "fogExploration": True,
        "tokenVision": True,
        "darkness": 0.0,
        # A painted map has no walls or lights to match its picture, so it is lit
        # evenly; `atmosphere` is what each later turn reads back as its mood.
        "globalLight": True,
        "flags": {"ai-gm": {"type": "generated_map", "atmosphere": prompt[:200]}},
    }
    try:
        create_result = await foundry.create_entity("Scene", scene_data)
        scene_id = create_result.get("data", {}).get("_id") or create_result.get("id")
        logger.info(f"[MapGen] Scene '{scene_name}' created (id={scene_id})")

        if switch_to_scene:
            await asyncio.sleep(0.5)  # let Foundry finish creating the scene
            await foundry.set_active_scene(scene_name)
            await _notify_scene_change(app_state, scene_name)
            await play_soundscape(foundry)

        # Narrate the new location so players know where they are
        if narration and foundry:
            try:
                await execute_narrate(narration, foundry)
            except Exception as _ne:
                logger.warning(f"[MapGen] Narration failed: {_ne}")

        return {
            "type": "generate_map",
            "scene_name": scene_name,
            "background": background_src,
            "dimensions": {"width": width * scale, "height": height * scale},
            "success": True,
        }
    except Exception as e:
        logger.error(f"[MapGen] Scene creation failed: {e}", exc_info=True)
        return {"type": "generate_map", "error": str(e), "background": background_src}










# Action handler registry
ACTION_HANDLERS = {
    "narrate": execute_narrate,
    "speak": execute_speak,
    "roll": execute_roll,
    "move_token": execute_move_token,
    "update_hp": execute_update_hp,
    "play_sound": execute_play_sound,
    "play_music": execute_play_music,
    "whisper": execute_whisper,
    "switch_scene": execute_switch_scene,
    "start_encounter": execute_start_encounter,
    "end_encounter": execute_end_encounter,
    "prompt_player": execute_prompt_player,
    "prompt_party": execute_prompt_party,
    "prompt_group": execute_prompt_group,
    "cast_spell": execute_cast_spell,
    "skill_check": execute_skill_check,
    "passive_check": execute_passive_check,
    "death_save": execute_death_save,
    "grant_inspiration": execute_grant_inspiration,
    "grapple": execute_grapple,
    "set_exhaustion": execute_set_exhaustion,
    "short_rest": execute_short_rest,
    "long_rest": execute_long_rest,
    "saving_throw": execute_saving_throw,
    "use_save_item": execute_use_save_item,
    "environmental_save": execute_environmental_save,
    "apply_condition": execute_apply_condition,
    "attack_with_item": execute_attack_with_item,
    "opportunity_attack": execute_opportunity_attack,
    "tactical_analysis": execute_tactical_analysis,
    "set_weather": execute_set_weather,
    "set_soundscape": execute_set_soundscape,
    "set_time": execute_set_time,
    "apply_token_effect": execute_apply_token_effect,
    "update_vision": execute_update_vision,
    "generate_encounter": execute_generate_encounter,
    "generate_treasure": execute_generate_treasure,
    "generate_npc": execute_generate_npc,
    "generate_quest": execute_generate_quest,
    # Scene building
    "place_walls": execute_place_walls,
    "place_lights": execute_place_lights,
    "place_sounds": execute_place_sounds,
    "place_token": execute_place_token,
    "play_effect": execute_play_effect,
    "set_door": execute_set_door,
    "focus_camera": execute_focus_camera,
    "show_image": execute_show_image,
    "bring_reinforcements": execute_bring_reinforcements,
    "configure_scene": execute_configure_scene,
    "setup_scene": execute_setup_scene,
    "generate_map": execute_generate_map,
    "execute_js": execute_execute_js,
    "execute_macro": execute_execute_macro,
    "pause_game": execute_pause_game,
    "resume_game": execute_resume_game,
}

from actions.campaign_chronicle import ACTION_HANDLERS as CHRONICLE_HANDLERS
ACTION_HANDLERS.update(CHRONICLE_HANDLERS)
