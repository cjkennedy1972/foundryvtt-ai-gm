#!/usr/bin/env python3
"""
Regression test: the LLM output-token reservation is bounded and configurable.

A hardcoded 8192 output reservation collided with small model context windows —
prompt + max_tokens exceeded n_ctx and the server returned 400 ~half the time,
stalling the encounter. _max_tokens must come from settings.llm_max_output_tokens
(default 2048), not a giant constant.

Run:
    cd ai-engine && python -m pytest tests/test_llm_output_cap.py -v
"""

import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings
from llm.manager import LLMManager


def test_default_output_cap_is_small():
    assert settings.llm_max_output_tokens <= 4096


def test_manager_uses_configured_cap():
    mgr = LLMManager()
    assert mgr._max_tokens == (settings.llm_max_output_tokens or 2048)
    assert mgr._max_tokens != 8192



@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["", "none"])
async def test_reasoning_effort_reaches_every_kind_of_turn_only_when_set(monkeypatch, effort):
    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        message = {"content": '{"actions": []}'}
        if sent[-1].get("stream"):
            return httpx.Response(200, text="data: " + json.dumps({"choices": [{"delta": message}]}) + "\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(settings, "llm_reasoning_effort", effort)
    monkeypatch.setattr(settings, "llm_min_call_interval", 0)
    mgr = LLMManager()
    mgr._http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    await mgr.generate("hi")
    await mgr.generate_text("hi")
    async for _ in mgr.generate_stream("hi"):
        pass
    assert [p.get("reasoning_effort") for p in sent] == [effort or None] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_json_mode_can_be_left_out_for_servers_that_reject_it(monkeypatch, enabled):
    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        message = {"content": '{"actions": []}'}
        if sent[-1].get("stream"):
            return httpx.Response(200, text="data: " + json.dumps({"choices": [{"delta": message}]}) + "\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(settings, "llm_json_mode", enabled)
    monkeypatch.setattr(settings, "llm_min_call_interval", 0)
    mgr = LLMManager()
    mgr._http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    await mgr.generate("hi")
    async for _ in mgr.generate_stream("hi"):
        pass
    assert [p.get("response_format") for p in sent] == [{"type": "json_object"} if enabled else None] * 2


if __name__ == "__main__":
    test_default_output_cap_is_small()
    test_manager_uses_configured_cap()
    print("All LLM output-cap tests passed.")
