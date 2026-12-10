"use strict";
// Track sound controls (web/studio/sound.js) and the timbre editor's DSP (pitch detection, loop points).
const assert = require("node:assert/strict");
global.window = globalThis;
require("../../web/presets/library.js");
require("../../web/studio/sound.js");
require("../../web/studio/timbre.js");
const { TrackSound, TimbreDsp } = globalThis.RSDaw;
const lib = new Map(globalThis.RSDawLibrary.presets.map((p) => [p.id, p]));

// -- track sound ----------------------------------------------------------------------------------
const bassPreset = lib.get("slap-bass");
const libPatch = { id: "slap-bass", engine: "library", library_id: "slap-bass" };
const base = TrackSound.baseSound(libPatch, bassPreset);
assert.equal(base.release, bassPreset.controls.release);
assert.equal(base.reverb, bassPreset.controls.reverb);
assert.equal(base.velocity, bassPreset.controls.velocity);
const track = { id: "trk_1", sound: { cutoff: 800, reverb: 0.5, bogus: 3 } };
const eff = TrackSound.effective(track, libPatch, bassPreset);
assert.equal(eff.cutoff, 800);
assert.equal(eff.reverb, 0.5);
assert.equal(eff.attack, bassPreset.controls.attack);
assert.equal(eff.bogus, undefined, "unknown keys are ignored");
assert.deepEqual(TrackSound.voiceSound(track), { cutoff: 800 }, "chorus/reverb are bus effects, not voice settings");
assert.equal(TrackSound.voiceSound({ sound: { reverb: 0.2 } }), null);
assert.equal(TrackSound.voiceSound({}), null);
assert.deepEqual(TrackSound.busFx(track, libPatch, bassPreset), { chorus: bassPreset.controls.chorus || 0, reverb: 0.5 });
assert.deepEqual(TrackSound.busFx({}, libPatch, bassPreset), { chorus: bassPreset.controls.chorus || 0, reverb: bassPreset.controls.reverb });

const samplePatch = { engine: "sample", envelope: { attack_sec: 0.01, decay_sec: 0.1, sustain_level: 1, release_sec: 0.3 }, cutoff_hz: 1200, resonance: 0.2, drive: 0.1, velocity_sensitivity: 0.5 };
const sb = TrackSound.baseSound(samplePatch, null);
assert.deepEqual([sb.attack, sb.release, sb.cutoff, sb.resonance, sb.drive, sb.velocity, sb.reverb], [0.01, 0.3, 1200, 0.2, 0.1, 0.5, 0]);
const builtin = TrackSound.baseSound({ id: "plucked_clean", engine: "karplus", builtin: true, tail_sec: 0.18 }, null);
assert.deepEqual([builtin.cutoff, builtin.reverb, builtin.velocity], [20000, 0, 1]);
assert.deepEqual(TrackSound.appliesTo({ engine: "karplus" }).indexOf("release"), -1);
assert.equal(TrackSound.appliesTo(libPatch).length, 8);
assert.equal(TrackSound.clampField("drive", 3), 1);
assert.equal(TrackSound.clampField("cutoff", 1), 40);
assert.equal(TrackSound.clampField("nope", 1), null);
TrackSound.FIELDS.forEach((f) => {
  [f.min, f.max, (f.min + f.max) / 2].forEach((v) => {
    const back = f.map.from(f.map.to(v));
    const tol = f.key === "cutoff" ? v * 0.01 + 1 : (f.max - f.min) * 0.01 + 1e-3;
    assert.ok(Math.abs(back - v) <= tol, `${f.key}: ${v} -> ${back}`);
  });
  assert.equal(typeof f.fmt(f.max), "string");
});

