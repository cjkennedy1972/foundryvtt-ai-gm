"""Native D&D5e links use the player's chosen token, just like Argon."""
import re

from foundry.client import FoundryClient


def roll_link(question):
    if "[[/" in question or not re.search(r"\b(?:roll|check|save|saving throw)\b", question, re.I):
        return ""
    text = question.lower().replace("*", "").replace("_", " ").replace("-", " ")
    if re.search(r"\b(attack|damage|initiative|death)\b", text):
        return ""
    save = re.search(r"\b(?:save|saving throw)\b", text)
    for codes, option in ((FoundryClient._SKILL_ABBR, "skill"), (FoundryClient._ABILITY_ABBR, "ability")):
        if save and option == "skill":
            continue
        matches = {code for name, code in codes.items() if re.search(rf"\b{name}\b", text)}
        if len(matches) > 1:
            return ""
        if matches:
            if not any(re.search(rf"\b{name}\b(?: \(\w+\))?[) ]*(?:check|save|saving throw)\b|\broll (?:for )?(?:an? )?(?:wisdom \()?{name}\b", text)
                       for name, code in codes.items() if code in matches):
                return ""
            command = "save" if save else "check"
            return f" [[/{command} {option}={matches.pop()}]]"
    return ""
