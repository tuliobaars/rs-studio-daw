"use strict";
// FrameGovernor: device-tier detection, exact 30/60 pacing on any refresh rate, auto adaptation.
const assert = require("node:assert/strict");
require("../../web/app/framegov.js");
const { FrameGovernor, detectDeviceTier } = globalThis.RSDaw;

const HIGH = { tier: "high", pinned: false };
const LOW = { tier: "low", pinned: false };

// Tier detection from machine specs / preferences.
const env = (cores, mem, extra) => ({
  navigator: Object.assign({ hardwareConcurrency: cores, deviceMemory: mem }, extra || {}),
  matchMedia: () => ({ matches: Boolean(extra && extra.reduced) }),
});
assert.equal(detectDeviceTier(env(8, 8)).tier, "high");
assert.equal(detectDeviceTier(env(2, 8)).tier, "low");
assert.equal(detectDeviceTier(env(8, 2)).tier, "low");
assert.equal(detectDeviceTier(env(8, undefined)).tier, "high"); // deviceMemory is Chromium-only
const saver = detectDeviceTier(env(8, 8, { connection: { saveData: true } }));
assert.equal(saver.tier, "low");
assert.equal(saver.pinned, true);
assert.equal(detectDeviceTier(env(8, 8, { reduced: true })).pinned, true);

// Starting rate follows the tier; fixed modes override it.
assert.equal(new FrameGovernor({ tierInfo: HIGH }).targetFps, 60);
assert.equal(new FrameGovernor({ tierInfo: LOW }).targetFps, 30);
assert.equal(new FrameGovernor({ tierInfo: HIGH, mode: "30" }).targetFps, 30);
assert.equal(new FrameGovernor({ tierInfo: LOW, mode: "60" }).targetFps, 60);
assert.equal(new FrameGovernor({ tierInfo: LOW, mode: "bogus" }).mode, "auto");

// Average rendered rate equals the target on 60/75/120/144/165 Hz displays.
function renderedRate(hz, mode) {
  const gov = new FrameGovernor({ tierInfo: HIGH, mode: mode });
  let frames = 0;
  for (let t = 0; t < 10000; t += 1000 / hz) {
    if (gov.shouldRender(t)) frames += 1;
  }
  return frames / 10;
}
for (const hz of [60, 75, 120, 144, 165]) {
  assert.ok(Math.abs(renderedRate(hz, "60") - 60) <= 1, hz + "Hz @60");
  assert.ok(Math.abs(renderedRate(hz, "30") - 30) <= 1, hz + "Hz @30");
}

// After a stall (hidden tab) the schedule re-anchors instead of bursting.
{
  const gov = new FrameGovernor({ tierInfo: HIGH, mode: "60" });
  gov.shouldRender(0);
  assert.equal(gov.shouldRender(5000), true);
  assert.equal(gov.shouldRender(5001), false);
  gov.invalidate();
  assert.equal(gov.shouldRender(5002), true);
}

// Auto: heavy frames on a 60 fps start -> downgrade to 30, then upgrade only after sustained headroom.
{
  const gov = new FrameGovernor({ tierInfo: HIGH });
  let changes = 0;
  gov.onChange(() => (changes += 1));
  let t = 0;
  for (let i = 0; i < 200 && gov.targetFps === 60; i += 1, t += 16.7) {
    gov.shouldRender(t);
    gov.reportWork(14, t); // 14 ms of work per 16.7 ms frame: not sustainable
  }
  assert.equal(gov.targetFps, 30, "downgrades when frames are expensive");
  assert.equal(gov.lowDetail, true);
  assert.equal(gov.pixelRatioCap, 1.25);
  const downAt = t;
  for (; t < downAt + 6000; t += 16.7) {
    gov.shouldRender(t);
    gov.reportWork(1, t);
  }
  assert.equal(gov.targetFps, 30, "hysteresis: no immediate upgrade after a downgrade");
  for (; t < downAt + 14000; t += 16.7) {
    gov.shouldRender(t);
    gov.reportWork(1, t);
  }
  assert.equal(gov.targetFps, 60, "upgrades after sustained headroom");
  assert.ok(changes >= 2);
}

// Auto: slow rAF delivery alone (browser cannot do 60 Hz) also downgrades.
{
  const gov = new FrameGovernor({ tierInfo: HIGH });
  for (let i = 0, t = 0; i < 200; i += 1, t += 33.4) {
    gov.shouldRender(t);
    gov.reportWork(0.5, t);
  }
  assert.equal(gov.targetFps, 30);
}

// Low tier with plenty of headroom upgrades; pinned (reduced motion / save-data) never does.
{
  const free = new FrameGovernor({ tierInfo: LOW });
  const pinned = new FrameGovernor({ tierInfo: { tier: "low", pinned: true } });
  for (let t = 0; t < 6000; t += 16.7) {
    for (const gov of [free, pinned]) {
      gov.shouldRender(t);
      gov.reportWork(0.5, t);
    }
  }
  assert.equal(free.targetFps, 60);
  assert.equal(pinned.targetFps, 30);
}

// Fixed modes never adapt; fps meter counts rendered frames.
{
  const gov = new FrameGovernor({ tierInfo: HIGH, mode: "60" });
  let rendered = 0;
  for (let t = 0; t < 3000; t += 16.7) {
    if (gov.shouldRender(t)) {
      rendered += 1;
      gov.reportWork(15, t);
    }
  }
  assert.equal(gov.targetFps, 60);
  assert.ok(Math.abs(gov.fps - 60) <= 2, "fps meter " + gov.fps);
  assert.deepEqual(Object.keys(gov.stats()).sort(), ["fps", "lowDetail", "mode", "rafMs", "targetFps", "tier", "workMs"]);
}
console.log("framegov ok");
