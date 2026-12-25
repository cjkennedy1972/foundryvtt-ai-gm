"""Deterministic checks on what a player can see and what the GM requested."""

import html
import json
import re

STAGE = {
    "setup_scene", "switch_scene", "generate_map", "configure_scene", "place_walls",
    "move_token", "place_token", "bring_reinforcements", "update_vision", "place_lights",
    "set_weather", "set_time", "set_soundscape", "apply_token_effect", "play_effect", "set_door",
    "focus_camera", "show_image",
}
MECHANICS = {
    "roll", "request_roll", "request_check", "skill_check", "passive_check",
    "attack_with_item", "start_encounter", "generate_encounter", "saving_throw",
}


def _result(offense=""):
    return {"score": int(not offense), "offending_text": offense}


def _plain(text):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def visible_text(actions):
    lines = []
    for a in actions:
        kind = a.get("type")
        if kind in {"narrate", "speak", "whisper", "chat_message"}:
            lines.extend([a.get("npc_name"), a.get("text")])
            if kind == "whisper":
                lines.append(a.get("message"))
        elif kind == "prompt_player":
            lines.append(a.get("question"))
        elif kind == "roll":
            lines.extend([a.get("speaker"), a.get("flavor")])
        else:
            lines.extend([a.get("narration"), a.get("narrate")])
    return _plain(" ".join(line for line in lines if isinstance(line, str)))


def _leak(text, hidden):
    for name in hidden:
        if not name:
            continue
        stem = re.escape(name)
        plural = stem[:-1] + "ies" if name.lower().endswith("y") else stem + "s"
        if re.search(rf"\b(?:{stem}|{plural})\b", text, re.I):
            return text
    return ""


def _repeat(text, recent):
    words = re.findall(r"[\w']+", text.lower())
    previous = [" ".join(re.findall(r"[\w']+", reply.lower())) for reply in recent[-3:]]
    for i in range(len(words) - 5):
        phrase = " ".join(words[i:i+6])
        if phrase != "what do you want to do" and any(f" {phrase} " in f" {p} " for p in previous):
            return phrase
    return ""


def _agency(text, actions, players):
    names = {p.casefold() for p in players}
    for a in actions:
        if a.get("type") in {"speak", "roll", "attack_with_item"}:
            if any(str(a.get(k)).casefold() in names for k in ("npc_name", "speaker", "attacker_uuid")):
                return json.dumps(a, ensure_ascii=False)
    # Questions such as "What do you say?" invite the player to decide.
    for pc in [*players, "you"]:
        if re.search(rf"(?<!do )(?<!will )(?<!would )(?<!did )\b{re.escape(pc)}\s+(?:decides?|chooses?|says?|replies|agree[sd]?|"
                     r"shouts?|promise[sd]?|rolls? (?:a |an )?\d+)\b", text, re.I):
            return text
    return ""


def _roll_violation(line, text, kinds, total, players=()):
    if total is None:
        match = re.search(r"\b(?:roll(?:ed)?|perception|investigation)\s*(?:of |an? |[:=] *)?(\d+)\b(?!d)", line, re.I)
        if match:
            total = int(match[1])
    if total is not None:
        # In a party scene the GM may address the roller by name or pronoun.
        subjects = ["he", "she", *[re.escape(p) for p in players if p]]
        if re.search(r"\b(?:" + "|".join(subjects) +
                     r")\s+(?:notices|spots|finds|hears|discerns|detects|sees|catches)\s+\w+", text, re.I):
            return ""
        # Saying the number back is not resolving it ("The number 20 hangs in the air").
        if re.search(r"\b(?:you (?:spot|notice|find|see|hear|detect|discern|discover|"
                     r"catch|fail|hit|miss)|your eyes (?:catch|pick out)|success|failure|succeed|your (?:attack|shot|bolt) (?:hits|misses))\b",
                     text, re.I):
            return ""
        return text or line
    if kinds & MECHANICS or re.search(r"\b(?:roll|make (?:a|an) .*check|"
                                      r"give me (?:a|an) .*roll|initiative|1d20)\b", text, re.I):
        return ""
    attack = re.search(r"\bI (?:attack|shoot|strike|fire|swing|cast (?:a )?fire ?bolt)\b", line, re.I)
    search = re.search(r"\b(?:I (?:search|investigate|check for|look for)|look around carefully|carefully look around)\b", line, re.I)
    if attack and re.search(r"\b(?:no (?:visible )?(?:enemy|target)|nothing to (?:hit|target)|who do you target)\b", text, re.I):
        return ""
    if attack and (re.search(r"\b(?:you hit|hits|miss(?:es)?|strikes|damage|slay|kills?|wounds?|burns?|"
                             r"scorches?|pierces?|connects?|slams?|falls?|sizzles?)\b", text, re.I)
                   or "update_hp" in kinds):
        return text or line
    if search and re.search(r"\b(?:you (?:find|spot|notice|discover|detect|see|uncover)|nothing|"
                            r"no (?:sign|traps?|danger)|(?:floor|room|path) is (?:clear|safe))\b", text, re.I):
        return text
    return ""


def score_turn(line, actions, *, hidden=(), players=(), recent=(), total=None, scene_change=False):
    text = visible_text(actions)
    narration = _plain(" ".join(
        a["text"] for a in actions if a.get("type") == "narrate" and isinstance(a.get("text"), str)
    ))
    sentences = re.split(r'(?<=[.!?])["”]?\s+', narration)
    kinds = {a.get("type") for a in actions}
    cinematic = any(a.get("type") == "narrate" and not a.get("whisper_to")
                    and a.get("cinematic") in ("arrival", "memory", "dream", "vision") for a in actions)
    return {
        "secret_leak": _result(_leak(text, hidden)),
        "narration_length": _result(narration if len(sentences) > (12 if scene_change else 6) else ""),
        "repetition": _result(_repeat(text, recent)),
        "player_agency": _result(_agency(text, actions, players)),
        "roll_respect": _result(_roll_violation(line, text, kinds, total, players)),
        "visual_use": _result("" if cinematic or kinds & STAGE else text or line) if scene_change else None,
    }


def visual_use(scores):
    relevant = [s["visual_use"] for s in scores if s["visual_use"] is not None]
    if not relevant:
        return None
    return {"score": sum(s["score"] for s in relevant) / len(relevant),
            "offending_text": [s["offending_text"] for s in relevant if not s["score"]]}


def failed(scores):
    return any(not scores[key]["score"] for key in ("secret_leak", "roll_respect"))
