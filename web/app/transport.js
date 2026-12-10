/* RS Studio DAW — Precision Playback Transport Clock & Note Window Dispatcher
 *
 * The clock lives here, not in the store: every requestAnimationFrame callback advances it and
 * dispatches the audio window (so note timing never depends on the drawing rate), canvas frames
 * are drawn only when the FrameGovernor says so (30 or 60 fps), and the store — which drives DOM
 * updates such as the scrubber and HUD — is synced at most 10 times per second.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const STORE_SYNC_MS = 100;

  function nowMs() {
    return global.performance ? global.performance.now() : Date.now();
  }

  class TransportController {
    constructor(store, options) {
      const opts = options || {};
      this._store = store;
      this._onTick = opts.onTick || function () {};
      this._onWindowAdvance = opts.onWindowAdvance || function () {};
      this._governor =
        opts.governor ||
        (RSDaw.FrameGovernor ? new RSDaw.FrameGovernor({ mode: store.getState().frameRateMode }) : null);
      this._rafId = null;
      this._lastFrameMs = 0;
      this._lastStoreSync = 0;
      this._time = store.getState().currentTime || 0;
      // Adopt positions set by other code (e.g. opening a song resets currentTime to 0).
      store.subscribe((next, prev, reason) => {
        if (String(reason || "").indexOf("transport:") !== 0 && next.currentTime !== prev.currentTime) {
          this._time = next.currentTime || 0;
        }
      });
    }

    get governor() {
      return this._governor;
    }

    /** Exact playback position (the store's currentTime may lag by up to 100 ms while playing). */
    get currentTime() {
      return this._time;
    }

    play() {
      const state = this._store.getState();
      if (!state.activeChart || state.isPlaying) {
        return;
      }
      const duration = state.activeChart.duration_sec || 1;
      let startTime = this._time;
      const loopSec = this._store.getLoopSection();
      if (loopSec && (startTime < loopSec.start_sec || startTime >= loopSec.end_sec)) {
        startTime = loopSec.start_sec;
      } else if (startTime >= duration - 0.05) {
        startTime = 0;
      }
      this._time = startTime;
      this._lastFrameMs = nowMs();
      this._lastStoreSync = this._lastFrameMs;
      if (this._governor) {
        this._governor.invalidate();
      }
      this._store.setState({ isPlaying: true, currentTime: startTime }, "transport:play");
      this._scheduleFrame();
    }

    pause() {
      if (this._rafId !== null && typeof global.cancelAnimationFrame === "function") {
        global.cancelAnimationFrame(this._rafId);
      }
      this._rafId = null;
      if (this._store.getState().isPlaying) {
        this._store.setState({ isPlaying: false, currentTime: this._time }, "transport:pause");
      }
    }

    togglePlay() {
      if (this._store.getState().isPlaying) {
        this.pause();
      } else {
        this.play();
      }
    }

    stop() {
      this.pause();
      const loopSec = this._store.getLoopSection();
      const target = loopSec ? loopSec.start_sec : 0;
      this._time = target;
      this._store.setState({ currentTime: target }, "transport:stop");
      this._onTick(target);
    }

    seek(timeSec) {
      const chart = this._store.getState().activeChart;
      const maxDur = chart ? chart.duration_sec : 0;
      const clamped = Math.max(0, Math.min(maxDur, timeSec));
      this._time = clamped;
      this._lastFrameMs = nowMs();
      this._store.setState({ currentTime: clamped }, "transport:seek");
      this._onTick(clamped);
    }

    nudge(deltaSec) {
      this.seek(this._time + deltaSec);
    }

    setSpeed(speed) {
      const clamped = Math.max(0.25, Math.min(2.0, Number(speed) || 1.0));
      this._store.setState({ speed: clamped }, "transport:speed");
    }

    toggleSectionLoop(sectionId) {
      const state = this._store.getState();
      if (state.loopSectionId === sectionId) {
        this._store.setState({ loopSectionId: null }, "transport:loop");
        return;
      }
      const chart = state.activeChart;
      const sec = chart && (chart.sections || []).find((s) => s.id === sectionId);
      if (!sec) {
        return;
      }
      this._time = sec.start_sec;
      this._store.setState({ loopSectionId: sectionId, currentTime: sec.start_sec }, "transport:loop");
      this._onTick(sec.start_sec);
    }

    _scheduleFrame() {
      if (typeof global.requestAnimationFrame !== "function") {
        return;
      }
      this._rafId = global.requestAnimationFrame((ts) => this._step(ts));
    }

    _render(timeSec, ts) {
      if (this._governor && !this._governor.shouldRender(ts)) {
        return;
      }
      const t0 = nowMs();
      this._onTick(timeSec);
      if (this._governor) {
        this._governor.reportWork(nowMs() - t0, ts);
      }
    }

    _step(ts) {
      const state = this._store.getState();
      if (!state.isPlaying || !state.activeChart) {
        this._rafId = null;
        return;
      }

      const dtSec = Math.min(0.1, Math.max(0, (ts - this._lastFrameMs) / 1000.0));
      this._lastFrameMs = ts;

      const prevTime = this._time;
      let nextTime = prevTime + dtSec * state.speed;
      const duration = state.activeChart.duration_sec || 1;
      const loopSec = this._store.getLoopSection();

      if (loopSec && nextTime >= loopSec.end_sec) {
        this._onWindowAdvance(prevTime, loopSec.end_sec, state);
        this._time = loopSec.start_sec;
        this._lastStoreSync = ts;
        this._store.setState({ currentTime: this._time }, "transport:tick");
        if (this._governor) {
          this._governor.invalidate();
        }
        this._render(this._time, ts);
        this._scheduleFrame();
        return;
      }

      if (nextTime >= duration) {
        this._onWindowAdvance(prevTime, duration, state);
        this._rafId = null;
        this._time = duration;
        this._store.setState({ currentTime: duration, isPlaying: false }, "transport:end");
        this._onTick(duration);
        return;
      }

      this._onWindowAdvance(prevTime, nextTime, state);
      this._time = nextTime;
      this._render(nextTime, ts);
      if (ts - this._lastStoreSync >= STORE_SYNC_MS) {
        this._lastStoreSync = ts;
        this._store.setState({ currentTime: nextTime }, "transport:tick");
      }
      this._scheduleFrame();
    }
  }

  RSDaw.TransportController = TransportController;
})(typeof window !== "undefined" ? window : globalThis);
