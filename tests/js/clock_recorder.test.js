"use strict";
// LoopClock + LoopScheduler (look-ahead audio scheduling) and TakeRecorder (looper takes).
const assert = require("node:assert/strict");
require("../../web/studio/clock.js");
require("../../web/studio/recorder.js");
const { LoopClock, LoopScheduler, TakeRecorder } = globalThis.RSDaw;

let now = 100; // seconds on a fake AudioContext clock
const clock = new LoopClock({ now: () => now, bpm: 120, loopBeats: 4 }); // 2 s loop

// Position / pass math.
clock.start(0);
now += 1.25;
assert.equal(clock.absoluteBeats(), 2.5);
assert.equal(clock.position(), 2.5);
now += 1.0;
assert.equal(clock.pass(), 1);
assert.ok(Math.abs(clock.position() - 0.5) < 1e-9);
assert.ok(Math.abs(clock.beatToTime(8) - (100 + 4)) < 1e-9);

// Tempo change keeps the loop position continuous.
const before = clock.position();
clock.configure(60, 4);
assert.ok(Math.abs(clock.position() - before) < 1e-9);
now += 1; // at 60 BPM one second = one beat
assert.ok(Math.abs(clock.position() - (before + 1)) < 1e-9);
assert.equal(clock.stop(), clock.position());
assert.equal(clock.running, false);
clock.seek(3);
assert.equal(clock.position(), 3);

// Scheduler: exact start times, loop wrap, metronome, stall skipping.
const emitted = [];
const sched = new LoopScheduler({ lookaheadSec: 0.12, onEvent: (ev, when, pass) => emitted.push([ev.click ? "click" : ev.pitch, when, pass]) });
sched.setEvents([{ beat: 0, pitch: 60 }, { beat: 1.5, pitch: 64 }, { beat: 3.9, pitch: 67 }]);
sched.setClick(true, 4, 4, 1);
now = 200;
const c2 = new LoopClock({ now: () => now, bpm: 120, loopBeats: 4 });
c2.start(3.8); // 0.1 s before the loop end
sched.reset(c2);
let total = 0;
for (let i = 0; i < 12; i += 1) {
  total += sched.tick(c2);
  now += 1 / 60;
}
// window covered: beat 3.8 .. ~4.0 + 0.2 s*2 beats -> 3.9 (pass 0), then 0 (pass 1) + click at beat 0
const names = emitted.map((e) => e[0]);
assert.deepEqual(names, [67, 60, "click"]);
assert.ok(Math.abs(emitted[0][1] - (200 + 0.05)) < 1e-9, "note at beat 3.9 is 0.05 s after start");
assert.ok(Math.abs(emitted[1][1] - (200 + 0.1)) < 1e-9, "loop wraps exactly at 0.1 s");
assert.equal(emitted[1][2], 1);
assert.equal(total, 3);
// no duplicates on further ticks inside the already-scheduled window
assert.equal(sched.tick(c2), 0);
// a 5 s stall skips ahead instead of bursting ~10 loops of notes
now += 5;
emitted.length = 0;
sched.tick(c2);
assert.ok(emitted.length <= 3, "no burst after stall: " + emitted.length);
assert.ok(emitted.every((e) => e[1] >= now - 1e-9));

// TakeRecorder: pass-sized takes, replace-then-overdub, held notes carry over.
const rec = new TakeRecorder();
rec.begin(0, "replace");
rec.noteOn(60, 100, 0.5);
rec.noteOff(60, 1.0);
rec.noteOn(64, 90, 3.5); // still held at the pass boundary
let chunk = rec.takeChunk();
assert.deepEqual(chunk, { notes: [{ pitch: 60, start: 0.5, duration: 0.5, velocity: 100 }], mode: "replace" });
assert.equal(rec.heldCount, 1);
assert.deepEqual(rec.pending(4.25).map((n) => [n.pitch, n.duration, Boolean(n.held)]), [[64, 0.75, true]]);
rec.noteOff(64, 4.5);
rec.noteOn(67, 300, 5); // velocity is clamped
rec.noteOn(67, 80, 5.5); // re-trigger closes the previous 67
chunk = rec.takeChunk();
assert.equal(chunk.mode, "overdub", "later passes overdub after a replace");
assert.deepEqual(chunk.notes.map((n) => [n.pitch, n.start, n.duration, n.velocity]), [[64, 3.5, 1, 90], [67, 5, 0.5, 127]]);
assert.equal(rec.takeChunk(), null, "empty pass commits nothing");
chunk = rec.end(6);
assert.deepEqual(chunk.notes.map((n) => [n.pitch, n.duration]), [[67, 0.5]]);
assert.equal(rec.active, false);
rec.noteOn(70, 100, 7); // ignored when not recording
assert.equal(rec.heldCount, 0);
// punch stays punch on later passes
const punch = new TakeRecorder();
punch.begin(0, "punch");
punch.noteOn(50, 100, 0.1);
punch.noteOff(50, 0.2);
assert.equal(punch.takeChunk().mode, "punch");
punch.noteOn(50, 100, 4.1);
punch.noteOff(50, 4.2);
assert.equal(punch.takeChunk().mode, "punch");
console.log("clock/recorder ok");
