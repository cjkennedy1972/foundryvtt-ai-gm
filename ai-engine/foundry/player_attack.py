"""Decide a player's own attack roll against the target's live AC, without asking the model.

The model used to be told to compare the roll with the AC and to ask for damage. In the rehearsal of
2026-12-27 it narrated a hit with no damage prompt (15 vs AC 12) and applied 7 damage nobody rolled after a
miss (11 vs AC 12). Everything here is plain arithmetic on what the player reported and what Foundry says.
"""

import json
import re
from typing import List, NamedTuple, Optional

# Every visible creature on the map with its live AC, and whether this player has it targeted.
_TARGETS_JS = """
const scene = game.scenes.active ?? game.scenes.viewed;
const targeted = new Set([...(game.users.get(%s)?.targets ?? [])].map(t => t.id));
return (scene?.tokens.contents ?? []).filter(t => t.actor && !t.hidden).map(t => ({
    id: t.id, uuid: `Scene.${scene.id}.Token.${t.id}`, name: t.name, actorName: t.actor.name, hostile: t.disposition < 0,
    ac: t.actor.system?.attributes?.ac?.value ?? null, hp: t.actor.system?.attributes?.hp?.value ?? null,
    actorUuid: t.actor.uuid,
    shield: t.actor.items?.some(i => i.type === "spell" && i.name.toLowerCase() === "shield"
        && i.system?.preparation?.prepared !== false && i.system?.prepared !== false),
    targeted: targeted.has(t.id)
}));
"""

_ATTACK_WORDS = re.compile(
    r"\b(?:attack|to hit|swing|shoot|fire|strike|stab|slash|hit|throw|cast|lunge|thrust|charge)\w*\b", re.I)
_NOTE = re.compile(r" \((?:requested check|a die result for)\b.*?\)(?=\.(?:\s|$)|\s*$)", re.I | re.S)
_CLAUSE = re.compile(r"\brolled (-?\d+)(?: \(natural (\d+)\))?(?: for ([^.\n]*))?", re.I)
_TO_HIT = re.compile(r"(?<![+\-\dd])(\d{1,2})\s+to\s+hit\b", re.I)
_ATTACK_IS = re.compile(
    r"\battack(?:\s+rolls?)?\s*(?:[:=]|,?\s*(?:and\s+)?(?:i\s+)?(?:got|get|is|was|for)\b)\s*(?:an?\s+)?(?:dirty\s+)?(\d{1,2})\b"
    r"(?!\s*(?:d\d|(?:feet|foot|ft|(?:\w+\s+)?damage)\b))", re.I)
_BARE = re.compile(r"\W*(?:i\s+)?(?:got|rolled|roll)?\s*(?:an?\s+)?(?:dirty\s+)?(\d{1,2})(?:\s+total)?\W*", re.I)
_NATURAL = re.compile(r"\bnat(?:ural)?\s+(\d{1,2})\b", re.I)
_DICE_EXPRESSION = re.compile(r"\b\d*d\d+(?:\s*[+\-*/]\s*(?:\d*d\d+|\d+))*", re.I)
_TYPED_DAMAGE = re.compile(r"\W*(?:i\s+)?(?:got|rolled|roll)?\s*\d+\s+(?:\w+\s+)?damage(?:[,.!;]\s*done)?\W*", re.I)
_DAMAGE_GIVEN = re.compile(r"\b\d+\s+(?:points?\s+of\s+)?(?:\w+\s+)?damage\b|\bdamage\s*(?:[:=]|is|was)\s*\d+", re.I)
_OTHER_ROLL = re.compile(r"\b(?:check|sav(?:e|es|ing)|skill|ability|initiative)\b", re.I)


class Attack(NamedTuple):
    total: int
    natural: Optional[int]      # only a natural 1 or 20 matters
    damage: bool                # the same message already gives the damage


def _is_attack(label: str) -> bool:
    """A card's damage roll can carry the word attack too ("Sneak Attack damage")."""
    return bool(not _OTHER_ROLL.search(label) and re.search(r"\battack|\bto hit\b", label, re.I)
                and (not re.search(r"\bdamage\b", label, re.I) or re.search(r"\battack and damage\b", label, re.I)))


def single_roll(content: str, speaker: str) -> bool:
    """Only skip normal processing when the whole message is one Foundry roll."""
    text = _NOTE.sub("", content).strip()
    return text.startswith(speaker + " ") and bool(_CLAUSE.fullmatch(text[len(speaker) + 1:].removesuffix(".")))


def is_check_card(content: str) -> bool:
    """A save or check can name the attack that triggered it."""
    labels = [m[3] or "" for m in _CLAUSE.finditer(_NOTE.sub("", content))]
    return bool(labels) and all(_OTHER_ROLL.search(label) for label in labels)


