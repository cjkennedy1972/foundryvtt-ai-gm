"""Local GM review index. A new, moved, or unreviewed illustration is never auto-shared."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "campaign_assets" / "handouts"


def catalog(world):
    if not isinstance(world, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", world):
        return []
    try:
        return json.loads((ROOT / f"{world}.json").read_text())
    except (OSError, ValueError):
        return []


def suggestions(data, query):
    text = (str(data.get("name", "")) + " " + query).lower()
    words = set(re.findall(r"[a-z]{5,}", text))
    lines = []
    for row in catalog(data.get("world")):
        if row["group"] != "Ready" or row.get("private"):
            continue
        if words.intersection(re.findall(r"[a-z]{5,}", row["title"].lower())):
            lines.append(f"{row['title']} (journal={row['j']}, page={row['p']}, image_index={row['i']})")
    return ("Reviewed illustrations. Only show_image when the party actually sees the subject:\n" +
            "\n".join(lines[:4])) if lines else ""
