"""Combat choreography — presentation synced to confirmed combat state.

One presenter for everything the table should *see* during a fight:

- **Telegraphs**: before an NPC's actions resolve, a spoiler-free wind-up
  line (who is moving, roughly how, at whom). Never the spell's name, never
  damage, dice, HP, or a hit claim — the dice have not spoken yet.
- **Outcomes**: after the dispatcher confirms a result, the matching impact
  cue. Visual effects fire only here, never on intent, so the table never
  sees a fireball that the referee then rejects.
- **Wounds**: visible injury tiers derived from live HP fractions, announced
  only when the tier changes.
- **Boss phases**: HP-threshold phase shifts for boss-flagged combatants.
- **Exits and arrivals**: surrender, retreat, and reinforcements each get a
  distinct, unmissable announcement.

Module policy mirrors the rest of the engine: use a Foundry module when it
is active (Sequencer for impact effects, Bossbar already owns the boss
health bar), fall back to core Foundry (a canvas ping) when it is not, and
always land the chat line. Every Foundry call is best-effort — a failure
degrades the picture, never the fight. ``live=False`` records cues without
touching Foundry at all, which is how tests (and dry runs) stay write-free.
Wound and phase cues are descriptive only; they apply no conditions and
change no numbers.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Action types that are already presentation (or bookkeeping) and so get
# neither a telegraph nor an outcome cue of their own.
_SILENT_TYPES = {"narrate", "speak", "whisper", "play_sound", "play_music", "prompt_player"}

_ATTACK_TYPES = {"attack_with_item", "attack", "opportunity_attack", "use_save_item"}
_CAST_TYPES = {"cast_spell"}
_MOVE_TYPES = {"move_token"}


@dataclass
class Cue:
    """One choreographed beat: chat text plus an optional visual request."""

    kind: str  # telegraph | outcome | wound | boss_phase | surrender | flee | arrival
    text: str
    actor_id: str = ""
    target_id: str = ""
    # Descriptive Sequencer search term for the impact effect; only ever set
    # on confirmed outcomes, so a rejected action never plays its effect.
    effect: Optional[str] = None
    via: str = "chat"


def hp_fraction(hp: Optional[float], max_hp: Optional[float]) -> Optional[float]:
    """Current HP as a fraction of max, or None when either is unknown."""
    if hp is None or not max_hp:
        return None
    try:
        return max(0.0, float(hp) / float(max_hp))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def wound_tier(hp: Optional[float], max_hp: Optional[float]) -> Optional[str]:
    """Visible injury tier for an HP fraction. None when HP is unknown."""
    frac = hp_fraction(hp, max_hp)
    if frac is None:
        return None
    if frac <= 0:
        return "down"
    if frac <= 0.25:
        return "critical"
    if frac <= 0.50:
        return "bloodied"
    if frac <= 0.75:
        return "wounded"
    if frac < 1.0:
        return "grazed"
    return "unhurt"


_WOUND_TEXT = {
    "grazed": "is grazed — first blood, still fighting strong",
    "wounded": "is wounded, moving carefully now",
    "bloodied": "is bloodied — the wounds are plain to see",
    "critical": "is barely standing, near death",
    "down": "goes down",
    "unhurt": "looks unhurt again",
}


def boss_phase(hp: Optional[float], max_hp: Optional[float]) -> Optional[int]:
    """Boss phase 1/2/3 by HP fraction (thresholds at 2/3 and 1/3)."""
    frac = hp_fraction(hp, max_hp)
    if frac is None or frac <= 0:
        return None
    if frac > 2 / 3:
        return 1
    if frac > 1 / 3:
        return 2
    return 3


_BOSS_PHASE_TEXT = {
    2: "falters, then surges with renewed fury — the fight changes",
    3: "is desperate now, fighting with nothing held back",
}


def _target_name(action: Dict[str, Any], names: Dict[str, str]) -> str:
    tid = action.get("target_token_id") or action.get("target_id") or ""
    return names.get(tid, "") if tid else ""


def telegraph_text(actor_name: str, action: Dict[str, Any], names: Dict[str, str]) -> Optional[str]:
    """Spoiler-free wind-up line for one planned action, or None to stay silent.

    Deliberately withholds the spell's name, every number, and any claim
    about hitting: only body language the table could see for itself.
    """
    kind = action.get("type", "")
    if kind in _SILENT_TYPES:
        return None
    target = _target_name(action, names)
    toward = f" toward **{target}**" if target else ""
    if kind in _ATTACK_TYPES:
        # Item attacks include spells. The proposed name alone cannot establish a weapon.
        return f"👀 **{actor_name}** prepares to strike{toward} —"
    if kind in _CAST_TYPES:
        return f"👀 **{actor_name}** begins casting, energy gathering{toward} —"
    if kind in _MOVE_TYPES:
        return f"👀 **{actor_name}** shifts position, looking for an opening —"
    if kind == "grapple":
        return f"👀 **{actor_name}** lunges{toward}, arms wide to grapple —"
    if kind == "apply_condition":
        return f"👀 **{actor_name}** moves to hinder{toward} —"
    if kind in ("bring_reinforcements", "place_token"):
        return f"👀 **{actor_name}** calls out — and something answers in the distance —"
    if kind == "roll":
        return f"👀 **{actor_name}** winds up{toward} —"
    return None


def outcome_text(
    actor_name: str, action: Dict[str, Any], result: Any, names: Dict[str, str],
    target_max_hp: Optional[float] = None,
) -> Optional[Cue]:
    """Cue for a *confirmed* dispatcher result. None when there is nothing to show.

    Reads only fields the dispatcher actually confirmed (success / hit /
    damage); it never upgrades an intent into a result.
    """
    kind = action.get("type", "")
    if kind in _SILENT_TYPES or not isinstance(result, dict):
        return None
    if result.get("target_token_id"):
        action = {**action, "target_token_id": result["target_token_id"]}
    target = _target_name(action, names)
    who = f"**{target}**" if target else "the target"
    if result.get("success") is False or result.get("error"):
        return Cue("outcome", f"💨 **{actor_name}**'s attempt fails to take hold.")
    if result.get("hit") is False:
        return Cue("outcome", f"💨 **{actor_name}** swings wide — {who} is untouched.")
    damage = result.get("damageTotal", result.get("damage"))
    if isinstance(damage, (int, float)) and damage > 0:
        frac = damage / target_max_hp if target_max_hp else None
        if frac is not None:
            weight = "devastating" if frac >= 0.25 else "heavy" if frac >= 0.10 else "solid"
        else:
            weight = "devastating" if damage >= 13 else "heavy" if damage >= 5 else "solid"
        # Survival only, never the number. observe_hp announces a target going down.
        hp_after = result.get("targetHpAfter")
        survived = f" {who[0].upper()}{who[1:]} is still up." if type(hp_after) in (int, float) and hp_after > 0 else ""
        return Cue(
            "outcome",
            f"💥 **{actor_name}** connects — a {weight} blow lands on {who} for {int(damage)} damage.{survived}",
            target_id=action.get("target_token_id") or "",
            effect="impact.001",
        )
    condition = result.get("condition") if kind == "apply_condition" else None
    if condition:
        return Cue("outcome", f"✨ {who} is now {condition}.")
    if kind in _MOVE_TYPES and result.get("success"):
        return Cue("outcome", f"🏃 **{actor_name}** repositions.")
    if result.get("hit") is True:
        return Cue("outcome", f"💥 **{actor_name}** connects — {who} reels.", effect="impact hit")
    return None


def _token_hp(token: Dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
    """(hp, max_hp) from a live token dict, in either Foundry shape."""
    data = token.get("data") if isinstance(token.get("data"), dict) else {}
    attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
    nested = attrs.get("hp") if isinstance(attrs.get("hp"), dict) else {}
    hp = nested.get("value", token.get("hp", token.get("currentHP")))
    max_hp = nested.get("max", token.get("maxHp", token.get("max_hp")))
    try:
        return (float(hp) if hp is not None else None,
                float(max_hp) if max_hp is not None else None)
    except (TypeError, ValueError):
        return None, None


def _is_boss(token: Dict[str, Any]) -> bool:
    if token.get("boss"):
        return True
    flags = token.get("flags") if isinstance(token.get("flags"), dict) else {}
    aigm = flags.get("aigm") if isinstance(flags.get("aigm"), dict) else {}
    return bool(aigm.get("boss"))


def _sequencer_js(cue: Cue) -> str:
    payload = json.dumps({"effect": cue.effect, "tokenId": cue.target_id})
    return f"""
