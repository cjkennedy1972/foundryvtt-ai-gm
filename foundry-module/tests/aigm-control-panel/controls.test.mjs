import { test } from "node:test";
import assert from "node:assert/strict";
import { createControls, formatSpatial } from "../../aigm-control-panel/scripts/controls.mjs";
import { createState } from "../../aigm-control-panel/scripts/panel-state.mjs";

const t = (key, data) => (data ? `${key}${JSON.stringify(data)}` : key);
const res = (ok, extra = {}) => (ok ? { ok: true, data: extra } : { ok: false, error: "boom" });

function setup(clientOverrides = {}, deps = {}) {
  const log = { info: [], warn: [], error: [], refresh: [], polls: 0, calls: [] };
  const record = (name, result) => async (...args) => { log.calls.push([name, ...args]); return result; };
  const client = {
    pause: record("pause", res(true)), resume: record("resume", res(true)), narrate: record("narrate", res(true)),
    endSession: record("endSession", res(true)), roll: record("roll", res(true, { data: { roll: { formula: "2d6", total: 9 } } })),
    isPlayerTurn: async () => res(true, { ok: true, data: { player_turn: false } }), pan: record("pan", res(true)), zoom: record("zoom", res(true)),
    ...clientOverrides,
  };
  const state = createState();
  const controls = createControls({
    client, state, t,
    link: { poll: async () => { log.polls += 1; } },
    notify: { info: (m) => log.info.push(m), warn: (m) => log.warn.push(m), error: (m) => log.error.push(m) },
    dialogs: { askEndReason: async () => "done", askRoll: async () => ({ formula: "2d6", speaker: "GM", flavor: "" }) },
    refresh: (parts) => log.refresh.push(parts),
    ...deps,
  });
  return { controls, state, log };
}

test("pause updates the state, re-renders header and controls, and says so", async () => {
  const { controls, state, log } = setup();
  state.aiRunning = true;
  await controls.pause();
  assert.equal(state.aiRunning, false);
  assert.deepEqual(log.refresh, [["header", "controls"]]);
  assert.deepEqual(log.info, ["AIGM.notify.paused"]);
});

test("a failed pause reports the action and the engine's error and leaves the state alone", async () => {
  const { controls, state, log } = setup({ pause: async () => res(false) });
  state.aiRunning = true;
  await controls.pause();
  assert.equal(state.aiRunning, true);
  assert.match(log.error[0], /AIGM\.notify\.failed.*AIGM\.action\.pause.*boom/);
});

test("the camera refuses to move during a player's turn", async () => {
  const { controls, log } = setup({ isPlayerTurn: async () => res(true, { ok: true, data: { player_turn: true } }) });
  await controls.pan();
  assert.deepEqual(log.warn, ["AIGM.notify.playerTurn"]);
  assert.equal(log.calls.filter((c) => c[0] === "pan").length, 0);
});

test("the camera stays still when the engine cannot confirm whose turn it is", async () => {
  const { controls, log } = setup({ isPlayerTurn: async () => res(false) });
  await controls.pan();
  assert.deepEqual(log.warn, []);
  assert.match(log.error[0], /AIGM\.action\.camera.*boom/);
  assert.equal(log.calls.filter((c) => c[0] === "pan").length, 0);
});

test("the camera moves when it is not a player's turn, and a camera failure is reported", async () => {
  const ok = setup();
  await ok.controls.zoomIn();
  assert.deepEqual(ok.log.calls.find((c) => c[0] === "zoom"), ["zoom", 1.5, 300]);
  const bad = setup({ zoom: async () => res(false) });
  await bad.controls.zoomOut();
  assert.match(bad.log.error[0], /AIGM\.action\.camera/);
});

test("narrate refuses empty text and reports whether it posted", async () => {
  const { controls, log } = setup();
  assert.equal(await controls.narrate("   "), false);
  assert.deepEqual(log.warn, ["AIGM.narrate.empty"]);
  assert.equal(await controls.narrate("The wind rises."), true);
  assert.deepEqual(log.calls.find((c) => c[0] === "narrate"), ["narrate", "The wind rises."]);
  const failing = setup({ narrate: async () => res(false) });
  assert.equal(await failing.controls.narrate("x"), false);
});

test("narrate appends spatial context only when asked", async () => {
  const { controls, state, log } = setup();
  state.relationships = [{ name: "Akhviri", distance_ft: 30, direction: "left", cover: "half" }];
  await controls.narrate("Look out.", false);
  await controls.narrate("Look out.", true);
  const [plain, withSpatial] = log.calls.filter((c) => c[0] === "narrate").map((c) => c[1]);
  assert.equal(plain, "Look out.");
  assert.match(withSpatial, /Akhviri: 30 ft AIGM\.spatial\.left/);
});

test("formatSpatial words direction and cover, and is empty for no tokens", () => {
  assert.equal(formatSpatial([], t), "");
  const text = formatSpatial([{ name: "Goblin", distance_ft: 10, direction: "right", cover: "none" }, { name: "Ogre", distance_ft: 20, cover: "full" }], t);
  assert.match(text, /- Goblin: 10 ft AIGM\.spatial\.right\n/);
  assert.match(text, /- Ogre: 20 ft AIGM\.spatial\.ahead AIGM\.spatial\.cover/);
});

