/* RS Studio DAW — Take recorder: turns live note-on/off input into per-pass takes
 *
 * Times are "absolute beats" from LoopClock (pass * loopBeats + loop position); the server wraps
 * them into the loop. Every completed loop pass is committed as one take, looper-style:
 *  - the first committed take uses the chosen mode (overdub / replace / punch),
 *  - later passes overdub (replace would erase the previous pass), punch keeps punching.
 * Notes still held at a pass boundary stay pending and land in the next take.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const MIN_NOTE_BEATS = 1 / 64;

  class TakeRecorder {
    constructor() {
      this.active = false;
      this.mode = "overdub";
      this._firstCommit = true;
      this._held = new Map();
      this._done = [];
      this._startAbs = 0;
    }

    begin(absBeat, mode) {
      this.active = true;
      this.mode = mode || "overdub";
      this._firstCommit = true;
      this._held.clear();
      this._done = [];
      this._startAbs = absBeat;
    }

    noteOn(pitch, velocity, absBeat) {
      if (!this.active) {
        return;
      }
      if (this._held.has(pitch)) {
        this.noteOff(pitch, absBeat);
      }
      this._held.set(pitch, { pitch: pitch, velocity: Math.max(1, Math.min(127, Math.round(velocity || 100))), start: absBeat });
    }

    noteOff(pitch, absBeat) {
      const held = this._held.get(pitch);
      if (!held) {
        return null;
      }
      this._held.delete(pitch);
      const note = {
        pitch: held.pitch,
        velocity: held.velocity,
        start: held.start,
        duration: Math.max(MIN_NOTE_BEATS, absBeat - held.start),
      };
      this._done.push(note);
      return note;
    }

    get heldCount() {
      return this._held.size;
    }

    /** Completed notes ready to commit as one take (null when the pass produced nothing). */
    takeChunk() {
      if (this._done.length === 0) {
        return null;
      }
      const notes = this._done.map((n) => ({
        pitch: n.pitch,
        start: Math.round(n.start * 1000) / 1000,
        duration: Math.round(n.duration * 1000) / 1000 || MIN_NOTE_BEATS,
        velocity: n.velocity,
      }));
      this._done = [];
      let mode = this.mode;
      if (!this._firstCommit && mode === "replace") {
        mode = "overdub";
      }
      this._firstCommit = false;
      return { notes: notes, mode: mode };
    }

    /** Stop recording: close held notes at absBeat and return the final chunk. */
    end(absBeat) {
      Array.from(this._held.keys()).forEach((pitch) => this.noteOff(pitch, absBeat));
      const chunk = this.takeChunk();
      this.active = false;
      return chunk;
    }

    /** Notes to draw while recording (completed + held-so-far), in absolute beats. */
    pending(absBeat) {
      const out = this._done.slice();
      this._held.forEach((held) => {
        out.push({ pitch: held.pitch, velocity: held.velocity, start: held.start, duration: Math.max(MIN_NOTE_BEATS, absBeat - held.start), held: true });
      });
      return out;
    }
  }

  RSDaw.TakeRecorder = TakeRecorder;
})(typeof window !== "undefined" ? window : globalThis);
