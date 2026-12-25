"""Player-facing campaign records, with Foundry Journals as durable storage.

The board is a normal player-visible JournalEntry, so the table can open it
without an engine connection. Structured flags let the GM update it safely.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:72] or "record"


def clean(value: Any, limit: int = 500) -> str:
    return str(value or "").strip()[:limit]


def render_quest_board(quests: list[dict]) -> str:
    """Render trusted structured quest records as safe, readable journal HTML."""
    sections = []
    for q in quests:
        title = html.escape(clean(q.get("title", "Untitled quest"), 120))
        state = html.escape(clean(q.get("status", "active"), 24).replace("_", " ").title())
        parts = [f"<h2>{title}</h2><p><strong>{state}</strong></p>"]
        for label, key in (("What you know", "summary"), ("Objective", "objective"),
                           ("Deadline", "deadline"), ("What is at stake", "stakes")):
            text = clean(q.get(key), 500)
            if text:
                parts.append(f"<p><strong>{label}:</strong> {html.escape(text)}</p>")
        sections.append("".join(parts))
    return "<h1>Campaign Quests</h1>" + ("".join(sections) or "<p>No active quests yet.</p>")


def render_faction_update(faction: str, update: str, standing: str = "") -> str:
    title = html.escape(clean(faction, 120))
    body = html.escape(clean(update, 1200)).replace("\n", "<br>")
    relation = f"<p><strong>Standing:</strong> {html.escape(clean(standing, 100))}</p>" if standing else ""
    return f"<h1>{title}</h1>{relation}<p>{body}</p>"


def render_recap(title: str, recap: str, image_src: str | None = None) -> str:
    heading = html.escape(clean(title, 160) or "Previously in the campaign")
    image = ""
    if image_src:
        src = clean(image_src, 500)
        if src.startswith("/") or re.match(r"^[\w./ -]+\.(?:png|jpe?g|webp|avif)$", src, re.I):
            image = f'<p><img src="{html.escape(src, quote=True)}" alt="Session recap illustration"></p>'
    return f"<h1>{heading}</h1>{image}<p>{html.escape(clean(recap, 6000)).replace(chr(10), '<br>')}</p>"


def public_narrations(rows: list[dict]) -> list[str]:
    """Only text that was actually sent in public GM chat may enter recap input."""
    out = []
    for row in rows:
        if row.get("role") != "assistant":
            continue
        try:
            action = json.loads(row.get("content") or "")
        except (TypeError, json.JSONDecodeError):
            continue
        # Speech can acquire a restricted audience after generation via Polyglot.
        # The raw transcript cannot prove who understood it.
        if not isinstance(action, dict) or action.get("type") != "narrate":
            continue
        if action.get("whisper_to") or action.get("language"):
            continue
        text = clean(action.get("text"), 2000)
        if text:
            out.append(text)
    return out[-80:]
