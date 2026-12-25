"""
LLM Manager — handles communication with the oMLX API.
"""

import asyncio
import contextlib
import contextvars
import time
from typing import List, Dict, Optional, AsyncGenerator, Any
import json
import logging
import re
import httpx

from config import settings
from llm.system_prompts import build_system_prompt
from context.reinforcer import ContextReinforcer
from utils.token_counter import estimate_tokens, estimate_message_tokens, trim_messages_to_budget
from llm.usage import TokenUsage, Usage

logger = logging.getLogger(__name__)

# Per-task usage-accounting override (see LLMManager.usage_scope).
_USAGE_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("llm_usage_override", default=None)


def _template_safe(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Reshape messages for chat templates that only accept one leading system message.

    Qwen-family templates (LocalAI's qwen3.8-27b-q8) raise InvalidArgument on a
    second system message, whether it follows the first or sits mid-conversation.
    The leading run folds into one system message; a later one (the periodic
    reinforcement) becomes a user note so it keeps its place near the end.
    """
    i = 0
    while i < len(messages) and messages[i].get("role") == "system":
        i += 1
    out = []
    if i:
        out.append({"role": "system", "content": "\n\n".join(m["content"] for m in messages[:i])})
    for m in messages[i:]:
        if m.get("role") == "system":
            m = {"role": "user", "content": f"[System note]\n{m['content']}"}
        out.append(m)
    return out



def _reply_text(data: Dict[str, Any]) -> str:
    """Return the assistant's text from a chat completion.

    Some hosts route output into ``reasoning`` (or ``reasoning_content``) and leave
    ``content`` empty, most often when ``response_format`` is json_object. The JSON is
    still in the reasoning field, so fall back to it rather than retrying an empty reply.
    """
    message = data["choices"][0]["message"]
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    reasoning = message.get("reasoning") or message.get("reasoning_content") or ""
    if isinstance(reasoning, str) and reasoning.strip():
        logger.info("LLM reply had empty content; using reasoning field (%d chars)", len(reasoning))
        return reasoning
    return content or ""

class LLMManager:
    # Context types resolved into the system prompt: (campaign_context key,
    # dynamic-override instance attribute). The loader getter is derived as
    # get_{key}_sync() — e.g. "npc_context" -> get_npc_context_sync().
    # Adding a new context type means adding one entry here, a matching
    # get_X_context_sync() on CampaignLoader, and a set_dynamic_X_context()
    # setter — not a new special-cased branch in the system_prompt property.
    _CONTEXT_FIELDS = (
        ("npc_context", "_dynamic_npc_context"),
        ("world_context", "_dynamic_world_context"),
        ("house_rules_context", "_dynamic_house_rules_context"),
        ("canon_context", "_dynamic_canon_context"),
    )

    def __init__(self, campaign_loader=None, model: Optional[str] = None):
        # Build endpoint URL with ?thinking=false query param (required for oMLX)
        base = settings.llm_base_url.rstrip("/")
        self._endpoint_url = f"{base}/chat/completions?thinking=false"

        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {settings.llm_api_key}"}
        )
        self.model = model or settings.model or "mlx-model"
        self._conversation_history: List[Dict] = []
        self._temperature = settings.temperature
        self._ai_tone = settings.ai_tone
        self._campaign_loader = campaign_loader
        # Output-token reservation. GM action JSON is short; an oversized value
        # (was 8192) collides with small model context windows — prompt+max_tokens
        # exceeds n_ctx and the server 400s — and inflates the history-trim margin.
        self._max_tokens = settings.llm_max_output_tokens or 2048
        effort = settings.llm_reasoning_effort
        self._reasoning = {"reasoning_effort": effort} if effort else {}
        self._json_format = {"response_format": {"type": "json_object"}} if settings.llm_json_mode else {}
        # Total context budget — driven by config so it tracks the model's real
        # window instead of a hardcoded value that could silently overflow it.
        self._max_history_tokens = settings.max_context_tokens or 50000
        self._current_scene = ""
        self._dynamic_npc_context = ""
        self._dynamic_world_context = ""
        self._dynamic_house_rules_context = ""
        self._dynamic_canon_context = ""
        self._custom_system_prompt: Optional[str] = None
        # Deduplication of parse-failure chat spam — only report once per window
        self._last_error_time = 0.0
        self._last_error_key: Optional[str] = None
        self._error_suppress_seconds = 30  # suppress duplicate errors within 30s

        # Context reinforcement — prevents drift in long sessions
        self._reinforcer = ContextReinforcer(
            anchor_facts=self._build_anchor_facts(),
            npc_summary="",
            world_summary="",
        )
        self._turn_count = 0  # Track turns for reinforcement

        # Cached system prompt — rebuilt only when campaign context changes
        self._system_prompt_cache: Optional[str] = None
        self._active_modules: List[str] = []

        # Concurrency locks to prevent race conditions on shared state
        self._history_lock = asyncio.Lock()  # Protects _conversation_history and _turn_count

        # Rate limiting — serialises LLM calls and enforces a minimum inter-call gap
        self._rate_lock = asyncio.Lock()
        self._last_call_time: float = 0.0
        self._usage: Optional[TokenUsage] = None
        self._usage_session_id: Optional[str] = None
        self._usage_campaign = ""

    def set_usage_tracker(self, tracker: Optional[TokenUsage]) -> None:
        """Attach durable accounting shared by all LLM managers."""
        self._usage = tracker

    def set_usage_context(self, session_id: Optional[str], campaign: str = "") -> None:
        """Set the session/campaign charged for subsequent calls."""
        self._usage_session_id, self._usage_campaign = session_id, campaign or ""

    @property
    def usage_context(self) -> tuple:
        """The (session_id, campaign) the current task's calls are charged to."""
        override = _USAGE_OVERRIDE.get()
        if override is not None:
            return override
        return self._usage_session_id, self._usage_campaign

    @contextlib.contextmanager
    def usage_scope(self, session_id: Optional[str], campaign: str = ""):
        """Charge calls made by *this task* to a session without touching the
        shared instance, so concurrent callers are never mis-billed."""
        token = _USAGE_OVERRIDE.set((session_id, campaign or ""))
        try:
            yield
        finally:
            _USAGE_OVERRIDE.reset(token)

    def reset_campaign_state(self) -> None:
        """Forget everything that belongs to the previous campaign: live
        canon/house-rules/NPC/world pushes (which outrank the loader's text)
        and the conversation history."""
        self._dynamic_npc_context = ""
        self._dynamic_world_context = ""
        self._dynamic_house_rules_context = ""
        self._dynamic_canon_context = ""
        self._conversation_history = []
        self._turn_count = 0
        self.invalidate_system_prompt()

    async def _before_llm_call(self, messages: List[Dict[str, Any]]) -> None:
        if self._usage:
            estimated_prompt = estimate_message_tokens(messages)
            await self._usage.before_call(
                *self.usage_context,
                estimated_prompt + self._max_tokens,
            )

    async def _record_llm_usage(self, data: dict, call_type: str = "chat", fallback_prompt: int = 0,
                                fallback_completion: int = 0) -> None:
        if not self._usage:
            return
        # A bookkeeping failure must not discard a reply that was already paid
        # for (and, in generate(), re-issue the call).
        try:
            usage = data.get("usage") or {}
            await self._usage.record(
                *self.usage_context,
                Usage(int(usage.get("prompt_tokens", fallback_prompt) or 0),
                      int(usage.get("completion_tokens", fallback_completion) or 0)),
                self.model, call_type,
            )
        except Exception:
            logger.error("Failed to record LLM usage", exc_info=True)

    async def close(self):
        """Close the underlying HTTP client to avoid resource leaks.

        Call during application shutdown to properly close sockets.
        """
        try:
            await self._http.aclose()
        except (OSError, asyncio.CancelledError, RuntimeError):
            # OSError: connection already closed
            # CancelledError: task cancelled during shutdown
            # RuntimeError: event loop closed
            pass

    def _build_anchor_facts(self) -> List[str]:
        """Retrieve the campaign-lore chunks most relevant to the current
        scene/NPCs via CampaignLoader.search_vault (BM25 over the vault),
        instead of a fixed truncated snippet of the world file.
        """
        if not self._campaign_loader:
            return []
        query = " ".join(filter(None, [self._current_scene, self._dynamic_npc_context[:300]]))
        if not query.strip():
            return []
        return self._campaign_loader.search_vault(query, max_results=5)

    def set_current_scene(self, scene_name: str) -> None:
        """Update the current scene and refresh anchor facts to match."""
        self._current_scene = scene_name or ""
        if self._reinforcer:
            self._reinforcer.anchor_facts = set(self._build_anchor_facts())

    async def update_context(self, npc_data=None, world_data=None):
        """Update the reinforcer's context from dynamic sources."""
        if npc_data:
            self._reinforcer.update_npc_summary(npc_data)
        if world_data:
            self._reinforcer.update_world_summary(world_data)
        # Update anchor facts
        self._reinforcer.anchor_facts = set(self._build_anchor_facts())

    def set_dynamic_npc_context(self, context: str) -> None:
        self._dynamic_npc_context = context
        self._system_prompt_cache = None

    def set_dynamic_world_context(self, context: str) -> None:
        self._dynamic_world_context = context
        self._system_prompt_cache = None

    def set_dynamic_house_rules_context(self, context: str) -> None:
        self._dynamic_house_rules_context = context
        self._system_prompt_cache = None

    def set_dynamic_canon_context(self, context: str) -> None:
        self._dynamic_canon_context = context
        self._system_prompt_cache = None

    @property
    def conversation_history(self) -> List[Dict]:
        return list(self._conversation_history)

    @property
    def system_prompt(self) -> str:
        """Build and return the system prompt from loaded context.

        Result is cached after first build. Call invalidate_system_prompt()
        whenever campaign context changes (e.g. new campaign loaded).
        """
        if self._system_prompt_cache is not None:
            return self._system_prompt_cache
        if self._custom_system_prompt is not None:
            self._system_prompt_cache = self._custom_system_prompt
            return self._system_prompt_cache
        # A live push (set_dynamic_*_context) must appear in the very next
        # turn's system prompt without waiting for a full vault reload — the
        # loader's get_*_context_sync() reads its in-memory snapshot from
        # campaign-load time, so a fresh push takes precedence over that
        # snapshot. Applied uniformly to every context type through one
        # resolution loop rather than as a special case per type — the
        # earlier version only special-cased house_rules/canon, which left
        # set_dynamic_npc_context/set_dynamic_world_context (called from
        # scene/awareness.py) silently without effect on prompt content.
        resolved = {}
        for key, dynamic_attr in self._CONTEXT_FIELDS:
            loader_value = ""
            if self._campaign_loader:
                loader_value = getattr(self._campaign_loader, f"get_{key}_sync")() or ""
            resolved[key] = getattr(self, dynamic_attr) or loader_value

        self._system_prompt_cache = build_system_prompt(
            game_state="",
            npc_context=resolved["npc_context"],
            world_context=resolved["world_context"],
            house_rules_context=resolved["house_rules_context"],
            canon_context=resolved["canon_context"],
            custom_tone=settings.ai_tone,
            active_modules=getattr(self, "_active_modules", None),
        )
        return self._system_prompt_cache

    def invalidate_system_prompt(self):
        """Force the system prompt to be rebuilt on the next call."""
        self._system_prompt_cache = None

    def refresh_campaign_context(self) -> None:
        """After the campaign's files change (CampaignLoader.reload): rebuild
        the system prompt and re-pick the scene's lore anchors, which were
        otherwise chosen from the old files until the next scene change."""
        # Scene changes push the loader's NPC and world text in as dynamic
        # context, which outranks the loader's; left set, the prompt kept the
        # pre-reload copy. They are only ever copies of the loader, so drop
        # them. Canon and house rules pushes are live edits and stay.
        self._dynamic_npc_context = ""
        self._dynamic_world_context = ""
        self.invalidate_system_prompt()
        if self._reinforcer:
            self._reinforcer.anchor_facts = set(self._build_anchor_facts())

    def set_active_modules(self, modules: List[str]) -> None:
        """Update the active module list and invalidate the prompt cache."""
        self._active_modules = modules or []
        self._system_prompt_cache = None

    def set_system_prompt(self, prompt: str):
        """Allow the caller to override the system prompt with custom context."""
        self._custom_system_prompt = prompt
        self._system_prompt_cache = prompt

    def _build_prompt_messages(
        self,
        user_message: str,
        game_state_summary: str = "",
        extra_context: str = "",
        include_history: bool = True,
        include_reinforcement: bool = True,
        _skip_turn_increment: bool = False,
    ) -> List[Dict[str, Any]]:
        messages: List[Dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]

        if game_state_summary:
            messages.append({
                "role": "system",
                "content": f"CURRENT GAME STATE:\n{game_state_summary}",
            })

        if extra_context:
            messages.append({
                "role": "system",
                "content": f"ADDITIONAL CONTEXT:\n{extra_context}",
            })

        if include_reinforcement and self._reinforcer and not _skip_turn_increment:
            # Turn count increment is protected by the _history_lock held in the caller
            self._turn_count += 1
            if self._turn_count % 3 == 0:
                # No active_state here. This used to read self._game_state,
                # which __init__ set to None and nothing ever assigned, so the
                # branch could not fire. Game state already reaches the model
                # on every turn through generate(game_state_summary=...);
                # ContextReinforcementManager's periodic pass is what supplies
                # a state dict to get_reinforcement.
                # Nor extra_context: it is already in this very prompt, above.
                reinforcement = self._reinforcer.get_reinforcement()
                if reinforcement:
                    messages.append({"role": "system", "content": reinforcement})
                    logger.info(f"[Context] Reinforcement injected (turn #{self._turn_count})")

        if include_history:
            # Reserve what this turn already spends beside the system prompt.
            # The budget used to cover only the system prompt and the reserved
            # output, so history filled the gap as if CURRENT GAME STATE and
            # ADDITIONAL CONTEXT were free — and they go out on every turn.
            self._trim_history(reserved=sum(
                estimate_tokens(m["content"]) for m in messages[1:]
            ))
            messages.extend(self._conversation_history)

        messages.append({"role": "user", "content": user_message})
        return messages

    async def remember_combat(self, summary: str) -> None:
        """Record one line about a fight in the narrative history.

        Combat NPC turns do not persist (thirty per fight would evict the
        story), so without this the GM would have no record that a battle
        happened at all.
        """
        if not summary or not summary.strip():
            return
        async with self._history_lock:
            self._conversation_history.append({"role": "user", "content": "[Combat resolved]"})
            self._conversation_history.append({"role": "assistant", "content": summary.strip()})
            self._trim_history()

    async def restore_history(self, messages: List[Dict]) -> None:
        """Seed an empty history from the raw log after a restart, so the GM
        resumes mid-session with the recent exchanges. No-op if play has
        already started in this process."""
        async with self._history_lock:
            if self._conversation_history:
                return
            self._conversation_history = list(messages)
            self._trim_history()

    def _trim_history(self, reserved: int = 0):
        """Trim conversation history to stay within token limits.

        Uses the centralized token counter to estimate tokens consistently.
        Keeps the most recent messages within the available budget.

        Available budget = max_context - max_output - system_prompt
                           - reserved - 500 (safety margin)

        `reserved` is whatever else this turn is sending: the CURRENT GAME
        STATE and ADDITIONAL CONTEXT blocks, and the reinforcement block when
        one fires. Leaving them out let a full history plus a busy scene
        assemble past the cap.
        """
        # Calculate available budget for conversation history
        system_prompt_tokens = estimate_tokens(self.system_prompt) + 50  # 50 for framing
        budget = (
            self._max_history_tokens - self._max_tokens
            - system_prompt_tokens - max(0, reserved) - 500
        )

        if budget <= 0:
            # If system prompt alone exceeds budget, keep last 2 messages only
            if len(self._conversation_history) > 2:
                self._conversation_history = self._conversation_history[-2:]
            return

        # Trim conversation history to fit budget
        # This uses the centralized trim_messages_to_budget function
        self._conversation_history = trim_messages_to_budget(
            self._conversation_history,
            budget,
            always_keep_system=False
        )

    async def _acquire_rate_limit(self) -> None:
        """Serialises LLM callers and enforces a minimum inter-call gap."""
        min_interval = settings.llm_min_call_interval
        async with self._rate_lock:
            if min_interval > 0:
                now = time.monotonic()
                wait = min_interval - (now - self._last_call_time)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_call_time = time.monotonic()

    async def generate(
        self,
        user_message: str,
        game_state_summary: str = "",
        extra_context: str = "",
        include_history: bool = True,
        persist_history: bool = True,
    ) -> Dict:
        """
        Send a user message to the LLM and return the parsed action response.

        Args:
            user_message: The player's message or input
            game_state_summary: Current game state for context
            extra_context: Additional context (NPC info, scene details, etc.)
            include_history: Replay the conversation history to the model.
            persist_history: Append this exchange to the conversation history.

        Both default True, which is the narrative path. Combat NPC turns pass
        False for each: they carry their whole world in extra_context, and
        thirty of them per fight would otherwise evict the story they are
        supposed to be part of.

        Returns:
            Dict with 'actions' key containing list of action dicts
        """
        await self._acquire_rate_limit()
        # _history_lock is held across the full snapshot → HTTP call → write cycle
        # (fixes #1: trim before snapshot; fixes #5: prevents concurrent calls from
        # interleaving history pairs; fixes #8: fallback appends to keep context coherent)
        async with self._history_lock:
            messages = self._build_prompt_messages(
                user_message=user_message,
                game_state_summary=game_state_summary,
                extra_context=extra_context,
                include_history=include_history,
            )

            start_time = time.perf_counter()
            # Up to 2 attempts: a local model occasionally emits prose or truncated
            # JSON. Rather than dropping the player's turn silently, retry once with a
            # strict corrective nudge, then fall back to a neutral narration so the
            # table always gets *something* back.
            attempt_messages = messages
            last_parse_error = None
            for attempt in range(2):
                try:
                    payload = {
                        "model": self.model,
                        "messages": _template_safe(attempt_messages),
                        "temperature": self._temperature,
                        "max_tokens": self._max_tokens,
                        **self._reasoning,
                        "top_p": 0.9,
                        **self._json_format,
                    }
                    await self._before_llm_call(attempt_messages)
                    resp = await self._http.post(self._endpoint_url, json=payload, timeout=120)
                    resp.raise_for_status()
                    data = resp.json()
                    content = _reply_text(data)
                    await self._record_llm_usage(data, fallback_prompt=estimate_message_tokens(attempt_messages),
                                                 fallback_completion=estimate_tokens(content))
                except Exception as e:
                    # Network/HTTP/transport failure — suppress duplicate spam then raise.
                    import time as _time
                    now = _time.time()
                    error_key = type(e).__name__
                    if getattr(self, '_last_error_key', None) == error_key and \
                            now - self._last_error_time < self._error_suppress_seconds:
                        logger.debug(f"Suppressed duplicate LLM error: {e}")
                        raise
                    self._last_error_key = error_key
                    self._last_error_time = now
                    # Surface the server's response body — a 400 from a local
                    # OpenAI server almost always says exactly why (e.g. context
                    # length exceeded), which a bare HTTPStatusError hides.
                    body = ""
                    _resp = getattr(e, "response", None)
                    if _resp is not None:
                        try:
                            body = f" | body: {_resp.text[:300]}"
                        except Exception:
                            # Deliberately silent: this enriches the error
                            # logged on the next line. Logging a failure to
                            # read the body would bury the actual error.
                            pass
                    logger.error(f"LLM generation failed: {e}{body}", exc_info=True)
                    raise

                # Extract JSON from response. Qwen3.6 may prepend thinking text before
                # the JSON object. Use balanced-brace counting to find the complete JSON.
                try:
                    json_str = self._extract_json(content)
                    result = json.loads(json_str)
                    if not isinstance(result, dict) or "actions" not in result:
                        raise ValueError("reply JSON has no 'actions' key")
                except (ValueError, json.JSONDecodeError) as e:
                    last_parse_error = e
                    logger.warning(f"LLM response not parseable (attempt {attempt + 1}/2): {e}")
                    self._log_unparseable_reply(data, content, attempt + 1)
                    # Role "user", not "system": oMLX rejects a system message
                    # that isn't first in the list with 400, which turned this
                    # retry into a hard failure (lost the session opening).
                    attempt_messages = messages + [{
                        "role": "user",
                        "content": (
                            "[SYSTEM] Your previous reply was not valid JSON. Respond with ONLY a single "
                            "JSON object containing an \"actions\" array — no prose, no code fences."
                        ),
                    }]
                    continue

                # Append to history (already holding _history_lock)
                if persist_history:
                    self._conversation_history.append({"role": "user", "content": user_message})
                    self._conversation_history.append({"role": "assistant", "content": json_str})
                    self._trim_history()

                elapsed = time.perf_counter() - start_time
                logger.info(
                    f"[LLM] generate completed in {elapsed:.2f}s; "
                    f"actions={len(result.get('actions', []))}"
                )
                return result

            # Both attempts failed — record the exchange so LLM context stays
            # aligned with the DB (caller still saves user_message to DB).
            fallback_text = "The GM pauses a moment, gathering the threads of the tale…"
            if persist_history:
                self._conversation_history.append({"role": "user", "content": user_message})
                self._conversation_history.append({
                    "role": "assistant",
                    "content": json.dumps({"actions": [{"type": "narrate", "text": fallback_text}]})
                })
                self._trim_history()
            elapsed = time.perf_counter() - start_time
            logger.error(
                f"LLM produced no parseable JSON after retries in {elapsed:.2f}s: {last_parse_error}"
            )
            return {
                "actions": [{
                    "type": "narrate",
                    "text": fallback_text,
                }]
            }

    async def generate_text(
        self,
        user_message: str,
        system_prompt: str = "You are a helpful AI Game Master assistant. Answer the GM's questions directly and conversationally.",
        context: str = ""
    ) -> str:
        """Send a message and return plain text — no JSON parsing, no tool execution.

        Use for direct GM chat where we want a conversational response, not game actions.
        """
        await self._acquire_rate_limit()
        messages = [{"role": "system", "content": system_prompt}]
        if context:
            messages.append({"role": "system", "content": context})
        messages.append({"role": "user", "content": user_message})

        payload = {
            "model": self.model,
            "messages": _template_safe(messages),
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            **self._reasoning,
            "top_p": 0.9,
        }
        await self._before_llm_call(messages)
        resp = await self._http.post(self._endpoint_url, json=payload, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        await self._record_llm_usage(data, call_type="text",
                                     fallback_prompt=estimate_message_tokens(messages),
                                     fallback_completion=estimate_tokens(_reply_text(data)))
        return _reply_text(data).strip()

    async def generate_stream(
        self,
        user_message: str,
        game_state_summary: str = "",
        extra_context: str = ""
    ) -> AsyncGenerator[str, None]:
        """Stream the LLM response token by token."""
        await self._acquire_rate_limit()
        async with self._history_lock:
            messages = self._build_prompt_messages(
                user_message=user_message,
                game_state_summary=game_state_summary,
                extra_context=extra_context,
            )
        # LLM_TOKEN_BUDGET is enforced here, same as generate/generate_text.
        # This is the path every player turn takes (ChatListener uses streaming
        # narration), so leaving it out meant the cap only ever applied to
        # combat NPC turns and a session ran arbitrarily far past its budget.
        # Raises TokenBudgetExceeded after firing on_exhausted, which puts the
        # table into degraded mode.
        await self._before_llm_call(messages)

        try:
            payload = {
                "model": self.model,
                "messages": _template_safe(messages),
                "temperature": self._temperature,
                "max_tokens": self._max_tokens,
                **self._reasoning,
                "stream": True,
                **self._json_format,
            }
            async with self._http.stream("POST", self._endpoint_url, json=payload, timeout=300) as resp:
                resp.raise_for_status()
                full_content = ""
                stream_usage = {}
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:]  # Strip "data: " prefix
                    if data_str.strip() == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                        if chunk.get("usage"):
                            stream_usage = chunk["usage"]
                        delta = chunk["choices"][0]["delta"]
                        if delta.get("content"):
                            full_content += delta["content"]
                            yield delta["content"]
                    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                        # IndexError: the usage-only final chunk of an
                        # OpenAI-style stream has "choices": [] — it must not
                        # abort a reply that has already streamed.
                        continue

            await self._record_llm_usage(
                {"usage": stream_usage}, call_type="stream",
                fallback_prompt=estimate_message_tokens(messages),
                fallback_completion=estimate_tokens(full_content),
            )

            # Store extracted JSON in history (strip thinking text), guarding the
            # shared history against concurrent access from generate().
            try:
                clean_content = self._extract_json(full_content)
            except ValueError:
                # Some models answer rests/initiative in prose. Keep history JSON
                # by storing it as a narrate action; the stream consumer
                # (ChatListener._parse_actions) narrates the same text.
                logger.warning(
                    f"LLM stream reply had no JSON ({len(full_content)} chars); "
                    f"stored as narrate: {full_content[:80]!r}"
                )
                clean_content = json.dumps({"actions": [{"type": "narrate", "text": full_content.strip()}]})
            async with self._history_lock:
                self._conversation_history.append({"role": "user", "content": user_message})
                self._conversation_history.append({"role": "assistant", "content": clean_content})
                self._trim_history()

        except Exception as e:
            logger.error(f"LLM streaming failed: {e}", exc_info=True)
            raise

    @staticmethod
    def _log_unparseable_reply(data: Any, content: Any, attempt: int) -> None:
        """Log what the server actually returned when a reply has no JSON in it.

        Empty replies come back as HTTP 200 with no content; the finish reason, usage
        and message fields say whether the output was cut off, the reasoning used it up,
        or the server returned nothing at all.
        """
        try:
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            text = content if isinstance(content, str) else repr(content)
            logger.warning(
                "LLM unparseable reply (attempt %d): finish_reason=%s usage=%s content_chars=%d "
                "reasoning_chars=%d message_keys=%s preview=%r",
                attempt, choice.get("finish_reason"), data.get("usage"), len(text),
                len(reasoning), sorted(message.keys()), text[:200],
            )
        except Exception as exc:  # diagnostics must never break the retry path
            logger.warning(f"LLM unparseable reply: could not describe it ({exc})")

    def _extract_json(self, text: str) -> str:
        """Extract a valid JSON object from the response text.
        
        Qwen3.6 may prepend chain-of-thought reasoning before the JSON,
        and may wrap the JSON in ```json...``` code blocks.
        Uses balanced-brace counting to find the complete JSON block.
        Falls back to the last successfully parseable brace block.
        """

        # Find every fenced block (```json, ```JSON, or a bare ```) and try
        # each as JSON, most recent first — the language tag is optional so
        # this one pattern covers both labeled and unlabeled fences.
        fence_re = re.compile(r'\x60\x60\x60(?:json|JSON)?\s*\n(.*?)\n\x60\x60\x60', re.DOTALL)
        blocks = list(fence_re.finditer(text))
        for m in reversed(blocks):
            candidate = m.group(1).strip()
            try:
                json.loads(candidate)
                return candidate
            except json.JSONDecodeError:
                pass

        # Fall back: balanced-brace counting on text with the same fenced
        # blocks removed, so that thinking text before a missed/malformed
        # block doesn't corrupt the brace count.
        clean = fence_re.sub('', text)
        
        brace_blocks = []
        i = 0
        n = len(clean)
        while i < n:
            if clean[i] == '{':
                depth = 0
                start = i
                in_string = False
                escaped = False
                while i < n:
                    ch = clean[i]
                    if in_string:
                        if escaped:
                            escaped = False
                        elif ch == '\\':
                            escaped = True
                        elif ch == '"':
                            in_string = False
                    else:
                        if ch == '"':
                            in_string = True
                        elif ch == '{':
                            depth += 1
                        elif ch == '}':
                            depth -= 1
                            if depth == 0:
                                break
                    i += 1
                if depth == 0 and i > start:
                    brace_blocks.append((start, i + 1))
            i += 1
        
        # Try each brace block in reverse order, keeping only ones that parse
        for start, end in reversed(brace_blocks):
            candidate = clean[start:end]
            try:
                json.loads(candidate)
                return candidate
            except json.JSONDecodeError:
                continue
        
        raise ValueError(f"No valid JSON object found in response (len={len(text)})")
