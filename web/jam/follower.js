/* RS Studio DAW — Jam room brains: tempo/phase following and playing-energy tracking
 *
 * Pure, deterministic, clock-agnostic (times are passed in), so they are unit-tested in node.
 *
 * TempoFollower — the band follows your lead:
 *   * phase: each of your notes is compared with the nearest line of the band's beat grid
 *     (straight or swung eighths); the smoothed early/late error is fed back as a small
 *     position nudge, so the band leans toward where you actually play;
 *   * tempo: inter-onset intervals (to the previous 1-3 notes, so swing and mixed rhythms work)
 *     are snapped to the nearest grid multiple; their median gives "your tempo";
 *   * control: the band moves toward your tempo with `strength` (0 = metronome, 1 = follow
 *     fully), time constant `responseSec`, at most `maxRate` BPM per second, and never leaves
 *     base tempo ± `rangePct` %.
 * EnergyTracker — how hard and how much you play (velocity + note density), 0..1, relaxing to a
 *   resting level when you stop. bandLevels(energy) maps it to band dynamics.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function median(values) {
    if (!values.length) {
      return null;
    }
    const s = values.slice().sort((a, b) => a - b);
    const m = Math.floor(s.length / 2);
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }

  class TempoFollower {
    constructor(options) {
      const o = options || {};
      this.baseBpm = o.bpm || 120;
      this.bpm = this.baseBpm;
      this.strength = o.strength === undefined ? 0.6 : clamp(o.strength, 0, 1);
      this.rangePct = o.rangePct === undefined ? 8 : clamp(o.rangePct, 0, 50);
      this.responseSec = o.responseSec === undefined ? 1.5 : Math.max(0.05, o.responseSec);
      this.maxRate = o.maxRate === undefined ? 8 : Math.max(0.1, o.maxRate); // BPM per second
      this.swing = o.swing === undefined ? 0.5 : clamp(o.swing, 0.5, 0.75); // position of the off-beat eighth
      this.windowSize = o.window || 12;
      this.reset();
    }

    reset() {
      this.onsets = []; // [{time, beat}]
      this.estimates = []; // recent per-interval tempo estimates (BPM)
      this.userBpm = null;
      this.confidence = 0;
      this.offset = 0; // smoothed phase error still to correct (beats; + = you are late)
      this.lastError = null; // beats, most recent note
      this.lastErrorMs = null;
      this.bpm = clamp(this.bpm, this.minBpm, this.maxBpm);
    }

    get minBpm() {
      return this.baseBpm * (1 - this.rangePct / 100);
    }

    get maxBpm() {
      return this.baseBpm * (1 + this.rangePct / 100);
    }

    setBase(bpm) {
      this.baseBpm = bpm;
      this.bpm = bpm;
      this.reset();
    }

    configure(options) {
      const o = options || {};
      if (o.strength !== undefined) {
        this.strength = clamp(o.strength, 0, 1);
      }
      if (o.rangePct !== undefined) {
        this.rangePct = clamp(o.rangePct, 0, 50);
        this.bpm = clamp(this.bpm, this.minBpm, this.maxBpm);
      }
      if (o.responseSec !== undefined) {
        this.responseSec = Math.max(0.05, o.responseSec);
      }
      if (o.swing !== undefined) {
        this.swing = clamp(o.swing, 0.5, 0.75);
      }
    }

    /** Nearest grid line (beats) to `beat`: downbeats and the (possibly swung) off-beat eighths. */
    nearestGrid(beat) {
      const base = Math.floor(beat);
      const candidates = [base, base + this.swing, base + 1];
      let best = candidates[0];
      for (let i = 1; i < candidates.length; i += 1) {
        if (Math.abs(candidates[i] - beat) < Math.abs(best - beat)) {
          best = candidates[i];
        }
      }
      return best;
    }

    /**
     * A note you played: `time` in seconds (any clock), `bandBeat` the band's absolute beat at
     * that moment. Returns the phase error in beats (+ = late) or null if it was ambiguous.
     */
    onset(time, bandBeat) {
      // -- phase ------------------------------------------------------------------------
      const grid = this.nearestGrid(bandBeat);
      const err = bandBeat - grid;
      const tolerance = 0.22; // beats: farther from any grid line = a deliberate off-grid note
      let used = null;
      if (Math.abs(err) <= tolerance) {
        this.offset = this.offset === 0 ? err : 0.6 * this.offset + 0.4 * err;
        this.lastError = err;
        this.lastErrorMs = (err * 60000) / this.bpm;
        used = err;
      }
      // -- tempo ------------------------------------------------------------------------
      let best = null;
      for (let back = 1; back <= 3 && back <= this.onsets.length; back += 1) {
        const prev = this.onsets[this.onsets.length - back];
        const ioi = time - prev.time;
        if (ioi < 0.08 || ioi > 2.5) {
          continue;
        }
        const ioiBeats = (ioi * this.bpm) / 60;
        const k = Math.round(ioiBeats * 2) / 2; // multiples of an eighth
        if (k < 0.5 || k > 2) {
          continue;
        }
        const rel = Math.abs(ioiBeats - k) / k;
        if (rel < 0.2 && (best === null || rel < best.rel)) {
          best = { rel: rel, bpm: (60 * k) / ioi };
        }
      }
      if (best) {
        this.estimates.push(best.bpm);
        if (this.estimates.length > this.windowSize) {
          this.estimates.shift();
        }
        this._estimate();
      }
      this.onsets.push({ time: time, beat: bandBeat });
      if (this.onsets.length > this.windowSize) {
        this.onsets.shift();
      }
      return used;
    }

    _estimate() {
      const est = this.estimates;
      if (est.length < 3) {
        this.userBpm = null;
        this.confidence = 0;
        return;
      }
      const med = median(est);
      const spread = median(est.map((v) => Math.abs(v - med))) / med; // relative MAD
      this.userBpm = med;
      this.confidence = clamp((est.length / this.windowSize) * 0.5 + 0.5 - spread * 8, 0, 1);
    }

    /** Forget stale tempo evidence (call when you stop playing for a while). */
    idle(time, silenceSec) {
      const last = this.onsets.length ? this.onsets[this.onsets.length - 1].time : null;
      if (last !== null && time - last > (silenceSec || 3)) {
        this.onsets = [];
        this.estimates = [];
        this.userBpm = null;
        this.confidence = 0;
        this.offset = 0;
      }
    }

    /**
     * Advance `dt` seconds: returns {bpm, nudge} — the band's new tempo and the position
     * correction (beats) to apply to its clock now.
     */
    update(dt) {
      const step = Math.max(0, dt);
      const alpha = 1 - Math.exp(-step / this.responseSec);
      let nudge = 0;
      if (this.strength > 0 && this.offset !== 0) {
        // You are late (offset > 0): the band is ahead of you, so hold it back (negative nudge).
        const corr = this.offset * alpha * this.strength;
        this.offset -= corr;
        nudge = clamp(-corr, -0.03, 0.03);
        if (Math.abs(this.offset) < 1e-4) {
          this.offset = 0;
        }
      }
      if (this.strength > 0 && this.userBpm !== null && this.confidence >= 0.3) {
        const target = clamp(this.userBpm, this.minBpm, this.maxBpm);
        const desired = (target - this.bpm) * this.strength * alpha;
        const maxStep = this.maxRate * step;
        this.bpm += clamp(desired, -maxStep, maxStep);
      }
      this.bpm = clamp(this.bpm, this.minBpm, this.maxBpm);
      return { bpm: this.bpm, nudge: nudge };
    }
  }

  class EnergyTracker {
    constructor(options) {
      const o = options || {};
      this.densityFull = o.densityFull || 6; // notes per second that count as "full"
      this.windowSec = o.windowSec || 2;
      this.tauSec = o.tauSec || 1.2;
      this.resting = o.resting === undefined ? 0.35 : o.resting;
      this.reset();
    }

    reset() {
      this.times = [];
      this.velocity = this.resting; // smoothed 0..1
      this.energy = this.resting;
      this._lastTime = null;
    }

    onset(time, velocity) {
      this.times.push(time);
      const v = clamp((velocity || 100) / 127, 0, 1);
      this.velocity = 0.7 * this.velocity + 0.3 * v;
    }

    /** Energy 0..1 at `time`: 55 % how hard you play, 45 % how much; relaxes when you stop. */
    update(time) {
      const cutoff = time - this.windowSec;
      while (this.times.length && this.times[0] < cutoff) {
        this.times.shift();
      }
      const density = clamp(this.times.length / this.windowSec / this.densityFull, 0, 1);
      const playing = this.times.length > 0;
      const target = playing ? 0.55 * this.velocity + 0.45 * density : this.resting;
      const dt = this._lastTime === null ? 0 : Math.max(0, time - this._lastTime);
      this._lastTime = time;
      const alpha = dt > 0 ? 1 - Math.exp(-dt / this.tauSec) : 1;
      this.energy += (target - this.energy) * alpha;
      if (!playing) {
        this.velocity += (this.resting - this.velocity) * alpha;
      }
      return this.energy;
    }
  }

  /**
   * Band dynamics for an energy level: bus gains per role, a velocity scale for the band's notes,
   * whether the accompaniment thins out (quiet playing) and whether drums play their fills/accents.
   */
  function bandLevels(energy) {
    const e = clamp(energy, 0, 1);
    return {
      drums: 0.45 + 0.55 * e,
      bass: 0.55 + 0.45 * e,
      comp: e < 0.2 ? 0.25 : 0.4 + 0.5 * e,
      lead: 0.35 + 0.5 * e,
      velocityScale: 0.7 + 0.5 * e,
      thin: e < 0.3, // drums: kick + hats only, comp sparse
      full: e > 0.75, // every drum note, accents
    };
  }

  RSDaw.TempoFollower = TempoFollower;
  RSDaw.EnergyTracker = EnergyTracker;
  RSDaw.bandLevels = bandLevels;
  RSDaw.JamMath = { clamp: clamp, median: median };
})(typeof window !== "undefined" ? window : globalThis);
