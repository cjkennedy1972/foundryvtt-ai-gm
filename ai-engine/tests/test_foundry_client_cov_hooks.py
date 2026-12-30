"""FoundryClient context setters."""
import asyncio


import foundry.client as client_mod
from foundry.client import FoundryClient


def run(coro):
    return asyncio.run(coro)


# ── context setters ──────────────────────────────────────────────────────────

def test_context_truncation_at_limit(monkeypatch):
    monkeypatch.setattr(client_mod.settings, "context_max_chars", 10)
    c = FoundryClient()
    run(c.set_npc_context("x" * 25))
    run(c.set_world_context("short"))
    run(c.set_ai_tone("grim"))
    assert c._npc_context == "x" * 10
    assert c._world_context == "short"
    assert c._ai_tone == "grim"
