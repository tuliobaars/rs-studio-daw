/* RS Studio DAW — Reactive Client State Store (vanilla JS, zero dependencies) */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const ROUTES = ["home", "highway", "studio", "jam"];
  const FRAME_MODE_KEY = "rsdaw.frameRateMode";

  function loadFrameRateMode() {
    try {
      const saved = global.localStorage && global.localStorage.getItem(FRAME_MODE_KEY);
      return saved === "30" || saved === "60" ? saved : "auto";
    } catch (err) {
      return "auto";
    }
  }

  /** UI state of the Studio DAW route (the session document itself comes from the local API). */
  function createStudioState() {
    return {
      available: null, // null = not checked yet, false = no local server (standalone offline mode)
      sessions: [],
      demos: [],
      session: null,
      timbres: [],
      chart: null,
      selectedTrackId: null,
      highwayTrackId: null,
      groove: { active: false, grid: "1/16", swing: 0.5, strength: 1.0, scope: "track" },
      recordMode: "overdub",
      quantizeOnRecord: false,
      metronome: true,
      velocity: 100,
      octave: 4,
      isPlaying: false,
      isRecording: false,
      midiStatus: "off",
      busy: false,
      error: null,
    };
  }

  function createInitialState() {
    return {
      route: "home",
      catalog: [],
      tunings: [],
      instruments: [],
      activeChart: null,
      activeArrangementIndex: 0,
      isPlaying: false,
      currentTime: 0,
      speed: 1.0,
      lookaheadSec: 2.4,
      loopSectionId: null,
      audioEnabled: true,
      metronomeEnabled: false,
      showNoteNames: false,
      searchQuery: "",
      tuningFilter: "all",
      statusText: "Ready.",
      dataSource: "offline",
      demos: [],
      frameRateMode: loadFrameRateMode(),
      studio: createStudioState(),
    };
  }

  class StudioStore {
    constructor(initial) {
      this._state = Object.assign(createInitialState(), initial || {});
      this._listeners = new Set();
    }

    getState() {
      return this._state;
    }

    subscribe(listener) {
      this._listeners.add(listener);
      return () => {
        this._listeners.delete(listener);
      };
    }

    setState(patch, reason) {
      const prev = this._state;
      const next = Object.assign({}, prev, patch);
      this._state = next;
      this._listeners.forEach((fn) => {
        try {
          fn(next, prev, reason || "update");
        } catch (err) {
          if (global.console && typeof global.console.error === "function") {
            global.console.error("StudioStore listener error:", err);
          }
        }
      });
    }

    /** Shallow-merge a patch into the Studio slice (reason defaults to "studio:update"). */
    updateStudio(patch, reason) {
      const studio = Object.assign({}, this._state.studio, patch);
      this.setState({ studio: studio }, reason || "studio:update");
    }

    getStudioTrack(trackId) {
      const session = this._state.studio && this._state.studio.session;
      if (!session || !trackId) {
        return null;
      }
      return session.tracks.find((t) => t.id === trackId) || null;
    }

    getSelectedStudioTrack() {
      const studio = this._state.studio;
      return studio ? this.getStudioTrack(studio.selectedTrackId) : null;
    }

    getActiveArrangement() {
      const chart = this._state.activeChart;
      if (!chart || !Array.isArray(chart.arrangements) || chart.arrangements.length === 0) {
        return null;
      }
      const idx = Math.max(
        0,
        Math.min(this._state.activeArrangementIndex, chart.arrangements.length - 1)
      );
      return chart.arrangements[idx];
    }

    getLoopSection() {
      const chart = this._state.activeChart;
      const loopId = this._state.loopSectionId;
      if (!chart || !loopId || !Array.isArray(chart.sections)) {
        return null;
      }
      return chart.sections.find((sec) => sec.id === loopId) || null;
    }

    getCurrentSection(timeSec) {
      const chart = this._state.activeChart;
      if (!chart || !Array.isArray(chart.sections) || chart.sections.length === 0) {
        return null;
      }
      const t = typeof timeSec === "number" ? timeSec : this._state.currentTime;
      for (let i = 0; i < chart.sections.length; i += 1) {
        const sec = chart.sections[i];
        if (t >= sec.start_sec - 0.02 && t < sec.end_sec) {
          return sec;
        }
      }
      return chart.sections[chart.sections.length - 1];
    }

    getFilteredCatalog() {
      const q = (this._state.searchQuery || "").trim().toLowerCase();
      const tuningFilter = this._state.tuningFilter || "all";
      return (this._state.catalog || []).filter((song) => {
        if (tuningFilter !== "all") {
          const matchesPrimary = song.primary_tuning_id === tuningFilter;
          const matchesArr = (song.arrangements || []).some(
            (arr) => arr.tuning_id === tuningFilter
          );
          if (!matchesPrimary && !matchesArr) {
            return false;
          }
        }
        if (!q) {
          return true;
        }
        const hay = [song.title, song.artist, song.description, song.primary_tuning_id]
          .join(" ")
          .toLowerCase();
        return hay.includes(q);
      });
    }
  }

  RSDaw.StudioStore = StudioStore;
  RSDaw.createInitialState = createInitialState;
  RSDaw.createStudioState = createStudioState;
  RSDaw.ROUTES = ROUTES;
  RSDaw.FRAME_MODE_KEY = FRAME_MODE_KEY;
})(typeof window !== "undefined" ? window : globalThis);
