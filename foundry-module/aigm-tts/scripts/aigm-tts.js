/**
 * AI GM — Browser TTS
 *
 * Plays narration / NPC dialogue aloud on every connected client using the
 * browser's built-in Web Speech API (window.speechSynthesis). No external TTS
 * server is needed.
 *
 * The AI GM engine triggers playback through its Playwright GM session's
 * execute-js, calling the API this module exposes on:
 *     game.modules.get("aigm-tts").api.speakAll(payload)
 *
 * payload = {
 *   text:    string,          // what to say (required)
 *   gender:  "male"|"female", // voice-selection hint (optional)
 *   rate:    number,          // 0.1–10, default 1.0 (optional)
 *   pitch:   number,          // 0–2,    default 1.0 (optional)
 *   volume:  number,          // 0–1,    default 0.8 (optional)
 *   lang:    string,          // BCP-47, default "en-US" (optional)
 *   voiceURI:string,          // exact browser voice URI to force (optional)
 *   interrupt:boolean,        // cancel current speech first (default true)
 * }
 */

import { checkSaves, resist } from "./legendary-resistance.js";

const MODULE_ID = "aigm-tts";

// Cache the resolved voice list. getVoices() is async-populated in some
// browsers, so we refresh it when the engine signals availability.
let _voices = [];

function _refreshVoices() {
  try {
    _voices = window.speechSynthesis?.getVoices?.() ?? [];
  } catch (e) {
    _voices = [];
  }
  return _voices;
}

// Heuristic gendered-voice matcher over the platform voice list.
const _FEMALE_HINT = /(female|woman|samantha|victoria|karen|moira|tessa|fiona|serena|allison|ava|susan|zira|hazel|catherine|aria|jenny|sonia|libby)/i;
const _MALE_HINT = /(male|man|daniel|alex|tom|oliver|george|james|guy|davis|ryan|brian|arthur|thomas|aaron|rishi)/i;

// High-quality voice families to PREFER (natural/neural). Higher = better.
const _QUALITY_RANK = [
  /natural/i, /neural/i, /premium/i, /enhanced/i, /siri/i,   // best, if installed
  /google/i,                                                  // Chrome's Google voices — very good, no install
  /samantha|daniel|karen|moira|tessa|serena|allison|ava/i,    // decent built-in named voices
];

// Robotic / novelty voices to AVOID at all costs (macOS joke voices + low-q).
const _NOVELTY = /(albert|bad news|good news|bahh|bells|boing|bubbles|cellos|jester|junior|kathy|organ|ralph|superstar|trinoids|whisper|wobble|zarvox|eddy|flo|grandma|grandpa|reed|rocko|sandy|shelley|fred|deranged|hysterical|pipe organ|bahh)/i;

function _qualityScore(v) {
  for (let i = 0; i < _QUALITY_RANK.length; i++) {
    if (_QUALITY_RANK[i].test(v.name)) return _QUALITY_RANK.length - i;
  }
  return 0;
}

function _pickVoice(payload) {
  const voices = _voices.length ? _voices : _refreshVoices();
  if (!voices.length) return null;

  // 1) Exact voice forced by the engine (by URI or name).
  if (payload.voiceURI) {
    const exact = voices.find((v) => v.voiceURI === payload.voiceURI);
    if (exact) return exact;
  }
  if (payload.voiceName) {
    const named = voices.find((v) => v.name === payload.voiceName);
    if (named) return named;
  }

  const lang = (payload.lang || "en").toLowerCase().slice(0, 2);
  let pool = voices.filter((v) => (v.lang || "").toLowerCase().startsWith(lang));
  if (!pool.length) pool = voices.slice();

  // Drop novelty/robotic voices unless they're literally all we have.
  const nonNovelty = pool.filter((v) => !_NOVELTY.test(v.name));
  if (nonNovelty.length) pool = nonNovelty;

  // Gender filter (best-effort): keep voices matching the hint, but don't
  // discard everything if the hint can't be satisfied.
  if (payload.gender === "female") {
    const f = pool.filter((v) => _FEMALE_HINT.test(v.name) || !_MALE_HINT.test(v.name));
    if (f.length) pool = f;
  } else if (payload.gender === "male") {
    const m = pool.filter((v) => _MALE_HINT.test(v.name));
    if (m.length) pool = m;
  }

  // Rank by quality, preferring local (offline, no latency) on ties only when
  // quality is equal — Google voices are remote but worth the small latency.
  pool.sort((a, b) => {
    const qd = _qualityScore(b) - _qualityScore(a);
    if (qd !== 0) return qd;
    if (a.default !== b.default) return a.default ? -1 : 1;
    return 0;
  });

  return pool[0] || null;
}

