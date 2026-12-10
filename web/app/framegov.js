/* RS Studio DAW — Adaptive frame governor: 30 or 60 fps from device specs + measured frame cost
 *
 * Usage inside a requestAnimationFrame loop:
 *
 *     if (gov.shouldRender(nowMs)) {
 *       const t0 = performance.now();
 *       draw();
 *       gov.reportWork(performance.now() - t0, nowMs);
 *     }
 *
 * Mode "auto" starts at 60 fps on capable machines (>= 4 cores, >= 4 GB, no Save-Data or
 * reduced-motion preference) and 30 fps otherwise, then adapts: it drops to 30 when frames are
 * expensive or the browser cannot deliver 60 Hz callbacks, and probes back up to 60 only after a
 * sustained period of headroom (with hysteresis so it never flaps). Modes "60" / "30" are fixed.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const MODES = ["auto", "60", "30"];
  const HEAVY_WORK_MS = 9.0; // > ~55% of a 16.7 ms frame budget
  const LIGHT_WORK_MS = 4.0;
  const SLOW_RAF_MS = 24.0; // rAF arriving slower than ~42 Hz means 60 fps is not achievable
  const DOWNGRADE_AFTER_FRAMES = 45;
  const UPGRADE_AFTER_MS = 4000;
  const UPGRADE_AFTER_DOWNGRADE_MS = 12000;

  function detectDeviceTier(env) {
    const nav = (env && env.navigator) || global.navigator || {};
    const cores = Number(nav.hardwareConcurrency) || 2;
    const memory = Number(nav.deviceMemory) || 4; // Chromium-only API; assume mid-range when absent
    const saveData = Boolean(nav.connection && nav.connection.saveData);
    let reducedMotion = false;
    const matchMedia = (env && env.matchMedia) || global.matchMedia;
    try {
      reducedMotion = Boolean(matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (err) {
      reducedMotion = false;
    }
    const low = cores < 4 || memory < 4 || saveData || reducedMotion;
    return {
      tier: low ? "low" : "high",
      cores: cores,
      memory: memory,
      saveData: saveData,
      reducedMotion: reducedMotion,
      // Preference signals pin auto mode to 30 fps; pure hardware signals may be upgraded at runtime.
      pinned: saveData || reducedMotion,
    };
  }

  class FrameGovernor {
    constructor(options) {
      const opts = options || {};
      this.tierInfo = opts.tierInfo || detectDeviceTier(opts.env);
      this.mode = MODES.indexOf(String(opts.mode)) >= 0 ? String(opts.mode) : "auto";
      this._autoFps = this.tierInfo.tier === "high" ? 60 : 30;
      this._nextDue = -Infinity;
      this._lastRaf = null;
      this._rafAvg = 16.7;
      this._workAvg = 0;
      this._heavyFrames = 0;
      this._lightSince = null;
      this._lastDowngrade = -Infinity;
      this._windowStart = null;
      this._windowFrames = 0;
      this.fps = 0;
      this._listeners = [];
    }

    get targetFps() {
      return this.mode === "auto" ? this._autoFps : Number(this.mode);
    }

    get frameInterval() {
      return 1000 / this.targetFps;
    }

    /** Downscale canvases on constrained devices: returns the device-pixel-ratio cap to use. */
    get pixelRatioCap() {
      return this.targetFps >= 60 && this.tierInfo.tier === "high" ? 2 : 1.25;
    }

    /** Cheaper drawing (no gradients/glows, fewer labels) whenever we are running at 30 fps. */
    get lowDetail() {
      return this.targetFps < 60;
    }

    onChange(listener) {
      this._listeners.push(listener);
      return () => {
        this._listeners = this._listeners.filter((fn) => fn !== listener);
      };
    }

    _emit() {
      const snapshot = this.stats();
      this._listeners.forEach((fn) => {
        try {
          fn(snapshot);
        } catch (err) {
          /* listeners must not break the render loop */
        }
      });
    }

    setMode(mode) {
      const next = MODES.indexOf(String(mode)) >= 0 ? String(mode) : "auto";
      if (next !== this.mode) {
        this.mode = next;
        this._nextDue = -Infinity;
        this._heavyFrames = 0;
        this._lightSince = null;
        this._emit();
      }
    }

    /** Call at the start of every rAF callback; true when this frame should be drawn. */
    shouldRender(nowMs) {
      if (this._lastRaf !== null) {
        const interval = nowMs - this._lastRaf;
        if (interval > 0 && interval < 250) {
          this._rafAvg += (interval - this._rafAvg) * 0.1;
        }
      }
      this._lastRaf = nowMs;
      // Accumulating deadline: the *average* rate matches the target on any refresh rate
      // (60/120/144 Hz), with 3 ms tolerance for timestamp jitter. After a stall (hidden tab,
      // long GC) the schedule re-anchors instead of bursting to catch up.
      if (nowMs >= this._nextDue - 3) {
        const interval = this.frameInterval;
        this._nextDue = nowMs - this._nextDue > interval ? nowMs + interval : this._nextDue + interval;
        return true;
      }
      return false;
    }

    /** Force the next shouldRender() to draw (e.g. after a seek or a data change). */
    invalidate() {
      this._nextDue = -Infinity;
    }

    /** Report the cost (ms) of a drawn frame. Drives the auto 30/60 decision and the fps meter. */
    reportWork(workMs, nowMs) {
      this._workAvg = this._workAvg === 0 ? workMs : this._workAvg + (workMs - this._workAvg) * 0.1;

      if (this._windowStart === null) {
        this._windowStart = nowMs;
      }
      this._windowFrames += 1;
      if (nowMs - this._windowStart >= 1000) {
        this.fps = Math.round((this._windowFrames * 1000) / (nowMs - this._windowStart));
        this._windowStart = nowMs;
        this._windowFrames = 0;
        this._emit();
      }

      if (this.mode !== "auto") {
        return;
      }
      if (this._autoFps === 60) {
        const struggling = this._workAvg > HEAVY_WORK_MS || this._rafAvg > SLOW_RAF_MS;
        this._heavyFrames = struggling ? this._heavyFrames + 1 : Math.max(0, this._heavyFrames - 2);
        if (this._heavyFrames >= DOWNGRADE_AFTER_FRAMES) {
          this._autoFps = 30;
          this._heavyFrames = 0;
          this._lightSince = null;
          this._lastDowngrade = nowMs;
          this._emit();
        }
        return;
      }
      if (this.tierInfo.pinned) {
        return;
      }
      const roomy = this._workAvg < LIGHT_WORK_MS && this._rafAvg < SLOW_RAF_MS;
      if (!roomy) {
        this._lightSince = null;
        return;
      }
      if (this._lightSince === null) {
        this._lightSince = nowMs;
      }
      const needed = Number.isFinite(this._lastDowngrade) ? UPGRADE_AFTER_DOWNGRADE_MS : UPGRADE_AFTER_MS;
      if (nowMs - this._lightSince >= needed) {
        this._autoFps = 60;
        this._lightSince = null;
        this._emit();
      }
    }

    stats() {
      return {
        mode: this.mode,
        targetFps: this.targetFps,
        fps: this.fps,
        workMs: Math.round(this._workAvg * 100) / 100,
        rafMs: Math.round(this._rafAvg * 10) / 10,
        tier: this.tierInfo.tier,
        lowDetail: this.lowDetail,
      };
    }
  }

  RSDaw.FrameGovernor = FrameGovernor;
  RSDaw.detectDeviceTier = detectDeviceTier;
  RSDaw.FRAME_MODES = MODES;
})(typeof window !== "undefined" ? window : globalThis);
