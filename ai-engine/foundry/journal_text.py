"""Reading an adventure's journal pages as plain text, a room at a time."""

import html
import re
from typing import List, Tuple


def key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", html.unescape(text).lower().replace("’", "").replace("'", "")).strip()


def plain_text(markup: str) -> str:
    """Journal HTML as plain text: enrichers reduced to what they display, and
    the boxed text a GM reads aloud marked as such."""
    t = re.sub(r"\s+", " ", markup or "")        # a line break in the source is only a space
    t = re.sub(r"<figure.*?</figure>", "", t)
    t = re.sub(r"<(aside|blockquote)\b[^>]*>(.*?)</\1>", r"\nREAD ALOUD: \2\n", t, flags=re.S)
    t = re.sub(r"</(p|h\d|li|tr|div)>|<br\s*/?>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"(?:@|&)\w+\[[^\]]*\]\{([^}]*)\}", r"\1", t)
    t = re.sub(r"\[\[/\w+[^\]]*\]\]\{([^}]*)\}", r"\1", t)
    t = re.sub(r"\[\[/(?:check|save|skill)\s+(\w+)\s+(\d+)[^\]]*\]\]", r"DC \2 \1 check", t)
    t = re.sub(r"\[\[/\w+\s*([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"READ ALOUD:\s+", "READ ALOUD: ", t)
    return "\n".join(line.strip() for line in t.splitlines() if line.strip())


def sections(page: str) -> List[Tuple[int, str, int, int]]:
    """(heading level, heading key, where its body starts, where the heading starts)."""
    return [(int(m.group(1)), key(re.sub(r"<[^>]+>", "", m.group(2))), m.end(), m.start())
            for m in re.finditer(r"<h([1-6])\b[^>]*>(.*?)</h\1>", page, re.S)]


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def room_text(page: str, label: str) -> str:
    """The part of a journal page about the pin `label`: from its heading to
    the next one of the same rank. "" when the page has no such heading."""
    heads = sections(page)
    for i, (level, name, body, _start) in enumerate(heads):
        if name == key(label):
            end = next((s for lv, _k, _b, s in heads[i + 1:] if lv <= level), len(page))
            return plain_text(page[body:end])
    return ""


def place_text(page: str, labels: List[str]) -> str:
    """What the page says about the whole place, ahead of its first room:
    ceilings, light, flooding. "" when the page isn't split into these rooms."""
    keys = {key(x) for x in labels}
    heads = sections(page)
    first = next((i for i, h in enumerate(heads) if h[1] in keys), None)
    if first is None:
        return ""
    chapter = next((h for h in reversed(heads[:first]) if h[0] <= 2), None)
    return plain_text(page[chapter[2] if chapter else 0:heads[first][3]])
