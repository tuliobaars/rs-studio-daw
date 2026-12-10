/* RS Studio DAW — Loop clock + look-ahead audio scheduler for the Studio loop recorder
 *
 * LoopClock maps a time source (the AudioContext clock when available) to "absolute beats": beats
 * since the loop's first downbeat, counting every pass, so abs % loopBeats is the loop position
 * and floor(abs / loopBeats) the pass index. LoopScheduler hands notes to the synth ~120 ms ahead
 * with exact AudioContext start times, so playback stays tight even when frames are drawn at
 * 30 fps, and skips ahead (rather than bursting) after a stall such as a background tab.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  class LoopClock {
    constructor(options) {
      const opts = options || {};
      this._now = opts.now || (() => (global.performance ? global.performance.now() / 1000 : Date.now() / 1000));
      this.bpm = opts.bpm || 120;
      this.loopBeats = opts.loopBeats || 16;
      this.running = false;
      this._anchorTime = 0;
      this._anchorBeat = 0;
      this._stoppedAt = 0;
    }

    setTimeSource(now) {
      const abs = this.absoluteBeats();
      this._now = now;
      this._reanchor(abs);
    }

    now() {
      return this._now();
    }

    _reanchor(absBeat) {
      this._anchorTime = this._now();
      this._anchorBeat = absBeat;
    }

    /** Change tempo / loop length without a jump in the current loop position. */
    configure(bpm, loopBeats) {
      const pos = this.position();
      if (bpm > 0) {
        this.bpm = bpm;
      }
      if (loopBeats > 0) {
        this.loopBeats = loopBeats;
      }
      const clamped = pos % this.loopBeats;
      if (this.running) {
        this._reanchor(this.pass() * this.loopBeats + clamped);
      } else {
        this._stoppedAt = clamped;
      }
    }

    start(fromBeat) {
      const from = fromBeat === undefined ? this._stoppedAt : fromBeat;
      this._reanchor(((from % this.loopBeats) + this.loopBeats) % this.loopBeats);
      this.running = true;
    }

    stop() {
      this._stoppedAt = this.position();
      this.running = false;
      return this._stoppedAt;
    }

    seek(beat) {
      const pos = ((beat % this.loopBeats) + this.loopBeats) % this.loopBeats;
      if (this.running) {
        this._reanchor(this.pass() * this.loopBeats + pos);
      } else {
        this._stoppedAt = pos;
      }
    }

    /**
     * Shift the musical position by `deltaBeats` without a tempo change (phase correction: the
     * Jam band leans toward the player). Positive = jump ahead, negative = hold back.
     */
    nudge(deltaBeats) {
      if (!deltaBeats) {
        return;
      }
      if (this.running) {
        this._anchorBeat += deltaBeats;
      } else {
        this._stoppedAt = (((this._stoppedAt + deltaBeats) % this.loopBeats) + this.loopBeats) % this.loopBeats;
      }
    }

    absoluteBeats(atTime) {
      if (!this.running) {
        return this._stoppedAt;
      }
      const t = atTime === undefined ? this._now() : atTime;
      return this._anchorBeat + ((t - this._anchorTime) * this.bpm) / 60;
    }

    position(atTime) {
      const abs = this.absoluteBeats(atTime);
      return ((abs % this.loopBeats) + this.loopBeats) % this.loopBeats;
    }

    pass(atTime) {
      return Math.floor(this.absoluteBeats(atTime) / this.loopBeats);
    }

    beatToTime(absBeat) {
      return this._anchorTime + ((absBeat - this._anchorBeat) * 60) / this.bpm;
    }

    beatsToSeconds(beats) {
      return (beats * 60) / this.bpm;
    }
  }

  class LoopScheduler {
    constructor(options) {
      const opts = options || {};
      this.lookaheadSec = opts.lookaheadSec || 0.12;
      this.onEvent = opts.onEvent || function () {};
      this.events = []; // [{beat, durBeats, ...}] loop-relative, sorted by beat
      this.clickBeats = []; // [{beat, downbeat}]
      this.metronome = false;
      this._until = null;
    }

    setEvents(events) {
      this.events = (events || []).slice().sort((a, b) => a.beat - b.beat);
    }

    setClick(enabled, loopBeats, beatsPerBar, beatUnitBeats) {
      this.metronome = Boolean(enabled);
      const step = beatUnitBeats || 1;
      this.clickBeats = [];
      for (let b = 0; b < loopBeats - 1e-9; b += step) {
        this.clickBeats.push({ beat: b, downbeat: Math.abs(b % beatsPerBar) < 1e-9 || Math.abs((b % beatsPerBar) - beatsPerBar) < 1e-9 });
      }
    }

    /** Start scheduling from the clock's current position (call on play / seek / loop edits). */
    reset(clock) {
      this._until = clock.absoluteBeats();
    }

    /** Schedule everything in [last horizon, now + lookahead). Returns the number of events emitted. */
    tick(clock) {
      if (!clock.running) {
        return 0;
      }
      const nowAbs = clock.absoluteBeats();
      const horizon = clock.absoluteBeats(clock.now() + this.lookaheadSec);
      // First tick, a stall (> 0.25 s behind: hidden tab, long GC) or a backwards seek: skip to
      // "now" instead of bursting every missed note at once.
      const maxLagBeats = (clock.bpm / 60) * 0.25;
      if (this._until === null || this._until < nowAbs - maxLagBeats || this._until > horizon) {
        this._until = nowAbs;
      }
      const L = clock.loopBeats;
      let emitted = 0;
      let lo = this._until;
      while (lo < horizon) {
        const pass = Math.floor(lo / L);
        const passEnd = (pass + 1) * L;
        const hi = Math.min(horizon, passEnd);
        const relLo = lo - pass * L;
        const relHi = hi - pass * L;
        for (let i = 0; i < this.events.length; i += 1) {
          const ev = this.events[i];
          if (ev.beat >= relHi) {
            break;
          }
          if (ev.beat >= relLo) {
            this.onEvent(ev, clock.beatToTime(pass * L + ev.beat), pass);
            emitted += 1;
          }
        }
        if (this.metronome) {
          for (let i = 0; i < this.clickBeats.length; i += 1) {
            const click = this.clickBeats[i];
            if (click.beat >= relLo && click.beat < relHi) {
              this.onEvent({ click: true, downbeat: click.downbeat, beat: click.beat }, clock.beatToTime(pass * L + click.beat), pass);
              emitted += 1;
            }
          }
        }
        lo = hi;
      }
      this._until = horizon;
      return emitted;
    }
  }

  RSDaw.LoopClock = LoopClock;
  RSDaw.LoopScheduler = LoopScheduler;
})(typeof window !== "undefined" ? window : globalThis);
