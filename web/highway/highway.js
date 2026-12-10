/* RS Studio DAW — Interactive 3D-Perspective HTML5 Canvas Note Highway Renderer */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const DEFAULT_LANE_COLORS = [
    "#e5484d",
    "#f5c542",
    "#3b82f6",
    "#f97316",
    "#22c55e",
    "#a855f7",
  ];

  function formatTime(sec) {
    const safe = Math.max(0, Number(sec) || 0);
    const mins = Math.floor(safe / 60);
    const rem = safe - mins * 60;
    const whole = Math.floor(rem);
    const tenths = Math.floor((rem - whole) * 10);
    return mins + ":" + String(whole).padStart(2, "0") + "." + tenths;
  }

  function setText(el, text) {
    if (el && el.textContent !== text) {
      el.textContent = text;
    }
  }

  class HighwayView {
    constructor(container, store, transport, synth) {
      this._container = container;
      this._store = store;
      this._transport = transport;
      this._synth = synth;
      this._canvas = null;
      this._renderer = null;
      this._refs = {};
      this._mountedChartId = null;
      this._mountedArrIndex = -1;
      this._resizeObserver = null;
      const gov = transport && transport.governor;
      if (gov) {
        gov.onChange(() => this._syncFps());
      }
    }

    render() {
      const state = this._store.getState();
      const chart = state.activeChart;
      const arr = this._store.getActiveArrangement();

      if (!chart || !arr) {
        this._container.innerHTML =
          '<div class="studio-card"><h2>No Song Loaded</h2>' +
          '<p class="card-desc">Choose a synthetic fixture from the Song Library, open a Studio session, or load a local .chart.json file.</p></div>';
        this._teardown();
        return;
      }

      if (this._mountedChartId !== chart.id || this._mountedArrIndex !== state.activeArrangementIndex || !this._canvas) {
        this._mountMarkup(chart, arr, state);
        this._mountedChartId = chart.id;
        this._mountedArrIndex = state.activeArrangementIndex;
        this._mountedChart = chart;
      } else if (this._mountedChart !== chart && this._renderer) {
        // Same song, new note data (e.g. live groove edits synced from the Studio): swap data only.
        this._renderer.setData({ notes: arr.notes || [], beats: chart.beats || [], tuning: arr.tuning });
        this._mountedChart = chart;
      }

      this._syncControls(chart, arr, state);
      this.drawFrame(this._transport ? this._transport.currentTime : state.currentTime);
    }

    _teardown() {
      if (this._resizeObserver) {
        this._resizeObserver.disconnect();
        this._resizeObserver = null;
      }
      this._canvas = null;
      this._renderer = null;
      this._refs = {};
      this._mountedChartId = null;
    }

    _mountMarkup(chart, arr, state) {
      this._teardown();
      const arrOptions = chart.arrangements
        .map(
          (item, idx) =>
            '<option value="' + idx + '"' + (idx === state.activeArrangementIndex ? " selected" : "") + ">" +
            item.name + " (" + item.tuning.name + ")" +
            "</option>"
        )
        .join("");

      const speedOptions = [0.5, 0.75, 1.0, 1.25]
        .map(
          (spd) =>
            '<option value="' + spd + '"' + (Math.abs(spd - state.speed) < 0.01 ? " selected" : "") + ">" +
            Math.round(spd * 100) + "% Speed</option>"
        )
        .join("");

      const fpsMode = state.frameRateMode || "auto";
      const fpsOptions = [["auto", "Auto fps"], ["60", "60 fps"], ["30", "30 fps"]]
        .map((o) => '<option value="' + o[0] + '"' + (o[0] === fpsMode ? " selected" : "") + ">" + o[1] + "</option>")
        .join("");

      const colors = arr.tuning.lane_colors || DEFAULT_LANE_COLORS;
      const legendHtml = (arr.tuning.open_notes || [])
        .map((noteName, idx) => {
          const strNum = arr.tuning.string_count - idx;
          return (
            '<span class="string-chip" style="border-left-color:' + (colors[idx] || "#38bdf8") + '">' +
            "Str " + strNum + " &middot; " + noteName +
            "</span>"
          );
        })
        .join("");

      const sectionsHtml = (chart.sections || [])
        .map(
          (sec) =>
            '<button class="section-pill" data-section-id="' + sec.id + '" type="button" ' +
            'title="Click to jump; double-click to toggle section loop">' +
            sec.name + " (M" + sec.start_measure + ")" +
            "</button>"
        )
        .join("");

      this._container.innerHTML =
        '<div class="highway-layout">' +
        '  <div class="highway-toolbar">' +
        '    <div class="highway-song-meta">' +
        '      <h2>' + chart.title + " &mdash; " + arr.name + "</h2>" +
        '      <div class="meta-row">' +
        '        <span>' + chart.artist + "</span>" +
        '        <span>&middot; ' + Math.round(chart.bpm * 10) / 10 + " BPM</span>" +
        '        <span>&middot; ' + arr.tuning.name + "</span>" +
        '        <span>&middot; ' + arr.note_count + " notes</span>" +
        '        <span>&middot; ' + arr.difficulty.tier + " (" + arr.difficulty.score + ")</span>" +
        "      </div>" +
        "    </div>" +
        '    <div class="highway-controls">' +
        '      <select id="hw-arr-select" class="input-control" aria-label="Arrangement">' + arrOptions + "</select>" +
        '      <select id="hw-speed-select" class="input-control" aria-label="Playback speed">' + speedOptions + "</select>" +
        '      <select id="hw-fps-select" class="input-control" aria-label="Frame rate">' + fpsOptions + "</select>" +
        '      <span id="hw-fps" class="fps-badge" title="Measured highway frame rate">-- fps</span>' +
        '      <button id="hw-audio-btn" class="btn btn-sm" type="button">Synth: On</button>' +
        '      <button id="hw-metro-btn" class="btn btn-sm" type="button">Click: Off</button>' +
        '      <button id="hw-labels-btn" class="btn btn-sm" type="button">Labels: Fret</button>' +
        "    </div>" +
        "  </div>" +
        '  <div class="canvas-frame">' +
        '    <canvas id="highway-canvas"></canvas>' +
        '    <div class="highway-hud">' +
        '      <div id="hud-section" class="hud-box">Section: --</div>' +
        '      <div id="hud-chord" class="hud-box hud-chord">--</div>' +
        '      <div id="hud-measure" class="hud-box">Measure 1 &middot; Beat 1</div>' +
        "    </div>" +
        "  </div>" +
        '  <div class="timeline-panel">' +
        '    <div class="transport-row">' +
        '      <button id="hw-play-btn" class="btn btn-primary" type="button">Play</button>' +
        '      <button id="hw-stop-btn" class="btn" type="button">Rewind</button>' +
        '      <div class="scrubber-wrap">' +
        '        <input id="hw-scrubber" class="scrubber" type="range" min="0" max="' + chart.duration_sec + '" step="0.02" value="' + state.currentTime + '">' +
        '        <span id="hw-time" class="time-readout">0:00.0 / ' + formatTime(chart.duration_sec) + "</span>" +
        "      </div>" +
        "    </div>" +
        '    <div id="hw-sections" class="section-bar">' + sectionsHtml + "</div>" +
        '    <div class="lane-legend">' + legendHtml + "</div>" +
        "  </div>" +
        "</div>";

      const q = (sel) => this._container.querySelector(sel);
      this._refs = {
        playBtn: q("#hw-play-btn"),
        scrubber: q("#hw-scrubber"),
        time: q("#hw-time"),
        audioBtn: q("#hw-audio-btn"),
        metroBtn: q("#hw-metro-btn"),
        labelsBtn: q("#hw-labels-btn"),
        fps: q("#hw-fps"),
        hudSection: q("#hud-section"),
        hudChord: q("#hud-chord"),
        hudMeasure: q("#hud-measure"),
        pills: Array.prototype.slice.call(this._container.querySelectorAll(".section-pill")),
      };
      this._canvas = q("#highway-canvas");
      if (this._canvas && RSDaw.HighwayRenderer) {
        this._renderer = new RSDaw.HighwayRenderer(this._canvas, {
          governor: this._transport ? this._transport.governor : null,
          lookaheadSec: state.lookaheadSec || 2.4,
        });
        this._renderer.setData({ notes: arr.notes || [], beats: chart.beats || [], tuning: arr.tuning });
        this._renderer.resize();
        if (typeof global.ResizeObserver === "function") {
          this._resizeObserver = new global.ResizeObserver(() => {
            if (this._renderer && this._renderer.resize()) {
              this.drawFrame(this._transport ? this._transport.currentTime : 0);
            }
          });
          this._resizeObserver.observe(this._canvas);
        }
      }
      this._bindEvents(chart);
      this._syncFps();
    }

    _syncFps() {
      const gov = this._transport && this._transport.governor;
      if (!gov || !this._refs.fps) {
        return;
      }
      const st = gov.stats();
      const playing = this._store.getState().isPlaying;
      setText(this._refs.fps, (playing && st.fps ? st.fps : st.targetFps) + " fps" + (st.mode === "auto" ? " · auto" : ""));
    }

    _bindEvents(chart) {
      const playBtn = this._container.querySelector("#hw-play-btn");
      const stopBtn = this._container.querySelector("#hw-stop-btn");
      const scrubber = this._container.querySelector("#hw-scrubber");
      const arrSelect = this._container.querySelector("#hw-arr-select");
      const speedSelect = this._container.querySelector("#hw-speed-select");
      const audioBtn = this._container.querySelector("#hw-audio-btn");
      const metroBtn = this._container.querySelector("#hw-metro-btn");
      const labelsBtn = this._container.querySelector("#hw-labels-btn");
      const sectionsBar = this._container.querySelector("#hw-sections");
      const fpsSelect = this._container.querySelector("#hw-fps-select");
      if (fpsSelect) {
        fpsSelect.addEventListener("change", (ev) => {
          this._store.setState({ frameRateMode: ev.target.value }, "highway:fps");
        });
      }

      if (playBtn) {
        playBtn.addEventListener("click", () => {
          if (this._synth) {
            this._synth.ensureContext();
          }
          this._transport.togglePlay();
        });
      }
      if (stopBtn) {
        stopBtn.addEventListener("click", () => this._transport.stop());
      }
      if (scrubber) {
        scrubber.addEventListener("input", (ev) => {
          this._transport.seek(Number(ev.target.value));
        });
      }
      if (arrSelect) {
        arrSelect.addEventListener("change", (ev) => {
          this._store.setState({ activeArrangementIndex: Number(ev.target.value) }, "highway:arr");
        });
      }
      if (speedSelect) {
        speedSelect.addEventListener("change", (ev) => {
          this._transport.setSpeed(Number(ev.target.value));
        });
      }
      if (audioBtn) {
        audioBtn.addEventListener("click", () => {
          const cur = this._store.getState().audioEnabled;
          this._store.setState({ audioEnabled: !cur }, "highway:audio");
        });
      }
      if (metroBtn) {
        metroBtn.addEventListener("click", () => {
          const cur = this._store.getState().metronomeEnabled;
          this._store.setState({ metronomeEnabled: !cur }, "highway:metro");
        });
      }
      if (labelsBtn) {
        labelsBtn.addEventListener("click", () => {
          const cur = this._store.getState().showNoteNames;
          this._store.setState({ showNoteNames: !cur }, "highway:labels");
        });
      }
      if (sectionsBar) {
        sectionsBar.addEventListener("click", (ev) => {
          const btn = ev.target.closest("[data-section-id]");
          if (!btn) {
            return;
          }
          const secId = btn.getAttribute("data-section-id");
          const sec = (chart.sections || []).find((s) => s.id === secId);
          if (sec) {
            this._transport.seek(sec.start_sec);
          }
        });
        sectionsBar.addEventListener("dblclick", (ev) => {
          const btn = ev.target.closest("[data-section-id]");
          if (!btn) {
            return;
          }
          this._transport.toggleSectionLoop(btn.getAttribute("data-section-id"));
        });
      }
    }

    _syncControls(chart, arr, state) {
      const r = this._refs;
      const t = this._transport ? this._transport.currentTime : state.currentTime;
      setText(r.playBtn, state.isPlaying ? "Pause" : "Play");
      if (r.scrubber && global.document && global.document.activeElement !== r.scrubber) {
        r.scrubber.value = String(t);
      }
      setText(r.time, formatTime(t) + " / " + formatTime(chart.duration_sec));
      setText(r.audioBtn, "Synth: " + (state.audioEnabled ? "On" : "Off"));
      setText(r.metroBtn, "Click: " + (state.metronomeEnabled ? "On" : "Off"));
      setText(r.labelsBtn, "Labels: " + (state.showNoteNames ? "Pitch" : "Fret"));

      const activeSec = this._store.getCurrentSection(t);
      const loopTag = state.loopSectionId && activeSec && state.loopSectionId === activeSec.id ? " [LOOP]" : "";
      setText(r.hudSection, "Section: " + (activeSec ? activeSec.name + loopTag : "--"));
      const activeBeat = this._findBeat(chart.beats || [], t);
      if (activeBeat) {
        setText(r.hudMeasure, "Measure " + activeBeat.measure + " · Beat " + activeBeat.beat_in_measure);
      }
      setText(r.hudChord, this._findNearestChord(arr.notes || [], t) || "--");

      (r.pills || []).forEach((pill) => {
        const id = pill.getAttribute("data-section-id");
        pill.classList.toggle("current", Boolean(activeSec && activeSec.id === id));
        pill.classList.toggle("looping", state.loopSectionId === id);
      });
      this._syncFps();
    }

    _findBeat(beats, timeSec) {
      if (beats.length === 0) {
        return null;
      }
      const idx = RSDaw.highwayLowerBound ? RSDaw.highwayLowerBound(beats, "time_sec", timeSec + 0.02 + 1e-9) - 1 : 0;
      return beats[Math.max(0, idx)];
    }

    _findNearestChord(notes, timeSec) {
      const start = RSDaw.highwayLowerBound ? RSDaw.highwayLowerBound(notes, "time_sec", timeSec - 0.45) : 0;
      for (let i = start; i < notes.length && notes[i].time_sec <= timeSec + 0.45; i += 1) {
        if (notes[i].chord_name) {
          return notes[i].chord_name;
        }
      }
      return null;
    }

    /** Project normalized highway depth z in [0 (hit line), 1 (horizon)] (kept for API compatibility). */
    projectDepth(z, geom) {
      const clamped = Math.max(-0.08, Math.min(1.05, z));
      const p = 1.0 - Math.pow(Math.max(0, clamped), 0.72);
      const halfW = geom.topHalfW + p * (geom.bottomHalfW - geom.topHalfW);
      return { y: geom.horizonY + p * (geom.hitY - geom.horizonY), halfW: halfW, scale: halfW / geom.bottomHalfW };
    }

    drawFrame(currentTime) {
      if (!this._renderer) {
        return;
      }
      const state = this._store.getState();
      this._renderer.draw(currentTime, { showNoteNames: state.showNoteNames, lookaheadSec: state.lookaheadSec });
    }
  }

  RSDaw.HighwayView = HighwayView;
  RSDaw.formatTime = formatTime;
})(typeof window !== "undefined" ? window : globalThis);
