import test from "node:test";
import assert from "node:assert/strict";
import { cueFor } from "../../aigm-control-panel/scripts/cinematic.mjs";

const msg = (kind) => ({ author: {isGM:true}, flags: {"aigm-control-panel":{cinematic:{kind, scene:"temple"}}} });
test("A public GM shot resolves only inside its own scene", () => {
  assert.equal(cueFor(msg("arrival"), "temple", "world").src, "ai-gm-cinematic/world/temple/arrival.mp4");
  assert.equal(cueFor(msg("arrival"), "town", "world"), null);
});
test("Private messages, players and arbitrary URLs cannot cue the table", () => {
  for (const patch of [{author:{isGM:false}}, {whisper:["GM"]}, {blind:true}]) {
    assert.equal(cueFor({...msg("vision"), ...patch}, "temple", "world"), null);
  }
  assert.equal(cueFor(msg("https://example.com/a"), "temple", "world"), null);
});

test("buffering does not consume the playback window and an old clip cannot close a new one", async t => {
  const hooks = {}, elements = [];
  t.mock.timers.enable({apis:["setTimeout"]});
  const globals = {
    Hooks: {on: (name,fn) => { hooks[name] = fn; }},
    canvas: {scene:{id:"temple"}},
    game: {world:{id:"world"}, settings:{get:()=>true}},
    matchMedia: () => ({matches:false}),
    DOMParser: class { parseFromString() { return {body:{textContent:"A ripple."}}; } },
    document: {
      body:{append(){}},addEventListener(){},removeEventListener(){},
      createElement(tag) {
        const el = {tag,dataset:{},setAttribute(){},append(){},pause(){},async play(){},
          remove(){ this.removed = true; }};
        elements.push(el);
        return el;
      }
    }
  };
  for (const [name,value] of Object.entries(globals)) {
    const prior = Object.getOwnPropertyDescriptor(globalThis,name);
    Object.defineProperty(globalThis,name,{value,configurable:true});
    t.after(()=>{ if(prior) Object.defineProperty(globalThis,name,prior); else delete globalThis[name]; });
  }
  const {registerCinematics} = await import("../../aigm-control-panel/scripts/cinematic.mjs");
  registerCinematics();
  hooks.createChatMessage(msg("arrival"));
  const stage = elements[0], video = elements.find(e=>e.tag==="video");
  t.mock.timers.tick(3500);
  video.onplaying();
  t.mock.timers.tick(8000);
  assert.ok(!stage.removed);
  hooks.createChatMessage(msg("memory"));
  assert.ok(stage.removed);
  const next = elements.filter(e=>e.tag==="section")[1];
  video.onended();
  assert.ok(!next.removed);
  hooks.canvasTearDown();
  assert.ok(next.removed);
});