def read_attack(content: str, due: bool) -> Optional[Attack]:
    """The attack roll a player reports, or None. `due` means an attack roll is what they were asked for,
    so a number that does not say what it is counts as one."""
    text = _NOTE.sub("", content)
    if _TYPED_DAMAGE.fullmatch(text):
        return None
    clauses = [(int(m[1]), m[2], m[3] or "") for m in _CLAUSE.finditer(text)]
    damage = bool(_DAMAGE_GIVEN.search(_DICE_EXPRESSION.sub("DICE", text))
                  or any(re.search(r"\bdamage\b", label, re.I) and not _is_attack(label) for *_, label in clauses))
    damage = damage or any(only_damage(m.group()) for m in _CLAUSE.finditer(text))
    natural = _NATURAL.search(text) if not clauses else None
    if len(clauses) == 1 and not clauses[0][2]:
        natural = re.search(r"\bto hit\s*\(nat(?:ural)?\s+(\d{1,2})\)", text, re.I)
    natural = int(natural[1]) if natural else None
    attacks = []
    for total, die, label in clauses:
        unlabelled = not re.search(r"\bdamage\b", label, re.I) and not _OTHER_ROLL.search(label)
        # A formula without a d20 is somebody's damage die.
        if _is_attack(label) or (due and unlabelled and ("d20" in label.lower() or not re.search(r"\bd\d|\dd\d", label, re.I))):
            attacks.append(Attack(total, int(die) if die else natural, damage))
    if attacks:
        # A single ruling cannot represent multiple strikes or pair their damage.
        # Let the normal turn processor see the complete batch instead.
        return attacks[0] if len(attacks) == 1 else None
    if is_check_card(text):
        return None
    typed = _TO_HIT.search(text) or _ATTACK_IS.search(text) or (_BARE.fullmatch(text) if due else None)
    if due and not typed and declares_attack_roll(text):
        typed = re.search(r"\s[-–—]\s*(\d{1,2})[.!]?$", text)
    if typed:
        return Attack(int(typed[1]), natural, damage)
    if natural in (1, 20) and (due or re.search(r"\battack|\bto hit\b", text, re.I)):
        return Attack(natural, natural, damage)
    return None


def only_damage(content: str) -> bool:
    """A message that reports damage and nothing else: a damage card, a loose damage die, "7 damage"."""
    text = _NOTE.sub("", content)
    if _TYPED_DAMAGE.fullmatch(text):
        return True
    labels = [m[3] or "" for m in _CLAUSE.finditer(text)]
    if labels:
        return all(not _is_attack(label) and (re.search(r"\bdamage\b", label, re.I)
                   or ("d20" not in label.lower() and re.search(r"\bd\d|\dd\d", label, re.I))) for label in labels)
    return False


def declares_attack_roll(text: str) -> bool:
    """Whether a player who is about to roll means their attack, with or without its damage."""
    return bool(re.search(r"\b(?:attack(?:ing)?|to hit|swing|shoot|fire|strike)\b", text, re.I)
                and (not re.search(r"\bdamage\b", text, re.I)
                     or re.search(r"\b(?:attack|to hit)\b[^.!?\n]{0,30}?(?:\b(?:and|then|plus)\b|[&+,/])"
                                  r"[^.!?\n]{0,30}?\bdamage\b", text, re.I)))


def _named(text: str, creatures: List[dict]) -> List[dict]:
    """The creatures a player's words name: whole names first, then a word that belongs to only one name."""
    found, rest = [], text.casefold()
    names = sorted({c["name"].casefold() for c in creatures if c.get("name")}, key=len, reverse=True)
    for name in names:
        rest, hits = re.subn(rf"\b{re.escape(name)}(?:s|es)?\b", " | ", rest)
        if hits:
            found.append(name)
    if not found:
        for word in {w for w in re.findall(r"[^\W\d_]{4,}", rest)}:
            owners = [n for n in names if re.search(rf"\b{re.escape(word)}\b", n)]
            if len(owners) == 1:
                found.append(owners[0])
    return [c for c in creatures if c.get("name") and c["name"].casefold() in found]


def pick_targets(creatures: List[dict], said: List[str], attacker: dict) -> List[dict]:
    """Who the attack is aimed at. More than one creature when the player's words fit several.

    The player's words come first, the newest attack before any other remark. Their Foundry target settles
    a shared name, and stands in when they named nobody. Failing both, the only living enemy.
    """
    others = [c for c in creatures if c.get("id") != attacker.get("id") and c.get("hp") != 0]
    # Foundry's "rolled N for ..." suffix names the item, not the target.
    newest = [_CLAUSE.sub(lambda m: "" if m[3] else m[0], text) for text in reversed(said)]
    named: List[dict] = []
    for text in [t for t in newest if _ATTACK_WORDS.search(t)] + [t for t in newest if not _ATTACK_WORDS.search(t)]:
        named = _named(text, others)
        if not named:
            named = [c for c in others if c.get("actorName") and re.search(rf"\b{re.escape(c['actorName'])}\b", text, re.I)]
        if named:
            break
    named = [c for c in named if c.get("hostile")] or named
    aimed = [c for c in others if c.get("targeted")]
    if named:
        return [c for c in named if c in aimed] or named
    if aimed:
        return aimed
    enemies = [c for c in others if c.get("hostile")]
    return enemies if len(enemies) == 1 else []


def hits(attack: Attack, targets: List[dict]) -> Optional[bool]:
    """Whether the attack lands, or None if that depends on which creature was meant or on an unknown AC."""
    if not targets:
        return None
    if attack.natural in (1, 20):
        return attack.natural == 20
    if any(isinstance(t.get("ac"), bool) or not isinstance(t.get("ac"), (int, float)) for t in targets):
        return None
    outcomes = {attack.total >= t["ac"] for t in targets}
    return outcomes.pop() if len(outcomes) == 1 else None


async def live_creatures(foundry, user_id: str) -> List[dict]:
    """Raises when Foundry gives no answer: an unknown AC must never be read as a miss."""
    reply = await foundry.execute_js(_TARGETS_JS % json.dumps(user_id))
    creatures = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(creatures, list):
        raise RuntimeError("Foundry did not return the creatures on the map")
    return creatures
