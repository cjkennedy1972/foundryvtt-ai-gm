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
