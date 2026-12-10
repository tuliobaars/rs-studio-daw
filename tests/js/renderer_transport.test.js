"use strict";
// HighwayRenderer windowing (binary search, loop wrap, batching) + TransportController throttling.
const assert = require("node:assert/strict");
require("../../web/app/store.js");
require("../../web/app/framegov.js");
require("../../web/app/transport.js");
require("../../web/highway/renderer.js");
const R = globalThis.RSDaw;

// lowerBound
const arr = [0, 1, 1, 2, 5].map((t) => ({ time_sec: t }));
assert.deepEqual([-1, 0, 1, 1.5, 5, 6].map((v) => R.highwayLowerBound(arr, "time_sec", v)), [0, 0, 1, 3, 4, 5]);

// Fake 2D canvas that counts calls.
function fakeCanvas(w, h) {
  const calls = {};
  const count = (name) => () => { calls[name] = (calls[name] || 0) + 1; };
  const ctx = new Proxy({}, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "createLinearGradient") return () => ({ addColorStop() {} });
      return count(String(prop));
    },
    set(target, prop, value) { target[prop] = value; return true; },
  });
  return { canvas: { clientWidth: w, clientHeight: h, width: 0, height: 0, getContext: () => ctx }, calls };
}

const notes = [];
for (let i = 0; i < 2000; i += 1) {
  notes.push({ time_sec: i * 0.25, duration_sec: 0.2, string_index: i % 6, fret: i % 5, pitch: 40 + (i % 24) });
}
const fc = fakeCanvas(800, 400);
const gov = new R.FrameGovernor({ tierInfo: { tier: "high", pinned: false }, mode: "60" });
const rend = new R.HighwayRenderer(fc.canvas, { governor: gov, lookaheadSec: 2.0 });
rend.setData({ notes: notes.slice().reverse(), beats: notes.map((n) => ({ time_sec: n.time_sec, is_downbeat: false })) });
assert.equal(rend.resize(), true);
assert.equal(fc.canvas.width, 800);
rend.draw(100);
// window [99.9 .. 102.0): 0.25 s spacing -> notes at 100.0..101.75 = 8 (+ none behind)
assert.equal(rend.lastFrame.notesDrawn, 8);
assert.ok(rend.lastFrame.beatsDrawn <= 10);

// Loop mode: near the loop end, the next pass's opening notes are drawn too.
const loopNotes = [
  { time_sec: 0.0, duration_sec: 0.1, string_index: 0, fret: 3 },
  { time_sec: 1.0, duration_sec: 0.1, string_index: 1, fret: 2 },
  { time_sec: 3.8, duration_sec: 0.1, string_index: 2, fret: 0 },
];
const lc = fakeCanvas(400, 300);
const loopRend = new R.HighwayRenderer(lc.canvas, { lookaheadSec: 2.0 });
loopRend.setData({ notes: loopNotes, beats: [], loopSec: 4 });
loopRend.draw(3.5);
assert.equal(loopRend.lastFrame.notesDrawn, 3, "3.8 now + 0.0 and 1.0 from the next pass");
loopRend.setData({ notes: loopNotes, beats: [], loopSec: 0 });
loopRend.draw(3.5);
assert.equal(loopRend.lastFrame.notesDrawn, 1);

// Without Path2D (node) gems fall back to per-note drawing; labels are still drawn once each.
assert.equal(typeof globalThis.Path2D, "undefined");
const before = lc.calls.fillText || 0;
loopRend.draw(0);
assert.ok((lc.calls.fillText || 0) - before >= 2);

// Transport: audio window every rAF callback, drawing gated by the governor, store sync <= 10 Hz.
let rafQueue = [];
globalThis.requestAnimationFrame = (fn) => { rafQueue.push(fn); return rafQueue.length; };
globalThis.cancelAnimationFrame = () => { rafQueue = []; };
const store = new R.StudioStore();
store.setState({ activeChart: { id: "x", duration_sec: 60, sections: [] } });
let ticks = 0;
let windows = 0;
let storeTicks = 0;
store.subscribe((s, p, reason) => { if (reason === "transport:tick") storeTicks += 1; });
const transport = new R.TransportController(store, {
  governor: new R.FrameGovernor({ tierInfo: { tier: "high", pinned: false }, mode: "30" }),
  onTick: () => (ticks += 1),
  onWindowAdvance: () => (windows += 1),
});
let t = 0;
// Drive the transport's clock with the same fake timeline as the rAF timestamps (deterministic).
Object.defineProperty(globalThis, "performance", { value: { now: () => t }, configurable: true, writable: true });
transport.play();
for (let i = 0; i < 120; i += 1) { // two seconds of 60 Hz callbacks
  t += 1000 / 60;
  const fns = rafQueue; rafQueue = [];
  fns.forEach((fn) => fn(t));
}
assert.equal(windows, 120, "audio dispatch on every callback");
assert.ok(Math.abs(ticks - 60) <= 2, "30 fps drawing: " + ticks);
assert.ok(storeTicks <= 21 && storeTicks >= 18, "store synced at ~10 Hz: " + storeTicks);
assert.ok(Math.abs(transport.currentTime - 2.0) < 0.05);
transport.pause();
assert.ok(Math.abs(store.getState().currentTime - transport.currentTime) < 1e-9, "pause publishes the exact time");
// External position changes (e.g. opening a song) are adopted by the clock.
store.setState({ currentTime: 0 }, "app:openSong");
assert.equal(transport.currentTime, 0);
console.log("renderer/transport ok");