test("ending a session needs the operator and a reason; cancelling does nothing", async () => {
  const denied = setup({}, { isOperator: () => false });
  await denied.controls.endSession();
  assert.deepEqual(denied.log.warn, ["AIGM.notify.operatorOnly"]);
  const cancelled = setup({}, { dialogs: { askEndReason: async () => null, askRoll: async () => null } });
  await cancelled.controls.endSession();
  assert.equal(cancelled.log.calls.filter((c) => c[0] === "endSession").length, 0);
  const ok = setup();
  await ok.controls.endSession();
  assert.deepEqual(ok.log.calls.find((c) => c[0] === "endSession"), ["endSession", "done"]);
  assert.equal(ok.log.polls, 1);
  assert.deepEqual(ok.log.info, ["AIGM.notify.sessionEnding", "AIGM.notify.sessionEnded"], "the operator is told up front that ending takes a while");
});

test("a roll reports the total from the engine's wrapped reply", async () => {
  const { controls, log } = setup();
  await controls.rollDice();
  assert.match(log.info[0], /AIGM\.notify\.rolled.*"total":9/);
});

test("undoLast reports what the engine reversed, and the engine's error when it could not", async () => {
  const ok = setup({ undo: async () => res(true, { undone: "HP change on Actor.a1 (was 5 HP)" }) });
  await ok.controls.undoLast();
  assert.deepEqual(ok.log.info, ['AIGM.notify.undone{"what":"HP change on Actor.a1 (was 5 HP)"}']);

  const bad = setup({ undo: async () => res(false) });
  await bad.controls.undoLast();
  assert.deepEqual(bad.log.error, ['AIGM.notify.failed{"action":"AIGM.action.undo","error":"boom"}']);
});

test("undoLast is operator-only", async () => {
  const { controls, log } = setup({ undo: async () => { throw new Error("must not call"); } }, { isOperator: () => false });
  await controls.undoLast();
  assert.deepEqual(log.warn, ["AIGM.notify.operatorOnly"]);
});

// ── backstory ────────────────────────────────────────────────────────────────

const sheetActor = (bio = "<p>Existing.</p>") => {
  const updates = [];
  return {
    name: "Elara", itemTypes: { class: [{ name: "Wizard" }], race: [{ name: "Elf" }] },
    system: { details: { biography: { value: bio } } },
    update: async (data) => { updates.push(data); },
    updates,
  };
};

test("writeBackstory sends the dialog's answers, and saving appends to the existing biography", async () => {
  const actor = sheetActor();
  const seen = {};
  const { controls, log } = setup(
    { backstory: async (c) => { seen.sent = c; return res(true, { backstory: "She fled the marsh.", sources: ["Places/Saltmarsh.md"] }); } },
    { dialogs: {
      askBackstory: async (fields) => { seen.prefill = fields; return { name: "Elara", homeland: "Saltmarsh" }; },
      showBackstory: async (text, opts) => { seen.shown = [text, opts]; return "save"; },
    } },
  );
  await controls.writeBackstory(actor);
  assert.deepEqual(seen.prefill, { name: "Elara", ancestry: "Elf", char_class: "Wizard" });
  assert.deepEqual(seen.sent, { name: "Elara", homeland: "Saltmarsh" });
  assert.deepEqual(seen.shown, ["She fled the marsh.", { sources: ["Places/Saltmarsh.md"], canSave: true }]);
  assert.equal(actor.updates.length, 1);
  assert.match(actor.updates[0]["system.details.biography.value"], /^<p>Existing\.<\/p><hr>.*<p>She fled the marsh\.<\/p>$/);
  assert.ok(log.info.includes("AIGM.backstory.saved"));
});

test("writeBackstory does nothing when the dialog is cancelled, and reports an engine failure without saving", async () => {
  const actor = sheetActor();
  const a = setup({ backstory: async () => { throw new Error("must not call"); } }, { dialogs: { askBackstory: async () => null } });
  await a.controls.writeBackstory(actor);
  assert.equal(actor.updates.length, 0);

  const b = setup({ backstory: async () => res(false) }, { dialogs: { askBackstory: async () => ({ name: "Elara" }), showBackstory: async () => { throw new Error("no result to show"); } } });
  await b.controls.writeBackstory(actor);
  assert.deepEqual(b.log.error, ['AIGM.notify.failed{"action":"AIGM.action.backstory","error":"boom"}']);
  assert.equal(actor.updates.length, 0);
});

test("a system without a biography field gets the text but no save offer", async () => {
  const actor = { name: "Rook", itemTypes: {}, system: {}, update: async () => { throw new Error("must not save"); } };
  let opts;
  const { controls } = setup(
    { backstory: async () => res(true, { backstory: "x", sources: [] }) },
    { dialogs: { askBackstory: async () => ({ name: "Rook" }), showBackstory: async (_t, o) => { opts = o; return "save"; } } },
  );
  await controls.writeBackstory(actor);
  assert.equal(opts.canSave, false);
});
