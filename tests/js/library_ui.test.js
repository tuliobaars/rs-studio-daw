"use strict";
// Sampler math against the real library, WAV encoding + tail folding, splitter behaviour, search.
const assert = require("node:assert/strict");
require("../../web/presets/library.js"); // defines globalThis.RSDawLibrary (window === globalThis here)
require("../../web/studio/sampler.js");
require("../../web/studio/exporter.js");
require("../../web/studio/splitter.js");
require("../../web/studio/browser.js");
const R = globalThis.RSDaw;
const M = R.SamplerMath;
const lib = globalThis.RSDawLibrary;
const get = (id) => lib.presets.find((p) => p.id === id);

// -- zone / velocity-layer / kit selection --------------------------------------------------
const grand = get("grand-piano").sampler;
const soft = M.pickZone(grand, 60, 0.3);
const hard = M.pickZone(grand, 60, 0.9);
assert.equal(soft.root, hard.root, "same key zone");
assert.deepEqual([soft.vel, hard.vel], [[0, 0.6], [0.6, 1]], "velocity layers");
assert.deepEqual(M.pickZone(grand, 60, 1).vel, [0.6, 1], "full velocity lands in the top layer");
for (let pitch = 9; pitch <= 120; pitch += 1) {
  const z = M.pickZone(grand, pitch, 0.5);
  assert.ok(pitch >= z.lo && pitch <= z.hi, "grand piano covers " + pitch);
}
const clean = get("clean-guitar").sampler;
assert.equal(M.pickZone(clean, 10, 0.5).root, 42, "below every zone: nearest root");
assert.equal(M.pickZone({ zones: [] }, 60, 0.5), null);
const kit = get("funk-kit").sampler;
assert.equal(M.kitPad(kit, 36).name, "Kick");
assert.equal(M.kitPad(kit, 42).group, "hat");
assert.equal(M.kitPad(kit, 99), null);

// -- pitch & level math --------------------------------------------------------------------
const zone = { root: 60, tune: 0 };
assert.equal(M.zoneRate(zone, 72, {}), 2);
assert.ok(Math.abs(M.zoneRate(zone, 60, { octave: -1 }) - 0.5) < 1e-12);
assert.ok(Math.abs(M.zoneRate({ root: 60, tune: 100 }, 60, {}) - Math.pow(2, 1 / 12)) < 1e-12, "100 cents = 1 semitone");
assert.equal(M.velocityGain(1, { velocity: 0.6 }, 0), 1);
assert.ok(Math.abs(M.velocityGain(0, { velocity: 0.6 }, 0) - 0.4) < 1e-12, "60% sensitivity keeps 40% at velocity 0");
assert.ok(Math.abs(M.velocityGain(1, { velocity: 0, volume: -6 }, 0) - Math.pow(10, -6 / 20)) < 1e-12);
globalThis.atob = (b64) => Buffer.from(b64, "base64").toString("binary");
assert.deepEqual(Array.from(new Uint8Array(M.base64ToArrayBuffer("data:audio/mpeg;base64,AAEC/w=="))), [0, 1, 2, 255]);

// -- sampler catalog helpers (no Web Audio needed) --------------------------------------------
const sampler = new R.LibrarySampler({ library: lib });
assert.equal(sampler.has("grand-piano"), true);
assert.equal(sampler.has("funk-groove"), false, "loops are not instruments");
assert.equal(sampler.isReady("grand-piano"), false);
assert.equal(sampler._packName(get("slow-strings")), "string-ensemble", "shared sample pack");

// -- WAV encoding & seamless tail folding ------------------------------------------------------
const wav = new DataView(R.StudioExporter.encodeWav([new Float32Array([0, 1, -1, 0.5]), new Float32Array([0, -1, 1, 2])], 44100));
const tag = (o) => String.fromCharCode(wav.getUint8(o), wav.getUint8(o + 1), wav.getUint8(o + 2), wav.getUint8(o + 3));
assert.deepEqual([tag(0), tag(8), tag(12), tag(36)], ["RIFF", "WAVE", "fmt ", "data"]);
assert.deepEqual([wav.getUint16(22, true), wav.getUint32(24, true), wav.getUint16(34, true), wav.getUint32(40, true)], [2, 44100, 16, 16]);
assert.deepEqual([0, 1, 2, 3, 4, 5, 6, 7].map((i) => wav.getInt16(44 + 2 * i, true)), [0, 0, 32767, -32767, -32767, 32767, 16384, 32767]);
const folded = R.StudioExporter.foldTail([new Float32Array([0.1, 0.2, 0.3, 0.4, 0.5])], 3);
assert.deepEqual(Array.from(folded[0]).map((v) => Math.round(v * 100) / 100), [0.5, 0.7, 0.3], "tail added onto the loop start");
const loud = R.StudioExporter.foldTail([new Float32Array([3, -3])], 2)[0];
assert.ok(loud[0] <= 1 && loud[0] > 0.95 && loud[1] >= -1 && loud[1] < -0.95, "folded overs are soft-limited to the ceiling");

// -- splitter: clamping, persistence, keyboard, reset ------------------------------------------
assert.equal(R.clampSize(50, 100, 400), 100);
assert.equal(R.clampSize(999, 100, 400), 400);
assert.equal(R.clampSize(250.4, 100, 50), 100, "max below min -> min wins");
const store = new Map();
globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
function fakeEl() {
  const listeners = {};
  const props = {};
  return {
    attrs: {}, listeners: listeners, classList: { add() {}, remove() {} }, title: "",
    style: { setProperty: (k, v) => (props[k] = v), getPropertyValue: (k) => props[k] },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(type, fn) { listeners[type] = fn; },
  };
}
const host = fakeEl();
const handle = fakeEl();
let available = 600;
let changes = 0;
const split = new R.Splitter(handle, { host: host, variable: "--w", axis: "x", key: "t", initial: 300, min: 200, max: () => available, label: "Lib", onChange: () => (changes += 1) });
assert.equal(host.style.getPropertyValue("--w"), "300px");
assert.equal(handle.attrs.role, "separator");
assert.equal(handle.attrs["aria-orientation"], "vertical");
const key = (k, shift) => handle.listeners.keydown({ key: k, shiftKey: Boolean(shift), preventDefault() {} });
key("ArrowRight");
assert.equal(split.current, 316);
key("ArrowLeft", true);
assert.equal(split.current, 252);
key("End");
assert.equal(split.current, 600);
assert.equal(store.get("rsdaw.layout.t"), "600", "persisted");
available = 450; // the window shrank: a stored size is re-clamped
split.apply();
assert.equal(host.style.getPropertyValue("--w"), "450px");
handle.listeners.dblclick();
assert.equal(split.current, 300, "double-click resets");
const restored = new R.Splitter(fakeEl(), { host: fakeEl(), variable: "--w", axis: "y", key: "t", initial: 100, min: 50, max: 1000 });
assert.equal(restored.current, 300, "restored from storage");
assert.ok(changes >= 4);

// -- library search ------------------------------------------------------------------------------
assert.equal(R.libraryMatches(get("grand-piano"), "grand piano"), true);
assert.equal(R.libraryMatches(get("grand-piano"), "keyboards acoustic"), true, "family + tag words");
assert.equal(R.libraryMatches(get("grand-piano"), "organ"), false);
assert.equal(R.libraryMatches(get("funk-groove"), ""), true);
console.log("library/ui ok");
