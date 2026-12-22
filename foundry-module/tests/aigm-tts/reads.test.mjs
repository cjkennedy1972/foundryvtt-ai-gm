import { test } from "node:test";
import assert from "node:assert/strict";

const hooks = {};
const registered = {};
const sender = { isGM: true };
globalThis.window = {};
globalThis.Hooks = { once: (name, fn) => { hooks[name] = fn; }, on: () => {} };
globalThis.game = { modules: new Map([["aigm-tts", {}]]), users: { get: () => sender }, user: { character: null } };
globalThis.socketlib = { registerModule: () => ({ register: (n, fn) => { registered[n] = fn; } }) };
await import("../../aigm-tts/scripts/aigm-tts.js");
hooks["socketlib.ready"]();
const reads = (lang) => registered.reads.call({ socketdata: { userId: "gm" } }, lang);

test("reads answers as Polyglot would render the line", () => {
  assert.equal(reads("goblin"), null); // no Polyglot
  game.polyglot = {
    knownLanguages: new Set(), updateUserLanguages() { this.knownLanguages.add("goblin"); },
    isLanguageKnown(l) { return this.knownLanguages.has(l); }, isLanguageUnderstood: () => true,
  };
  assert.equal(reads("goblin"), true);
  assert.equal(reads("elvish"), false); // Comprehend Languages only counts with an assigned character
  game.user.character = {};
  assert.equal(reads("elvish"), true);
  sender.isGM = false;
  assert.equal(reads("goblin"), undefined); // only the GM may ask
});