// -- pitch detection ------------------------------------------------------------------------------------
const SR = 44100;
function signal(freq, seconds, opts) {
  const o = opts || {};
  const n = Math.round(seconds * SR);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i += 1) {
    const t = i / SR;
    let v = 0;
    const harmonics = o.harmonics || 1;
    for (let h = 1; h <= harmonics; h += 1) {
      v += Math.sin(2 * Math.PI * freq * h * t) / h;
    }
    const env = Math.min(1, t / 0.01) * (o.decay ? Math.exp(-t * o.decay) : 1);
    out[i] = 0.5 * v * env;
  }
  return out;
}
[[110, 45], [220, 57], [261.63, 60], [440, 69], [880, 81], [98, 43]].forEach(([freq, midi]) => {
  const found = TimbreDsp.detectPitch(signal(freq, 0.8, { harmonics: 6 }), SR);
  assert.ok(found, `pitch found for ${freq}`);
  assert.equal(found.midi, midi, `${freq} Hz -> ${midi}`);
  assert.ok(Math.abs(found.cents) <= 3, `${freq} Hz cents ${found.cents}`);
  assert.ok(found.confidence > 0.8);
});
const sharp = TimbreDsp.detectPitch(signal(440 * Math.pow(2, 30 / 1200), 0.6), SR);
assert.equal(sharp.midi, 69);
assert.ok(Math.abs(sharp.cents - 30) <= 3, `+30 cents, got ${sharp.cents}`);
let seed = 9;
const noise = new Float32Array(SR).map(() => {
  seed = (seed * 16807) % 2147483647;
  return seed / 2147483647 - 0.5;
});
assert.equal(TimbreDsp.detectPitch(noise, SR), null, "noise has no pitch");
assert.equal(TimbreDsp.detectPitch(new Float32Array(SR), SR), null, "silence has no pitch");
assert.equal(TimbreDsp.detectPitch(new Float32Array(100), SR), null, "too short");

// -- loop points ------------------------------------------------------------------------------------
const sustained = signal(220, 1.5, { harmonics: 4 });
for (let i = Math.round(1.3 * SR); i < sustained.length; i += 1) {
  sustained[i] *= 1 - (i - 1.3 * SR) / (0.2 * SR); // fade out at the end
}
const pts = TimbreDsp.findLoopPoints(sustained, SR);
assert.ok(pts, "loop found");
const [ls, le] = pts;
assert.ok(ls > 0.05 * SR && le < 1.34 * SR && le - ls > 0.1 * SR, `loop inside the sustain: ${ls}-${le}`);
assert.ok(sustained[ls - 1] <= 0 && sustained[ls] > 0, "start on a rising zero crossing");
assert.ok(sustained[le - 1] <= 0 && sustained[le] > 0, "end on a rising zero crossing");
const period = SR / 220;
const cycles = (le - ls) / period;
assert.ok(Math.abs(cycles - Math.round(cycles)) < 0.05, `whole number of cycles: ${cycles}`);
assert.equal(TimbreDsp.findLoopPoints(new Float32Array(SR), SR), null);
assert.equal(TimbreDsp.findLoopPoints(signal(220, 0.1), SR), null, "too short to loop");

// -- helpers -------------------------------------------------------------------------------------------
assert.equal(TimbreDsp.midiName(60), "C4");
assert.equal(TimbreDsp.midiName(57), "A3");
assert.equal(TimbreDsp.slugify("My Great Sound!!"), "my-great-sound");
assert.equal(TimbreDsp.slugify("__"), "sound");
assert.ok(/^[a-z0-9]/.test(TimbreDsp.slugify("-x")));
const pk = TimbreDsp.peaks(Float32Array.from([0, 1, -1, 0.5, -0.25, 0]), 2);
assert.deepEqual(Array.from(pk), [-1, 1, -0.25, 0.5]);
const stereo = { length: 3, numberOfChannels: 2, getChannelData: (c) => (c ? Float32Array.from([1, 1, 1]) : Float32Array.from([0, 0.5, -1])) };
assert.deepEqual(Array.from(TimbreDsp.downmix(stereo)), [0.5, 0.75, 0]);

console.log("sound & timbre ok");
