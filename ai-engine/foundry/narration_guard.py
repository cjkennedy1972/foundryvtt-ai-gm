"""Narration guard — player combat narration must follow the live result.

A player-reported damage roll resolves through ``update_hp`` (78 -> 70 HP in
the Dragonlance rehearsal, report dragonlance-20261227-1956). The model's
draft claimed the target's "legs give out", that he "drops his weapon, folds
onto the stone, and lies still" — a defeat that never happened. Prompt text
alone did not stop it, so the safeguard is deterministic:

* :func:`result_hp_after` reads the HP a confirmed result actually left, from
  the fields the executors really return (``targetHpAfter``, ``hp_after``,
  ``hp_before`` minus ``damage``). Unknown HP is ``None``, never a guess.
* :func:`implies_defeat` recognises defeat language, including the rehearsal
  phrasing that slipped past the combat loop's narrower claim list.
* :func:`guard_narration_text` / :func:`guard_actions` drop only the
  defeat-claiming sentences when a live result proves the target survived
  (HP after > 0), and substitute a plain still-standing line when nothing
  else remains. No HP number is ever stated.

The guard runs on the text before the dispatcher executes it, so the chat
message and the TTS audio spawned from that same text in
``actions.executors.execute_narrate`` carry identical, corrected wording.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Defeat language. Each pattern is searched per sentence; a hit marks the
# whole sentence as claiming a defeat the live result may contradict.
_DEFEAT_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:dead|dies|died|dying|kills?|killed|killing|slays?|slain|slew|lifeless|corpse|perished)\b",
        r"\b(?:unconscious|incapacitated|defeated)\b",
        r"(?:['’](?:s|re)|\b(?:was|are))\s+down\b|\b(?:out cold|knocked out|finishes (?:him|her|them))\b",
        r"\bcollaps\w*\b",
        r"\bcrumpl\w*\b",
        r"\blegs?\s+(?:give|gave|giving)\s+out\b",
        r"\b(?:legs?|knees?)\s+buckl\w*\b",
        r"\bdrops?\s+(?:him|her|them|it|dead)\b",
        r"\bdrops?\s+(?:his|her|their|its)\s+(?:weapon|sword|blade|bow|staff|shield|spear|axe|hammer|dagger|wand|gun)\b",
        r"\bdrops?\s+(?:the\s+)?weapon\b",
        r"\bdrops?\s+to\s+the\s+(?:ground|stone|floor)\b",
        r"\bfolds?\s+(?:onto|down|in\s+on)\b",
        r"\b(?:falls?|fell|falling|fallen)\s+(?:down|to\s+the\s+(?:ground|stone|floor)|backward|backwards|over|limp|still|dead)\b",
        r"\b(?:falls?|fell)\b(?!\s+(?:silent|silence|into|asleep|behind|back|short|onto|on)\b)",
        r"\b(?:goes|went|going|gone)\s+(?:down|limp|still)\b",
        r"\b(?:lies|lying|lay|laid)\s+(?:still|motionless|unmoving)\b",
        r"\bremains?\s+(?:down|motionless|still)\b",
        r"\bstays?\s+down\b",
        r"\bnever\s+(?:rises|gets\s+up|stands)\b",
        r"\bdoes\s+not\s+(?:rise|get\s+up|move)\b",
        r"\bno\s+longer\s+(?:moves|breathes|stands)\b",
        r"\btrouble\s+\w+\s+no\s+more\b",
        r"\bwill\s+\w+\s+no\s+more\b",
        r"\bis\s+down\b",
        r"\bfinal\s+breath\b",
        r"\bbreathes\s+(?:his|her|their|its)\s+last\b",
    )
]

_SENTENCE = re.compile(r"[^.!?]+[.!?]+|[^.!?]+$")


def implies_defeat(text: str) -> bool:
    """Whether *text* describes a creature as dead, down, or defeated."""
    if not text:
        return False
    return any(p.search(text) for p in _DEFEAT_PATTERNS)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def result_hp_after(result: Any) -> Optional[float]:
    """HP a confirmed result left on its target, or None when not shown.

    Reads only fields the executors / Foundry scripts actually return.
    A failed or unhit result confirms no damage outcome, so it proves
    nothing about survival either way and returns None.
    """
    if not isinstance(result, dict) or result.get("success") is False:
        return None
    if result.get("hit") is False:
        return None
    nested = result.get("result") if isinstance(result.get("result"), dict) else {}
    if nested.get("success") is False or nested.get("hit") is False:
        return None
    if result.get("type") == "update_hp":
        # Foundry returns the value it wrote. A pre-read may have raced
        # another update or failed entirely for an unlinked token.
        for change in nested.get("results") or []:
            if isinstance(change, dict) and change.get("attribute") == "system.attributes.hp.value":
                return _number(change.get("newValue"))
            if isinstance(change, dict) and change.get("attribute") == "system.attributes.hp.temp":
                return _number(result.get("hp_before"))
    for source in (result, nested):
        for key in ("targetHpAfter", "hp_after", "hpAfter"):
            value = _number(source.get(key))
            if value is not None:
                return value
    before = _number(result.get("targetHpBefore", result.get("hp_before")))
    if before is None:
        before = _number(nested.get("targetHpBefore", nested.get("hp_before")))
    damage = _number(result.get("damageTotal", result.get("damage")))
    if damage is None:
        damage = _number(nested.get("damageTotal", nested.get("damage")))
    if before is not None and damage is not None:
        # update_hp damage is positive; a negative value is healing.
        return max(0.0, before - damage)
    return None


def surviving_target_name(results: List[Dict[str, Any]]) -> Optional[str]:
    """Name of a target a live result proves survived (HP after > 0).

    Returns an empty string when survival is proven but the result names
    no target, and None when no result proves survival.
    """
    seen = set()
    for result in reversed(results or []):
        hp_after = result_hp_after(result)
        if hp_after is None:
            continue
        target = result.get("actor_uuid") if result.get("type") == "update_hp" else result.get("target_token_id")
        if target:
            if target in seen:
                continue
            seen.add(target)
        if hp_after > 0 and not (_number(result.get("damage")) or 0) < 0:
            name = result.get("targetName") or result.get("target_name") or ""
            if not name and isinstance(result.get("result"), dict):
                name = result["result"].get("targetName") or ""
            return str(name)
    return None


def confirmed_survivor(results: List[Dict[str, Any]]) -> bool:
    """Whether any live result proves its target is still up (HP > 0)."""
    return surviving_target_name(results) is not None


_FALL = re.compile(r"\b(?:falls?|fell|drops?|collapses?)\s+(?:prone|to the (?:ground|floor|stone))\b", re.I)


def _prone_survivors(results):
    prone = set()
    for row in results:
        nested = row.get("result")
        if not row.get("success") or (isinstance(nested, dict) and nested.get("success") is False):
            continue
        if str(row.get("condition")).lower() == "prone" and row.get("actor_uuid"):
            if row.get("type") == "apply_condition":
                prone.add(row["actor_uuid"])
            elif row.get("type") == "remove_condition":
                prone.discard(row["actor_uuid"])
    return [surviving_target_name([r]) for r in results
            if r.get("actor_uuid") in prone and (result_hp_after(r) or 0) > 0]


def guard_narration_text(text: str, results: List[Dict[str, Any]]) -> str:
    """Strip defeat claims from *text* when a result proves survival.

    Only defeat-claiming sentences are removed; intent and confirmed-effect
    sentences pass through untouched. When nothing else remains, a plain
    still-standing line replaces the false defeat — survival only, no HP
    number, mirroring combat.choreography's outcome cues.
    """
    if not text or not confirmed_survivor(results):
        return text
    sentences = [s.strip() for s in _SENTENCE.findall(text) if s.strip()]
    if not sentences:  # pragma: no cover - _SENTENCE always matches text
        return text
    # A second creature can legitimately fall in the same volley.
    fallen = [r.get("targetName") or r.get("target_name") or (r["result"].get("targetName") if isinstance(r.get("result"), dict) else None)
              for r in results if result_hp_after(r) == 0]
    prone = _prone_survivors(results)

    def confirmed_fall(sentence):
        return (prone and not implies_defeat(_FALL.sub("", sentence))
                and any(not name or re.search(rf"\b{re.escape(name)}\b", sentence, re.I) for name in prone))

    kept = [s for s in sentences if not implies_defeat(s) or confirmed_fall(s) or any(
        name and re.search(rf"\b{re.escape(name)}\b", s, re.I) for name in fallen)]
    if len(kept) == len(sentences):
        return text
    if kept:
        return " ".join(kept)
    name = surviving_target_name(results)
    subject = f"**{name}**" if name else "The target"
    return f"{subject} is still alive." if prone else f"{subject} is still standing."


def guard_actions(actions: List[Dict[str, Any]], results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply :func:`guard_narration_text` to narrate/speak actions.

    Returns new dicts for changed actions; the input is never mutated, so
    a caller may still log or retry with its original list.
    """
    if not actions or not confirmed_survivor(results):
        return actions
    guarded = []
    for action in actions:
        if isinstance(action, dict) and action.get("type") in ("narrate", "speak") and action.get("text"):
            cleaned = guard_narration_text(str(action["text"]), results)
            guarded.append({**action, "text": cleaned} if cleaned != action["text"] else action)
        else:
            guarded.append(action)
    return guarded