const {{effect, tokenId}} = {payload};
if (!game.modules.get('sequencer')?.active || !globalThis.Sequencer?.Database) return false;
if (!canvas?.scene) return false;
const tok = canvas.scene.tokens.get(tokenId);
if (!tok || tok.hidden) return false;
let chosen = null;
try {{ const hits = Sequencer.Database.searchFor(effect); if (Array.isArray(hits) && hits.length) chosen = hits[0]; }} catch(e) {{}}
if (!chosen) return false;
try {{ await new Sequence().effect().file(chosen).atLocation(tok).play(); return true; }} catch(e) {{ return false; }}
"""


def _ping_js(cue: Cue) -> str:
    payload = json.dumps({"tokenId": cue.target_id})
    return f"""
const {{tokenId}} = {payload};
if (!canvas?.scene) return false;
const tok = canvas.scene.tokens.get(tokenId);
if (!tok || tok.hidden) return false;
const gs = canvas.scene.grid?.size || 100;
await canvas.ping({{x: tok.x + tok.width * gs / 2, y: tok.y + tok.height * gs / 2}}, {{duration: 1500}});
return true;
"""


class CombatChoreographer:
    """Emits choreography cues through Foundry, degrading safely.

    ``foundry`` needs only ``chat_message`` and ``execute_js``. With
    ``live=False`` nothing is sent; cues accumulate in ``sent`` instead.
    """

    def __init__(self, foundry: Any = None, active_modules: Optional[Dict[str, Any]] = None,
                 *, live: bool = True):
        self.foundry = foundry
        self.live = live
        self.sent: List[Cue] = []
        self._wounds: Dict[str, str] = {}
        self._phases: Dict[str, int] = {}
        self.set_modules(active_modules)

    def set_modules(self, active_modules: Optional[Dict[str, Any]]) -> None:
        self._modules = active_modules or {}
        self.has_sequencer = "sequencer" in self._modules
        self.has_autoanimations = "autoanimations" in self._modules
        self.has_bossbar = "bossbar" in self._modules

    def reset(self) -> None:
        self.sent.clear()
        self._wounds.clear()
        self._phases.clear()

    async def emit(self, cue: Optional[Cue]) -> Optional[Cue]:
        """Send one cue: chat always, visual only when the cue carries one."""
        if cue is None:
            return None
        self.sent.append(cue)
        if not self.live or self.foundry is None:
            return cue
        if cue.effect and cue.target_id:
            cue.via = await self._visual(cue)
        try:
            await self.foundry.chat_message(cue.text, speaker="GM")
        except Exception as e:  # presentation must never break the fight
            logger.debug(f"[Choreography] chat cue failed: {e}")
        return cue

    async def _visual(self, cue: Cue) -> str:
        """Sequencer effect when available, core canvas ping otherwise."""
        js, via = (_sequencer_js(cue), "sequencer") if self.has_sequencer else (_ping_js(cue), "ping")
        # AutoAnimations already animates the real attack roll; don't double it.
        if self.has_autoanimations:
            return "autoanimations"
        try:
            shown = await self.foundry.execute_js(js)
            if isinstance(shown, dict) and shown.get("result") is True:
                return via
            if self.has_sequencer:
                shown = await self.foundry.execute_js(_ping_js(cue))
                if isinstance(shown, dict) and shown.get("result") is True:
                    return "ping"
            return "chat"
        except Exception as e:
            logger.debug(f"[Choreography] visual failed, chat carries the cue: {e}")
            return "chat"

    async def telegraph(self, actor_token: Dict[str, Any], actions: List[Dict[str, Any]],
                        names: Dict[str, str]) -> List[Cue]:
        """Wind-up lines for a turn about to resolve. Chat only, on purpose:
        no effect may play before the outcome it would depict is confirmed."""
        if actor_token.get("hidden"):
            return []
        actor_name = actor_token.get("name", "Unknown")
        out = []
        for action in actions or []:
            if not isinstance(action, dict):
                continue
            text = telegraph_text(actor_name, action, names)
            cue = await self.emit(Cue("telegraph", text, actor_id=actor_token.get("id", "")) if text else None)
            if cue:
                out.append(cue)
        return out

    async def outcomes(self, actor_name: str, actions: List[Dict[str, Any]], results: List[Any],
                       names: Dict[str, str], max_hp_by_id: Optional[Dict[str, float]] = None) -> List[Cue]:
        """Impact cues paired with confirmed dispatcher results, in order."""
        out = []
        for action, result in zip(actions or [], results or []):
            if not isinstance(action, dict):
                continue
            resolved = result.get("target_token_id") if isinstance(result, dict) else None
            tid = resolved or action.get("target_token_id") or ""
            cue = outcome_text(actor_name, action, result, names,
                               (max_hp_by_id or {}).get(tid))
            cue = await self.emit(cue)
            if cue:
                out.append(cue)
        return out

    async def observe_hp(self, tokens: List[Dict[str, Any]]) -> List[Cue]:
        """Announce wound-tier and boss-phase changes in a live HP snapshot.

        First sight of a combatant only sets the baseline — a fight does not
        open with a roll-call of injuries. Tokens without a known max HP are
        skipped: a fraction cannot be judged from a bare number.
        """
        out = []
        for token in tokens or []:
            tid = token.get("id")
            if not tid or token.get("hidden"):
                continue
            hp, max_hp = _token_hp(token)
            tier = wound_tier(hp, max_hp)
            if tier is None:
                continue
            name = token.get("name", "Unknown")
            prev = self._wounds.get(tid)
            self._wounds[tid] = tier
            if prev is not None and prev != tier:
                cue = await self.emit(Cue("wound", f"🩸 **{name}** {_WOUND_TEXT[tier]}.", actor_id=tid))
                if cue:
                    out.append(cue)
            if _is_boss(token):
                phase = boss_phase(hp, max_hp)
                prev_phase = self._phases.get(tid)
                if phase is not None:
                    self._phases[tid] = phase
                if prev_phase is not None and phase is not None and phase > prev_phase:
                    text = _BOSS_PHASE_TEXT.get(phase)
                    if text:
                        cue = await self.emit(Cue(
                            "boss_phase", f"👑 **{name}** {text}.", actor_id=tid,
                            via="bossbar" if self.has_bossbar else "chat"))
                        if cue:
                            out.append(cue)
        return out

    async def exit_cue(self, actor_name: str, kind: str) -> Optional[Cue]:
        """A combatant leaving the fight on its own terms, made unmissable."""
        if kind == "surrender":
            return await self.emit(Cue(
                "surrender",
                f"🏳️ **{actor_name}** lowers its weapons and raises its hands — **it surrenders!** "
                "It will not fight on unless attacked."))
        return await self.emit(Cue(
            "flee",
            f"🏃 **{actor_name}** breaks and runs — **it is retreating!** "
            "Let it go, or give chase before it escapes."))

    async def arrival_cue(self, tokens: List[Dict[str, Any]]) -> Optional[Cue]:
        """Reinforcements joining mid-fight, named so nobody misses them."""
        names = [t.get("name", "Unknown") for t in tokens or [] if not t.get("hidden")]
        if not names:
            return None
        listing = ", ".join(f"**{n}**" for n in names)
        return await self.emit(Cue(
            "arrival",
            f"⚔️ **Reinforcements arrive!** {listing} join{'s' if len(names) == 1 else ''} the fight!"))