function _speak(payload) {
  try {
    if (!payload || !payload.text) return;
    const synth = window.speechSynthesis;
    if (!synth) {
      console.warn(`[${MODULE_ID}] speechSynthesis unavailable in this browser`);
      return;
    }

    if (payload.interrupt !== false) {
      try { synth.cancel(); } catch (e) { /* ignore */ }
    }

    const u = new SpeechSynthesisUtterance(String(payload.text));
    u.rate = typeof payload.rate === "number" ? payload.rate : 1.0;
    u.pitch = typeof payload.pitch === "number" ? payload.pitch : 1.0;
    u.volume = typeof payload.volume === "number" ? payload.volume : 0.8;
    u.lang = payload.lang || "en-US";

    const voice = _pickVoice(payload);
    if (voice) u.voice = voice;

    synth.speak(u);
  } catch (e) {
    // Console log only; a stray % in the text can at most garble the message.
    // nosemgrep: javascript.lang.security.audit.unsafe-formatstring.unsafe-formatstring
    console.error(`[${MODULE_ID}] speak failed`, e);
  }
}

let voiceGeneration = 0;
const browserVoices = new Set();
const isVoice = src => /^(https?:\/\/[^/]+)?\/audio\/(narr|npc)_/.test(src);

function _stop() {
  voiceGeneration++;
  for (const audio of browserVoices) audio.pause();
  browserVoices.clear();
  try { window.speechSynthesis?.cancel?.(); } catch (e) { /* ignore */ }
  // The engine's voice clips, which it serves from /audio/. Music and other sounds play on.
  for (const sound of game.audio?.playing?.values() ?? []) {
    if (isVoice(sound.src)) sound.stop();
  }
}

// Play a pre-generated audio URL (e.g. from a server TTS model) locally on
// THIS client. Broadcast via socketlib so every player hears it — more
// reliable than AudioHelper's own socket arg when the caller is a muted
// headless GM session.
function _playUrl(payload) {
  try {
    if (!payload || !payload.url) return;
    // Same-origin, relative, or the engine's own origin only: any other remote URL makes every
    // client fetch it (IP leak). The engine serves /audio/ from its own port, not Foundry's.
    const target = new URL(payload.url, window.location.href);
    let engineOrigin = null;
    try { engineOrigin = new URL(game.settings.get(MODULE_ID, "engineOrigin")).origin; } catch { /* unset or malformed: same-origin only */ }
    if (target.origin !== window.location.origin && target.origin !== engineOrigin) {
      console.warn(`[${MODULE_ID}] refusing cross-origin audio URL`);
      return;
    }
    const vol = typeof payload.volume === "number" ? payload.volume : 0.8;
    const AH = globalThis.foundry?.audio?.AudioHelper
      ?? (typeof AudioHelper !== "undefined" ? AudioHelper : null);
    if (AH) {
      // A clip still loading at stop time is absent from game.audio.playing.
      const generation = voiceGeneration;
      Promise.resolve(AH.play({ src: payload.url, volume: vol, loop: false }, false))
        .then(sound => {
          if (generation !== voiceGeneration && isVoice(payload.url)) return sound?.stop?.();
        })
        .catch(error => console.warn("[aigm-tts] audio playback failed", error));
      return;
    }
    const a = new Audio(payload.url);
    a.volume = vol;
    const forget = () => browserVoices.delete(a);
    if (isVoice(payload.url)) {
      browserVoices.add(a);
      a.addEventListener("ended", forget, { once: true });
      a.addEventListener("error", forget, { once: true });
    }
    // Console log only; a stray % in the text can at most garble the message.
    // nosemgrep: javascript.lang.security.audit.unsafe-formatstring.unsafe-formatstring
    a.play().catch((e) => { forget(); console.warn("[aigm-tts] audio play blocked", e); });
  } catch (e) {
    // Console log only; a stray % in the text can at most garble the message.
    // nosemgrep: javascript.lang.security.audit.unsafe-formatstring.unsafe-formatstring
    console.error(`[${MODULE_ID}] playUrl failed`, e);
  }
}

