"use strict";
// Jam room: TempoFollower (phase + tempo following), EnergyTracker, band dynamics, band styles, clock nudge.
const assert = require("node:assert/strict");
global.window = globalThis;
require("../../web/presets/library.js");
require("../../web/studio/clock.js");
require("../../web/jam/follower.js");
require("../../web/jam/styles.js");
const { TempoFollower, EnergyTracker, bandLevels, JamStyles, LoopClock } = globalThis.RSDaw;

const close = (a, b, tol, msg) => assert.ok(Math.abs(a - b) <= tol, (msg || "") + ` expected ${b} ± ${tol}, got ${a}`);

/** Deterministic PRNG for timing jitter. */
function rng(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

/**
 * Simulate a band (own clock, following) and a player who plays `pattern` (beat lengths in the
 * player's tempo, cycled) at `userBpm`, `lateMs` behind, with ±jitterMs random timing.
 */
function simulate(o) {
  const opts = Object.assign({ bandBpm: 100, userBpm: 100, strength: 1, rangePct: 8, responseSec: 1, seconds: 20, lateMs: 0, jitterMs: 0, pattern: [1], swing: 0.5 }, o);
  const f = new TempoFollower({ bpm: opts.bandBpm, strength: opts.strength, rangePct: opts.rangePct, responseSec: opts.responseSec, swing: opts.swing, maxRate: opts.maxRate });
  const rand = rng(7);
  const dt = 1 / 400;
  let beat = 0;
  let bpm = opts.bandBpm;
  let userBeat = 0;
  let k = 0;
  let nextNote = opts.lateMs / 1000;
  let nextUpdate = 0.025;
  const errors = [];
  const bpmTrace = [];
  let nudges = 0;
  for (let t = 0; t < opts.seconds; t += dt) {
    // `beat` is the band position at time t
    while (nextNote <= t) {
      const bandBeatAtNote = beat - ((t - nextNote) * bpm) / 60;
      const err = f.onset(nextNote, bandBeatAtNote);
      errors.push({ t: nextNote, err: err });
      userBeat += opts.pattern[k % opts.pattern.length];
      k += 1;
      const jitter = opts.jitterMs ? (rand() * 2 - 1) * opts.jitterMs / 1000 : 0;
      nextNote = (userBeat * 60) / opts.userBpm + opts.lateMs / 1000 + jitter;
    }
    if (t >= nextUpdate) {
      const r = f.update(0.025);
      bpmTrace.push({ t: t, bpm: r.bpm });
      bpm = r.bpm;
      beat += r.nudge;
      nudges += r.nudge;
      nextUpdate += 0.025;
    }
    beat += (bpm / 60) * dt;
  }
  return { f: f, bpm: bpm, errors: errors, bpmTrace: bpmTrace, nudges: nudges };
}

// 1. Strength 0: the band keeps its tempo, but "your tempo" is still measured.
let r = simulate({ userBpm: 106, strength: 0 });
assert.equal(r.bpm, 100);
assert.equal(r.nudges, 0);
close(r.f.userBpm, 106, 0.5, "user tempo estimate");
assert.ok(r.f.confidence > 0.8);

// 2. Full follow within range: the band ends up at the player's tempo.
r = simulate({ userBpm: 106, strength: 1, rangePct: 8 });
close(r.bpm, 106, 0.6, "band follows to 106");

// 3. Range clamp: ±3 % never goes past 103.
r = simulate({ userBpm: 110, strength: 1, rangePct: 3 });
close(r.bpm, 103, 0.01, "clamped at the range");
assert.ok(r.bpmTrace.every((p) => p.bpm <= 103 + 1e-9));

// 4. Partial strength follows part of the way within the same time; the rate limit holds.
r = simulate({ userBpm: 108, strength: 0.3, rangePct: 10, seconds: 6, responseSec: 1.5 });
assert.ok(r.bpm > 100 && r.bpm < 108, `partial follow ended at ${r.bpm}`);
r = simulate({ userBpm: 112, strength: 1, rangePct: 20, responseSec: 0.05, maxRate: 2, seconds: 6 });
for (let i = 1; i < r.bpmTrace.length; i += 1) {
  assert.ok(r.bpmTrace[i].bpm - r.bpmTrace[i - 1].bpm <= 2 * 0.025 + 1e-9, "max 2 BPM/s");
}

// 5. Slower player, with human jitter: tempo still followed.
r = simulate({ bandBpm: 120, userBpm: 114, strength: 1, rangePct: 8, jitterMs: 15, pattern: [0.5, 0.5, 1, 0.5, 0.5, 1] });
close(r.bpm, 114, 1.5, "follows a slower, jittery player");

// 6. Phase: a player consistently 40 ms late at the same tempo pulls the band back.
r = simulate({ userBpm: 100, lateMs: 40, strength: 1, seconds: 12 });
close(r.errors[0].err * 600, 40, 1, "first note measured 40 ms late"); // 1 beat = 600 ms at 100 BPM
const tail = r.errors.slice(-5).map((e) => Math.abs(e.err * 600));
assert.ok(Math.max(...tail) < 6, `late offset absorbed, residual ${tail}`);
close(r.nudges, -40 / 600, 0.01, "band held back by ~40 ms in total");
close(r.bpm, 100, 0.3, "no tempo change from a pure offset");
r = simulate({ userBpm: 100, lateMs: -30, strength: 0.5, seconds: 12 });
assert.ok(r.nudges > 0 && r.nudges < 30 / 600, "an early player pulls the band ahead, half as much at 50 %");

// 7. Swung eighths (2:1) against a swing-aware grid: in time, tempo unaffected.
r = simulate({ userBpm: 100, pattern: [2 / 3, 1 / 3], swing: 2 / 3, strength: 1 });
assert.ok(r.errors.slice(2).every((e) => e.err !== null && Math.abs(e.err) < 0.01), "swung notes sit on the swung grid");
close(r.f.userBpm, 100, 0.5);
close(r.bpm, 100, 0.3);

// 8. Ambiguous (between grid lines) notes do not move the phase; silence forgets stale tempo.
const f = new TempoFollower({ bpm: 100 });
assert.equal(f.onset(1.0, 4.25), null); // a sixteenth between two eighth-note lines
assert.equal(f.offset, 0);
assert.ok(Math.abs(f.onset(1.6, 5.02) - 0.02) < 1e-12);
f.onset(2.2, 6.0);
f.onset(2.8, 7.0);
f.onset(3.4, 8.0);
assert.ok(f.userBpm !== null);
f.idle(9, 4);
assert.equal(f.userBpm, null);
assert.equal(f.onsets.length, 0);
f.setBase(90);
assert.equal(f.bpm, 90);
close(f.minBpm, 90 * 0.92, 1e-9);

// 9. Energy: hard + dense playing is high, soft + sparse is low, silence relaxes to resting.
function energyOf(vel, perSec, seconds) {
  const e = new EnergyTracker();
  let t = 0;
  let v = 0;
  for (; t < seconds; t += 0.05) {
    while (v <= t) {
      e.onset(v, vel);
      v += 1 / perSec;
    }
    e.update(t);
  }
  return e;
}
const loud = energyOf(120, 8, 4);
const soft = energyOf(40, 1, 4);
assert.ok(loud.energy > 0.75, `loud ${loud.energy}`);
assert.ok(soft.energy < 0.45, `soft ${soft.energy}`);
for (let t = 4; t < 14; t += 0.05) {
  loud.update(t);
}
close(loud.energy, 0.35, 0.02, "relaxes to resting");

// 10. Band dynamics are monotonic; quiet thins the band, loud plays everything.
const lo = bandLevels(0.1);
const mid = bandLevels(0.5);
const hi = bandLevels(0.95);
["drums", "bass", "comp", "lead", "velocityScale"].forEach((k) => assert.ok(lo[k] < mid[k] && mid[k] < hi[k], k));
assert.equal(lo.thin, true);
assert.equal(mid.thin || mid.full, false);
assert.equal(hi.full, true);

// 11. Styles: real library riffs, key transposition folded to ±6, drums untouched, swing warp.
const lib = globalThis.RSDawLibrary;
const ids = new Set(lib.presets.map((p) => p.id));
JamStyles.STYLES.forEach((s) => {
  s.parts.forEach((p) => {
    assert.ok(ids.has(p.riff), `${s.id}: riff ${p.riff}`);
    if (p.instrument) {
      assert.ok(ids.has(p.instrument), `${s.id}: instrument ${p.instrument}`);
    }
  });
  assert.ok(s.parts.some((p) => p.role === "drums"), `${s.id} has drums`);
});
assert.equal(JamStyles.keyShift("E", "G"), 3);
assert.equal(JamStyles.keyShift("E", "C"), -4);
assert.equal(JamStyles.keyShift("E", "Bb"), -6);
assert.equal(JamStyles.keyShift("C", "F#"), -6);
assert.equal(JamStyles.keyShift("C", "F"), 5);
assert.equal(JamStyles.keyShift("A", "A"), 0);
const funk = JamStyles.STYLES.find((s) => s.id === "funk");
const inE = JamStyles.bandEvents(funk, "E", lib);
const inG = JamStyles.bandEvents(funk, "G", lib);
assert.equal(inE.events.length, inG.events.length);
assert.equal(inE.loopBeats, 8);
inE.events.forEach((e, i) => {
  const g = inG.events[i];
  assert.equal(g.pitch - e.pitch, e.drums ? 0 : 3, "drums fixed, melodic +3");
  assert.ok(i === 0 || inE.events[i - 1].beat <= e.beat, "sorted");
  assert.ok(e.beat >= 0 && e.beat < inE.loopBeats);
});
const jazz = JamStyles.STYLES.find((s) => s.id === "jazz");
close(JamStyles.styleSwing(jazz, lib), 0.5 + 0.2 / 2 + 0.0001, 0.1);
close(JamStyles.swingWarp(0.5, 1 / 3), 2 / 3, 1e-12);
assert.equal(JamStyles.swingWarp(0.5, 0), 0.5);

// 12. LoopClock.nudge shifts the position without touching the tempo.
let now = 10;
const clock = new LoopClock({ now: () => now, bpm: 100, loopBeats: 8 });
clock.start(0);
now += 0.6; // one beat
close(clock.position(), 1, 1e-9);
clock.nudge(-0.05);
close(clock.position(), 0.95, 1e-9);
assert.equal(clock.bpm, 100);
clock.stop();
clock.nudge(0.1);
close(clock.position(), 1.05, 1e-9);

console.log("jam ok");
