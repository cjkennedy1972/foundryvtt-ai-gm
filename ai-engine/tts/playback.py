"""TTS playback machinery: browser (Web Speech) and server (TTSService) engines.

Moved out of actions/executors.py (Phase 5 of the modular architecture split,
docs/ARCHITECTURE_REFACTOR.md) — the dispatch-table shape of executors.py
should stay flat; this module owns everything about *how* narration/speech
audio gets to the client, not *when* an action fires it.
"""

import asyncio
from functools import wraps
import logging
import re
import wave as _wave
from pathlib import Path
from typing import Any, Optional

from foundry.client import FoundryClient

logger = logging.getLogger(__name__)

# Injected at startup by main.py; remains None when TTS is disabled.
_tts_service: Optional[Any] = None       # TTSService | None
_npc_registry: Optional[Any] = None      # NPCRegistry | None
_tts_volume: float = 0.8
_tts_engine: str = "server"              # "server" | "browser"
_voice_assigner: Optional[Any] = None    # VoiceAssigner (browser mode)

# The GM's lines play one after another: each waits for the one queued before it.
# Player input or the stop control cancels them all.
_active_playback_task: Optional[asyncio.Task] = None  # the newest line, playing or waiting
_voice_generation = 0
_queued_tasks: set[asyncio.Task] = set()              # every line playing or waiting
_playback_lock = asyncio.Lock()          # Protects _active_playback_task

# Reference to the active ChatListener — set by configure() so TTS can bump
# the idle timer so pacing nudges don't fire mid-narration.
_chat_listener: Optional[Any] = None

# Map the six OpenAI/LocalAI voice names to Web Speech API parameters so the
# browser picks a comparable platform voice. (gender hint, rate, pitch)
_BROWSER_VOICE_MAP = {
    "onyx":    ("male",   0.95, 0.80),  # deep male — villains, authority
    "fable":   ("male",   0.98, 0.95),  # sage male — narrator, scholars
    "echo":    ("male",   1.00, 1.00),  # neutral male
    "nova":    ("female", 1.00, 1.00),  # warm female
    "shimmer": ("female", 1.08, 1.15),  # light female — bards, tricksters
    "alloy":   ("female", 1.00, 1.05),  # neutral female
}


def configure(tts_service, npc_registry, volume: float = 0.8, engine: str = "server"):
    """Wire TTS into this module (called once at startup)."""
    global _tts_service, _npc_registry, _tts_volume, _tts_engine, _voice_assigner
    _tts_service = tts_service
    _npc_registry = npc_registry
    _tts_volume = volume
    _tts_engine = engine
    if engine == "browser":
        from tts.voice_assigner import VoiceAssigner
        _voice_assigner = VoiceAssigner()


def set_chat_listener(listener) -> None:
    """Register the active ChatListener so TTS can bump its idle timer."""
    global _chat_listener
    _chat_listener = listener


async def stop_playback(foundry: Optional[FoundryClient] = None) -> None:
    """Cancel the playing TTS line and any waiting behind it, and broadcast stop to all clients."""
    global _active_playback_task, _voice_generation
    _voice_generation += 1
    async with _playback_lock:
        tasks = {_active_playback_task, *_queued_tasks} - {None, asyncio.current_task()}
        _active_playback_task = None
        for task in tasks:
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    # Broadcast stop to all clients via the browser TTS module
    try:
        js = (
            "const m=game.modules.get('aigm-tts');"
            "if(m&&m.api){m.api.stopAll();return{ok:true};}"
            "return{ok:false,error:'aigm-tts module not active'};"
        )
        if foundry is not None:
            res = await foundry.execute_js(js)
            result = res.get("result") if isinstance(res, dict) else None
            if isinstance(result, dict) and not result.get("ok"):
                logger.warning(f"[TTS] browser stop skipped: {result.get('error')}")
        else:
            logger.debug("[TTS] Stop command prepared but no Foundry client is available")
    except Exception as e:
        logger.warning(f"[TTS] Failed to broadcast stop: {e}")


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences for sentence-by-sentence synthesis.

    Preserves sentence structure while splitting on period, exclamation, question.
    Simple heuristic: split on [.!?] followed by space and capital letter.
    """
    if not text:
        return []

    # Split on sentence boundaries: [.!?] + whitespace + capital letter
    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z])', text)
    return [s.strip() for s in sentences if s.strip()]


def is_speaking() -> bool:
    """True while a narration or NPC speech is still playing (so the table is still being spoken to)."""
    task = _active_playback_task
    return task is not None and not task.done()


def is_active() -> bool:
    """True when any TTS path is configured (server service or browser engine)."""
    return _tts_service is not None or _tts_engine == "browser"


def get_npc_record(npc_name: str):
    """Look up an NPC's registry record for voice assignment, if any."""
    return _npc_registry.get_npc_by_name(npc_name) if _npc_registry else None