Hooks.once("init", () => {
  game.settings.register(MODULE_ID, "engineOrigin", {
    name: "AI GM engine origin",
    hint: "Audio URLs from this origin (the engine's address) may be played in addition to Foundry's own.",
    scope: "world",
    config: true,
    type: String,
    default: "http://localhost:18080",
  });
  // Populate the voice list as early as possible; some browsers fire this late.
  _refreshVoices();
  if (window.speechSynthesis) {
    window.speechSynthesis.onvoiceschanged = _refreshVoices;
  }
});

// Can this client's player read a chat line in this language? The same test Polyglot makes when it renders one.
function _reads(lang) {
  const p = game.polyglot;
  if (!p) return null;
  if (!p.knownLanguages.size) p.updateUserLanguages();
  return p.isLanguageKnown(lang) || Boolean(game.user.character && p.isLanguageUnderstood(lang));
}

// socketlib handlers run for calls from ANY connected client, so a player could blast audio at the
// table. Only GM-originated calls are honoured; socketlib puts the sender in this.socketdata.userId.
function _gmOnly(fn) {
  return function (...args) {
    const sender = game.users.get(this?.socketdata?.userId);
    if (!sender?.isGM) {
      console.warn(`[${MODULE_ID}] ignoring ${fn.name} from a non-GM user`);
      return;
    }
    return fn(...args);
  };
}

Hooks.once("socketlib.ready", () => {
  const socket = socketlib.registerModule(MODULE_ID);
  socket.register("speak", _gmOnly(_speak));
  socket.register("stop", _gmOnly(_stop));
  socket.register("playUrl", _gmOnly(_playUrl));
  socket.register("reads", _gmOnly(_reads));
  socket.register("resist", resist);
  Hooks.on("midi-qol.postCheckSaves", (workflow) => checkSaves(workflow, (req) => socket.executeAsGM("resist", req)));

  const mod = game.modules.get(MODULE_ID);
  mod.api = {
    /** Speak on every connected client (including this one). */
    speakAll: (payload) => socket.executeForEveryone("speak", payload),
    /** Speak only on the clients of these user ids. */
    speakTo: (userIds, payload) => socket.executeForUsers("speak", userIds, payload),
    /** Ask a user's client whether they can read a language (null without Polyglot). */
    reads: (userId, lang) => socket.executeAsUser("reads", userId, lang),
    /** Speak only on the local client. */
    speakLocal: (payload) => _speak(payload),
    /** Play a pre-generated audio URL on every client (server-TTS path). */
    playUrlAll: (payload) => socket.executeForEveryone("playUrl", payload),
    tracksPendingVoice: true,
    /** Cancel any in-progress speech everywhere. */
    stopAll: () => socket.executeForEveryone("stop"),
    /** Refresh and return the local browser voice list (for debugging). */
    voices: () => _refreshVoices().map((v) => ({ name: v.name, lang: v.lang, uri: v.voiceURI, default: v.default })),
  };

  console.log(`[${MODULE_ID}] ready — Web Speech API browser TTS active`);
});
