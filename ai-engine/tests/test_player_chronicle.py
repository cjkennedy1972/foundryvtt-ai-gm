import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from actions.campaign_chronicle import (
    AdvanceCampaignTimeAction,
    PublishRecapAction,
    publish_clue,
    publish_faction_update,
    publish_quest,
    publish_recap,
)
import actions.campaign_chronicle as chronicle
from campaign.player_chronicle import public_narrations, render_faction_update, render_quest_board, render_recap, slug


class Foundry:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def execute_js(self, code):
        self.calls.append(code)
        return {"result": self.result}

    async def chat_message(self, *args, **kwargs):
        self.chat = (args, kwargs)
        return {"success": True}


class ActiveDatabase:
    async def get_active_session_info(self):
        return {"campaign": "Krynn"}


def run(coro):
    return asyncio.run(coro)


def test_quest_board_escapes_player_authored_text_and_keeps_deadline():
    rendered = render_quest_board([{"title": "<Dragon>", "summary": "Pay <b>attention</b>",
                                    "deadline": "The third day"}])
    assert "&lt;Dragon&gt;" in rendered
    assert "&lt;b&gt;attention&lt;/b&gt;" in rendered
    assert "The third day" in rendered


def test_faction_updates_and_recap_escape_html_and_allow_local_illustration():
    assert "&lt;spy&gt;" in render_faction_update("Guild", "<spy>")
    recap = render_recap("Session 2", "The party <escaped>", "worlds/krynn/art/recap.webp")
    assert "worlds/krynn/art/recap.webp" in recap
    assert "&lt;escaped&gt;" in recap
    assert "javascript:" not in render_recap("Session", "text", "javascript:alert(1)")


def test_quest_title_slug_is_stable():
    assert slug("  The Red Dragon! ") == "the-red-dragon"


def test_public_recap_source_excludes_private_and_language_tagged_speech():
    rows = [
        {"role": "assistant", "content": '{"type":"narrate","text":"The gate opens."}'},
        {"role": "assistant", "content": '{"type":"speak","text":"Private","whisper_to":"u1"}'},
        {"role": "assistant", "content": '{"type":"speak","text":"Elvish","language":"elvish"}'},
        {"role": "user", "content": "Private player message"},
    ]
    assert public_narrations(rows) == ["The gate opens."]


def test_recap_rejects_external_and_traversal_image_paths():
    for path in ("https://example.com/a.webp", "../secret.webp"):
        with pytest.raises(ValueError):
            PublishRecapAction(title="Recap", recap="A tale", image_src=path)
    assert AdvanceCampaignTimeAction(days=30, reason="travel").days == 30
    with pytest.raises(ValueError):
        AdvanceCampaignTimeAction(days=31, reason="travel")


def test_publish_quest_emits_persistent_player_journal_update():
    foundry = Foundry({"ok": True, "journal_id": "journal-1", "quest_id": "the-red-dragon"})
    state = SimpleNamespace(db=ActiveDatabase())
    result = run(publish_quest("The Red Dragon", deadline="Third day", foundry=foundry, app_state=state))
    assert result["success"] and result["quest_id"] == "the-red-dragon"
    code = foundry.calls[0]
    assert "ownership:{default:2}" in code
    assert "entry.flags?.['aigm-control-panel']" in code
    assert "flags.aigm-control-panel.quests" in code
    assert "rpgx-quest-log" in code
    assert "Third day" in code


def test_faction_can_be_recorded_without_exposing_gm_only_update():
    foundry = Foundry({"ok": True, "visible": False})
    state = SimpleNamespace(db=ActiveDatabase())
    result = run(publish_faction_update("Knights", "Secret move", visible_to_players=False, foundry=foundry, app_state=state))
    assert result["success"]
    assert "ownership:{default:0}" in foundry.calls[0]
    assert "flags.aigm-control-panel.updates" in foundry.calls[0]
    assert "Secret move" in foundry.calls[0]


def test_clue_whispers_only_to_polyglot_verified_readers(monkeypatch):
    foundry = Foundry({"ok": True})
    monkeypatch.setattr(chronicle, "tongue", AsyncMock(return_value={
        "key": "elvish", "label": "Elvish", "understand": ["user-1"], "lost": ["user-2"],
    }))
    result = run(publish_clue("Inscription", "A secret", "Elvish", foundry=foundry))
    assert result["success"]
    assert foundry.chat[1]["whisper"] == ["user-1"]
    assert "A secret" in foundry.chat[0][0]


def test_clue_is_not_sent_when_language_audience_cannot_be_verified(monkeypatch):
    foundry = Foundry({"ok": True})
    monkeypatch.setattr(chronicle, "tongue", AsyncMock(return_value={
        "key": "elvish", "label": "Elvish", "understand": [], "lost": ["user-2"],
    }))
    result = run(publish_clue("Inscription", "A secret", "Elvish", foundry=foundry))
    assert not result["success"]
    assert not hasattr(foundry, "chat")


def test_illustrated_recap_is_persistent_and_player_visible():
    foundry = Foundry({"ok": True, "journal_id": "recap-1"})
    state = SimpleNamespace(db=ActiveDatabase())
    result = run(publish_recap("Session 1", "The party escaped.", "art/recap.png", foundry=foundry, app_state=state))
    assert result["success"]
    assert "ownership:{default:2}" in foundry.calls[0]
    assert "art/recap.png" in foundry.calls[0]