_MP3_KBPS = {   # by bitrate index: MPEG-1 layer III, then MPEG-2 and 2.5
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}


def _mp3_duration(data: bytes) -> float:
    """Seconds of audio in an MP3, added up frame by frame. 0.0 when there are no frames."""
    pos, seconds = 0, 0.0
    if data[:3] == b"ID3" and len(data) > 10:
        pos = 10 + (data[6] << 21 | data[7] << 14 | data[8] << 7 | data[9])
    while pos + 4 <= len(data):
        head = int.from_bytes(data[pos:pos + 4], "big")
        version, layer = head >> 19 & 3, head >> 17 & 3
        bitrate, rate = head >> 12 & 15, head >> 10 & 3
        if head >> 21 != 0x7FF or version == 1 or layer != 1 or bitrate in (0, 15) or rate == 3:
            pos += 1    # not a frame header
            continue
        mpeg1 = version == 3
        hz = (44100, 48000, 32000)[rate] // {3: 1, 2: 2, 0: 4}[version]
        samples = 1152 if mpeg1 else 576
        pos += samples // 8 * _MP3_KBPS[mpeg1][bitrate] * 1000 // hz + (head >> 9 & 1)
        seconds += samples / hz
    return seconds


def _audio_duration(path: Path) -> float:
    """Return playback duration in seconds for a WAV or MP3 file."""
    try:
        with _wave.open(str(path), "rb") as wf:
            return wf.getnframes() / wf.getframerate()
    except (_wave.Error, EOFError, OSError, ZeroDivisionError):
        pass    # not a WAV
    try:
        return _mp3_duration(path.read_bytes()) or 3.0
    except OSError:
        return 3.0  # safe fallback


def _duration_from_url(url: str) -> float:
    """Resolve a served audio URL back to a local path and return its duration."""
    if _tts_service is None:
        return 3.0
    filename = url.rsplit("/", 1)[-1]
    return _audio_duration(Path(_tts_service.audio_dir) / filename)


def _browser_payload(text: str, voice_name: str) -> dict:
    """Build the Web Speech API payload for the aigm-tts module."""
    gender, rate, pitch = _BROWSER_VOICE_MAP.get(voice_name, ("male", 1.0, 1.0))
    return {
        "text": text,
        "gender": gender,
        "rate": rate,
        "pitch": pitch,
        "volume": _tts_volume,
        "lang": "en-US",
    }


async def _play_browser(text: str, voice_name: str, foundry: FoundryClient, only: Optional[list] = None):
    """Broadcast Web Speech API playback via the aigm-tts module, to all clients or the user ids in `only`."""
    import json as _json
    payload_js = _json.dumps(_browser_payload(text, voice_name))
    call = f"speakAll({payload_js})" if only is None else f"speakTo({_json.dumps(only)},{payload_js})"
    js = (
        f"const m=game.modules.get('aigm-tts');"
        f"if(m&&m.api){{m.api.{call};return{{ok:true}};}}"
        f"return{{ok:false,error:'aigm-tts module not active'}};"
    )
    try:
        res = await foundry.execute_js(js)
        result = res.get("result") if isinstance(res, dict) else None
        if isinstance(result, dict) and not result.get("ok"):
            logger.warning(f"[TTS] browser playback skipped: {result.get('error')}")
    except Exception as e:
        logger.warning(f"[TTS] browser speakAll failed: {e}")


