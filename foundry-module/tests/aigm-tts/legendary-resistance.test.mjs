import { test } from "node:test";
import assert from "node:assert/strict";
import { checkSaves, resist } from "../../aigm-tts/scripts/legendary-resistance.js";

let token, chat;
function boss({ value = 3, hp = 100, hidden = false } = {}) {
  chat = [];
  const actor = {
    system: { resources: { legres: { value, max: 3 } }, attributes: { hp: { value: hp } } },
    calculateDamage: (parts, { multiplier }) => ({ amount: Math.floor(parts.reduce((n, p) => n + p.value, 0) * multiplier) }),
    update: async (u) => { actor.updated = u; },
  };
  token = { id: "t1", uuid: "Scene.s.Token.t1", name: "Lord <Soth>", hidden, actor };
  return actor;
}
globalThis.fromUuid = async () => token;
globalThis.foundry = { utils: { escapeHTML: (s) => s.replaceAll("<", "&lt;").replaceAll(">", "&gt;") } };
globalThis.ChatMessage = { create: async (m) => { chat.push(m); }, getWhisperRecipients: () => [{ id: "gm" }] };
globalThis.game = { users: { activeGM: {} } };
const hit = (value) => [{ value, type: "fire", properties: [] }];

test("a lasting effect is resisted and announced as the GM", async () => {
  const actor = boss({ value: 2 });
  assert.equal(await resist({ tokenUuid: "x", damage: [], savedMultiplier: 0, lasting: true }), true);
  assert.deepEqual(actor.updated, { "system.resources.legres.spent": 2 });
  assert.equal(chat[0].speaker.alias, "GM");
  assert.match(chat[0].content, /Lord &lt;Soth&gt;/);
  assert.deepEqual(chat[0].whisper, []);
});

test("damage is only resisted when saving spares a quarter of its hit points", async () => {
  let actor = boss();
  assert.equal(await resist({ tokenUuid: "x", damage: hit(48), savedMultiplier: 0.5, lasting: false }), false);
  assert.equal(actor.updated, undefined);
  actor = boss();
  assert.equal(await resist({ tokenUuid: "x", damage: hit(50), savedMultiplier: 0.5, lasting: false }), true);
});

test("nothing is spent with no uses left, by the dead, or in the open for a hidden creature", async () => {
  const lasting = { tokenUuid: "x", damage: [], savedMultiplier: 0, lasting: true };
  boss({ value: 0 });
  assert.equal(await resist(lasting), false);
  boss({ hp: 0 });
  assert.equal(await resist(lasting), false);
  boss({ hidden: true });
  await resist(lasting);
  assert.deepEqual(chat[0].whisper, ["gm"]);
});

test("two spells landing together cannot share the last use, and an error does not block the next", async () => {
  const lasting = { tokenUuid: "x", damage: [], savedMultiplier: 0, lasting: true };
  const actor = boss({ value: 1 });
  actor.update = async () => {
    await new Promise((r) => setTimeout(r, 5));
    actor.system.resources.legres.value -= 1;
  };
  assert.deepEqual(await Promise.all([resist(lasting), resist(lasting)]), [true, false]);
  boss().update = async () => { throw new Error("update refused"); };
  await assert.rejects(resist(lasting));
  boss();
  assert.equal(await resist(lasting), true);
});

function workflow(activity, extra = {}) {
  const target = { document: token };
  return {
    activity, saveActivity: activity, damageRolls: [], saves: new Set(), failedSaves: new Set([target]),
    saveDisplayData: [{ id: "t1", saveSymbol: "midi-qol-save-symbol fa-xmark", saveClass: "failure" }], ...extra,
  };
}
const spell = (level, effects = [{}]) => ({ save: {}, effects, damage: { onSave: "half" }, item: { system: { level } } });

test("midi-qol's failed save becomes a made one, on the card too", async () => {
  boss();
  const w = workflow(spell(2));
  await checkSaves(w, async (r) => r.lasting);
  assert.equal(w.saves.size, 1);
  assert.equal(w.failedSaves.size, 0);
  assert.equal(w.saveDisplayData[0].saveClass, "success");
  assert.match(w.saveDisplayData[0].saveSymbol, /fa-check/);
});

test("a declined, non-legendary or ability-check failure stands", async () => {
  boss();
  const declined = workflow(spell(2));
  await checkSaves(declined, async () => false);
  assert.equal(declined.failedSaves.size, 1);
  const never = async () => assert.fail("should not ask");
  await checkSaves(workflow({ ...spell(2), save: undefined }), never);
  boss({ value: 0 });
  await checkSaves(workflow(spell(2)), never);
});

test("a cantrip's rider is not lasting, and a bite's poison is judged by its own damage", async () => {
  boss();
  let asked;
  const ask = async (r) => { asked = r; return false; };
  const roll = (total) => ({ total, options: { type: "poison", properties: new Set(["mgc"]) } });
  await checkSaves(workflow(spell(0), { damageRolls: [roll(5)] }), ask);
  assert.equal(asked.lasting, false);
  assert.equal(asked.savedMultiplier, 0.5);
  await checkSaves(workflow(spell(undefined, []), { activity: {}, damageRolls: [roll(9)], otherDamageRolls: [roll(40)] }), ask);
  assert.deepEqual(asked.damage, [{ value: 40, type: "poison", properties: ["mgc"] }]);
});
