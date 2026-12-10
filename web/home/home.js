/* RS Studio DAW — Home View: Synthetic Fixture Browser, Tuning & Instrument Cards */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function tierBadgeClass(tier) {
    const key = String(tier || "beginner").toLowerCase();
    if (key === "master") return "badge badge-master";
    if (key === "advanced") return "badge badge-advanced";
    if (key === "intermediate") return "badge badge-intermediate";
    return "badge badge-beginner";
  }

  class HomeView {
    constructor(container, store, actions) {
      this._container = container;
      this._store = store;
      this._actions = actions;
    }

    render() {
      const state = this._store.getState();
      const filteredSongs = this._store.getFilteredCatalog();
      const tunings = state.tunings || [];
      const instruments = state.instruments || [];

      const tuningOptions =
        '<option value="all"' + (state.tuningFilter === "all" ? " selected" : "") + ">All Tunings</option>" +
        tunings
          .map(
            (t) =>
              '<option value="' + escapeHtml(t.id) + '"' +
              (state.tuningFilter === t.id ? " selected" : "") +
              ">" + escapeHtml(t.name) + "</option>"
          )
          .join("");

      const songsHtml =
        filteredSongs.length > 0
          ? filteredSongs.map((song) => this._renderSongCard(song)).join("")
          : '<div class="studio-card"><p class="card-desc">No fixtures match your current search/tuning filter.</p></div>';

      const tuningsHtml = tunings.map((t) => this._renderTuningCard(t)).join("");
      const instrumentsHtml = instruments.map((inst) => this._renderInstrumentCard(inst)).join("");

      const demos = state.demos || [];
      const library = global.RSDawLibrary ? global.RSDawLibrary.presets : [];
      const instrumentCount = library.filter((p) => p.engine === "sampler").length;
      const loopCount = library.filter((p) => p.engine === "pattern").length;
      const demosHtml = demos.length
        ? '<section class="home-section">' +
          '  <div class="section-header">' +
          "    <div>" +
          "      <h2>Demo songs</h2>" +
          "      <p>Multi-track loops built from the library's riffs (" + instrumentCount + " instruments, " + loopCount + " loops). Open one in the Studio to play, remix, record over and export it.</p>" +
          "    </div>" +
          "  </div>" +
          '  <div class="card-grid">' + demos.map((d) => this._renderDemoCard(d)).join("") + "</div>" +
          "</section>"
        : "";

      this._container.innerHTML =
        demosHtml +
        '<section class="home-section">' +
        '  <div class="section-header">' +
        '    <div>' +
        '      <h2>Synthetic Song Fixtures</h2>' +
        '      <p>Deterministic offline MIDI &amp; fretboard charts — click any arrangement to launch the 3D highway.</p>' +
        '    </div>' +
        '    <div class="home-filters">' +
        '      <input id="home-search" class="input-control" type="search" placeholder="Filter songs..." value="' + escapeHtml(state.searchQuery) + '">' +
        '      <select id="home-tuning-filter" class="input-control" aria-label="Filter by tuning">' + tuningOptions + "</select>" +
        '    </div>' +
        '  </div>' +
        '  <div class="card-grid">' + songsHtml + "</div>" +
        "</section>" +
        '<section class="home-section">' +
        '  <div class="section-header">' +
        '    <div>' +
        '      <h2>Supported Tunings</h2>' +
        '      <p>Click any open string chip to audition its pitch offline via Web Audio.</p>' +
        '    </div>' +
        '  </div>' +
        '  <div class="card-grid">' + tuningsHtml + "</div>" +
        "</section>" +
        '<section class="home-section">' +
        '  <div class="section-header">' +
        '    <div>' +
        '      <h2>Instrument &amp; Synth Profiles</h2>' +
        '      <p>Pure-Python PCM &amp; offline Web Audio voices mapped to General MIDI programs.</p>' +
        '    </div>' +
        '  </div>' +
        '  <div class="card-grid">' + instrumentsHtml + "</div>" +
        "</section>";

      this._bindEvents();
    }

    _renderSongCard(song) {
      const arrangements = (song.arrangements || [])
        .map(
          (arr, idx) =>
            '<button class="arrangement-btn" data-song-id="' + escapeHtml(song.id) + '" data-arr-index="' + idx + '" type="button">' +
            '  <span><strong>' + escapeHtml(arr.name) + "</strong> &middot; " + escapeHtml(arr.tuning_name) + "</span>" +
            '  <span class="' + tierBadgeClass(arr.difficulty && arr.difficulty.tier) + '">' +
            escapeHtml((arr.difficulty && arr.difficulty.tier) || "Ready") + " (" + arr.note_count + ")" +
            "  </span>" +
            "</button>"
        )
        .join("");

      const ts = Array.isArray(song.time_signature) ? song.time_signature.join("/") : "4/4";
      return (
        '<article class="studio-card">' +
        '  <div class="card-top">' +
        '    <div>' +
        '      <h3 class="card-title">' + escapeHtml(song.title) + "</h3>" +
        '      <div class="card-subtitle">' + escapeHtml(song.artist) + "</div>" +
        '    </div>' +
        '    <span class="' + tierBadgeClass(song.difficulty_tier) + '">' + escapeHtml(song.difficulty_tier || "Studio") + "</span>" +
        '  </div>' +
        '  <p class="card-desc">' + escapeHtml(song.description) + "</p>" +
        '  <div class="meta-row">' +
        '    <span>' + escapeHtml(Math.round(Number(song.bpm) * 10) / 10) + " BPM</span>" +
        '    <span>&middot; ' + escapeHtml(ts) + "</span>" +
        '    <span>&middot; ' + Number(song.duration_sec || 0).toFixed(1) + "s</span>" +
        '  </div>' +
        '  <div class="arrangement-list">' + arrangements + "</div>" +
        "</article>"
      );
    }

    _renderDemoCard(demo) {
      const parts = (demo.parts || [])
        .map((part) => "<li><strong>" + escapeHtml(part.name) + "</strong> &middot; " + escapeHtml(part.instrument_name) + "</li>")
        .join("");
      return (
        '<article class="studio-card demo-card">' +
        '  <div class="card-top">' +
        "    <div>" +
        '      <h3 class="card-title">' + escapeHtml(demo.title) + "</h3>" +
        '      <div class="card-subtitle">' + escapeHtml(demo.genre) + "</div>" +
        "    </div>" +
        '    <span class="badge">' + escapeHtml(demo.key) + "</span>" +
        "  </div>" +
        '  <p class="card-desc">' + escapeHtml(demo.description) + "</p>" +
        '  <div class="meta-row"><span>' + escapeHtml(demo.bpm) + " BPM</span><span>&middot; " + escapeHtml(demo.bars) + " bars</span><span>&middot; " + (demo.parts || []).length + " tracks</span></div>" +
        '  <ul class="demo-parts">' + parts + "</ul>" +
        '  <button class="btn btn-primary demo-open" type="button" data-demo-id="' + escapeHtml(demo.id) + '">Open in Studio</button>' +
        "</article>"
      );
    }

    _renderTuningCard(tuning) {
      const colors = tuning.lane_colors || [];
      const openNotes = tuning.open_notes || [];
      const openPitches = tuning.open_pitches || [];
      const chips = openNotes
        .map((noteName, idx) => {
          const pitch = openPitches[idx] || 40;
          const color = colors[idx] || "#38bdf8";
          return (
            '<button class="string-chip" type="button" data-preview-pitch="' + pitch + '" ' +
            'data-preview-preset="' + (tuning.instrument_type === "bass" ? "bass_finger" : "plucked_clean") + '" ' +
            'style="border-left-color:' + color + '; color: var(--text-primary); border-top:0; border-right:0; border-bottom:0; cursor:pointer;" ' +
            'title="Audition ' + escapeHtml(noteName) + '">' +
            escapeHtml(noteName) +
            "</button>"
          );
        })
        .join("");

      return (
        '<article class="studio-card">' +
        '  <div class="card-top">' +
        '    <h3 class="card-title">' + escapeHtml(tuning.name) + "</h3>" +
        '    <span class="badge">' + escapeHtml(tuning.string_count) + "-str " + escapeHtml(tuning.instrument_type) + "</span>" +
        '  </div>' +
        '  <p class="card-desc">' + escapeHtml(tuning.description) + "</p>" +
        '  <div class="string-strip">' + chips + "</div>" +
        "</article>"
      );
    }

    _renderInstrumentCard(inst) {
      return (
        '<article class="studio-card">' +
        '  <div class="card-top">' +
        '    <h3 class="card-title">' + escapeHtml(inst.name) + "</h3>" +
        '    <span class="badge">' + escapeHtml(inst.family) + "</span>" +
        '  </div>' +
        '  <p class="card-desc">' + escapeHtml(inst.description) + "</p>" +
        '  <div class="meta-row">' +
        '    <span>GM #' + escapeHtml(inst.gm_program) + "</span>" +
        '    <span>&middot; Preset: ' + escapeHtml(inst.synth_preset) + "</span>" +
        '  </div>' +
        "</article>"
      );
    }

    _bindEvents() {
      const searchInput = this._container.querySelector("#home-search");
      const tuningSelect = this._container.querySelector("#home-tuning-filter");

      if (searchInput) {
        searchInput.addEventListener("input", (ev) => {
          this._store.setState({ searchQuery: ev.target.value }, "home:filter");
        });
      }
      if (tuningSelect) {
        tuningSelect.addEventListener("change", (ev) => {
          this._store.setState({ tuningFilter: ev.target.value }, "home:filter");
        });
      }

      this._container.querySelectorAll("[data-demo-id]").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (this._actions && typeof this._actions.openDemo === "function") {
            this._actions.openDemo(btn.getAttribute("data-demo-id"));
          }
        });
      });

      this._container.querySelectorAll(".arrangement-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const songId = btn.getAttribute("data-song-id");
          const arrIndex = Number(btn.getAttribute("data-arr-index") || 0);
          if (this._actions && typeof this._actions.openSong === "function") {
            this._actions.openSong(songId, arrIndex);
          }
        });
      });

      this._container.querySelectorAll("[data-preview-pitch]").forEach((chip) => {
        chip.addEventListener("click", () => {
          const pitch = Number(chip.getAttribute("data-preview-pitch"));
          const preset = chip.getAttribute("data-preview-preset") || "plucked_clean";
          if (this._actions && typeof this._actions.previewPitch === "function") {
            this._actions.previewPitch(pitch, preset);
          }
        });
      });
    }
  }

  RSDaw.HomeView = HomeView;
})(typeof window !== "undefined" ? window : globalThis);