async def _play_tts(audio_url: str, foundry: FoundryClient, only: Optional[list] = None):
    """Trigger Foundry to play a TTS audio URL for all clients, or for the user ids in `only`."""
    import json as _json
    push = "true" if only is None else _json.dumps({"recipients": only})
    # Foundry filters recipients server-side. Socketlib would send the URL
    # to every client even when only one player should hear the line.
    public = "true" if only is None else "false"
    js = (
        f"const url={_json.dumps(audio_url)}, vol={_tts_volume};"
        f"const api={public} && game.modules.get('aigm-tts')?.api;"
        "if(api?.tracksPendingVoice && api.playUrlAll){"
        "const origin=new URL(url,window.location.href).origin;"
        "let engineOrigin=null;"
        "try{engineOrigin=new URL(game.settings.get('aigm-tts','engineOrigin')).origin;}catch{}"
        "if(origin===window.location.origin || origin===engineOrigin){"
        "const payload={url,volume:vol};"
        "await api.playUrlAll(payload);return{ok:true};}"
        "console.warn('[aigm-tts] Set engineOrigin to the TTS host to cancel loading clips.');}"
        f"const AH=(globalThis.foundry?.audio?.AudioHelper)??(typeof AudioHelper!=='undefined'?AudioHelper:null);"
        f"if(!AH)return{{ok:false,error:'no AudioHelper'}};"
        f"AH.play({{src:url,volume:vol,loop:false}},{push});return{{ok:true}};"
    )
    try:
        res = await foundry.execute_js(js)
        result = res.get("result") if isinstance(res, dict) else None
        if isinstance(result, dict) and not result.get("ok"):
            logger.warning(f"[TTS] playback skipped: {result.get('error')}")
    except Exception as e:
        logger.warning(f"[TTS] playback failed: {e}")


async def _wait_turn() -> None:
    """Join the queue, and return once the line queued before this one has finished."""
    global _active_playback_task
    current_task = asyncio.current_task()
    async with _playback_lock:
        previous, _active_playback_task = _active_playback_task, current_task
        _queued_tasks.add(current_task)
    if previous and previous is not current_task and not previous.done():
        await asyncio.wait({previous})  # not `await previous`: cancelling this line must not be swallowed by that one


def _voice_line(play):
    """Capture the generation at call time, before a spawned coroutine starts."""
    @wraps(play)
    def schedule(*args, **kwargs):
        generation = _voice_generation

        async def run():
            if generation == _voice_generation:
                await play(*args, **kwargs)

        return run()

    return schedule


@_voice_line
async def narrate(text: str, foundry: FoundryClient):
    """Play narrator TTS for a `narrate` action. Fire-and-forget (spawn this).

    Synthesizes sentence-by-sentence so audio begins on sentence one while
    sentence two is still being generated. Cancellable via stop_playback().
    """
    global _active_playback_task
    try:
        await _wait_turn()

        if _tts_engine == "browser":
            await _narrate_browser(text, foundry)
            return

        await _narrate_server(text, foundry)
    except asyncio.CancelledError:
        logger.info("[TTS] Narration cancelled by player input")
    except Exception as e:
        logger.warning(f"[TTS] Narration failed: {e}")
    finally:
        current_task = asyncio.current_task()
        _queued_tasks.discard(current_task)
        async with _playback_lock:
            if _active_playback_task is current_task:
                _active_playback_task = None


async def _narrate_browser(text: str, foundry: FoundryClient):
    """Browser-engine narration with estimated duration."""
    from config import settings
    sentences = _split_sentences(text)
    if not sentences:
        return

    # Estimate duration: ~0.15 sec per word (150 wpm)
    # (duration estimated per sentence below)

    for sentence in sentences:
        await _play_browser(sentence, settings.tts_narrator_voice, foundry)
        # Let audio play (~0.15 per word, plus small gap)
        word_count_sent = len(sentence.split())
        duration = max(0.8, word_count_sent * 0.15)
        try:
            await asyncio.sleep(duration)
        except asyncio.CancelledError:
            raise

    if _chat_listener is not None:
        _chat_listener._reset_idle_timer(_escalate=True)


async def _narrate_server(text: str, foundry: FoundryClient):
    """Server-engine narration with sentence-by-sentence synthesis.

    Synthesizes and plays sentences sequentially. Logs when audio begins (first
    sentence ready), supporting barge-in measurement — the gap between narration
    start and actual audio playback. When cancelled mid-narration, logs the barge-in
    event so caller can measure interruption latency.
    """
    sentences = _split_sentences(text)
    if not sentences:
        logger.warning("[TTS] Narration produced no sentences — skipping playback")
        return

    for i, sentence in enumerate(sentences):
        try:
            url = await _tts_service.narrate(sentence)
            if url:
                duration = _duration_from_url(url)
                # Play audio as soon as first sentence is ready
                await _play_tts(url, foundry)
                if i == 0:
                    # Barge-in measurement: audio began on first sentence
                    logger.info(f"[TTS] Audio began on first sentence (sentence 1/{len(sentences)})")

                # Wait for audio to finish
                try:
                    await asyncio.sleep(duration + 0.2)
                except asyncio.CancelledError:
                    raise
            else:
                logger.warning(f"[TTS] Sentence {i+1} produced no audio URL")
        except asyncio.CancelledError:
            # Barge-in succeeded: player interrupted mid-narration
            logger.info(f"[TTS] Narration interrupted at sentence {i+1}/{len(sentences)}")
            raise
        except Exception as e:
            logger.warning(f"[TTS] Sentence {i+1} synthesis failed: {e}")

    # Re-arm idle timer now that playback finished
    if _chat_listener is not None:
        _chat_listener._reset_idle_timer(_escalate=True)


@_voice_line
async def speak(text: str, npc_name: str, npc_record, foundry: FoundryClient, only: Optional[list] = None):
    """Play NPC TTS for a `speak` action, to everyone or the user ids in `only`. Fire-and-forget (spawn this).

    Synthesizes sentence-by-sentence. Cancellable via stop_playback().
    """
    global _active_playback_task
    try:
        await _wait_turn()

        if _tts_engine == "browser":
            await _speak_browser(text, npc_name, npc_record, foundry, only)
            return

        await _speak_server(text, npc_name, npc_record, foundry, only)
    except asyncio.CancelledError:
        logger.info(f"[TTS] NPC speech for '{npc_name}' cancelled by player input")
    except Exception as e:
        logger.warning(f"[TTS] NPC speech failed for {npc_name}: {e}")
    finally:
        current_task = asyncio.current_task()
        _queued_tasks.discard(current_task)
        async with _playback_lock:
            if _active_playback_task is current_task:
                _active_playback_task = None


async def _speak_browser(text: str, npc_name: str, npc_record, foundry: FoundryClient, only: Optional[list] = None):
    """Browser-engine NPC speech with estimated duration."""
    voice = _voice_assigner.get_voice(npc_name, npc_record) if _voice_assigner else "echo"
    sentences = _split_sentences(text)
    if not sentences:
        return

    for sentence in sentences:
        await _play_browser(sentence, voice, foundry, only)
        word_count_sent = len(sentence.split())
        duration = max(0.8, word_count_sent * 0.15)
        try:
            await asyncio.sleep(duration)
        except asyncio.CancelledError:
            raise

    if _chat_listener is not None:
        _chat_listener._reset_idle_timer(_escalate=True)


async def _speak_server(text: str, npc_name: str, npc_record, foundry: FoundryClient, only: Optional[list] = None):
    """Server-engine NPC speech with sentence-by-sentence synthesis.

    Synthesizes and plays NPC dialogue sequentially. Logs when audio begins and
    if interrupted mid-speech, supporting barge-in success measurement.
    """
    sentences = _split_sentences(text)
    if not sentences:
        logger.warning(f"[TTS] NPC speech for '{npc_name}' produced no sentences — skipping playback")
        return

    for i, sentence in enumerate(sentences):
        try:
            url = await _tts_service.speak(sentence, npc_name, npc_record)
            if url:
                duration = _duration_from_url(url)
                await _play_tts(url, foundry, only)
                if i == 0:
                    # Barge-in measurement: audio began on first sentence
                    logger.info(f"[TTS] Audio began on first sentence for '{npc_name}' (sentence 1/{len(sentences)})")

                # Wait for audio to finish
                try:
                    await asyncio.sleep(duration + 0.2)
                except asyncio.CancelledError:
                    raise
            else:
                logger.warning(f"[TTS] Sentence {i+1} for '{npc_name}' produced no audio URL")
        except asyncio.CancelledError:
            # Barge-in succeeded: player interrupted mid-speech
            logger.info(f"[TTS] NPC speech for '{npc_name}' interrupted at sentence {i+1}/{len(sentences)}")
            raise
        except Exception as e:
            logger.warning(f"[TTS] Sentence {i+1} for '{npc_name}' failed: {e}")

    if _chat_listener is not None:
        _chat_listener._reset_idle_timer(_escalate=True)
