/* RS Studio DAW — Library browser: instruments, riffs & loops, and the chord builder */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const FAMILY_COLORS = {
    Keyboards: "#38bdf8", Mallets: "#2dd4bf", Guitars: "#f97316", Bass: "#5b8def", Strings: "#e5484d",
    Brass: "#f5c542", Woodwinds: "#84cc16", Synths: "#a855f7", Voices: "#ec4899", World: "#fb923c",
    Drums: "#22c55e", "From songs": "#c084fc", "Riffs & Loops": "#94a3b8", Custom: "#facc15",
  };  // prettier-ignore
  const CUSTOM_FAMILY = "Custom";
  const LOOP_COLORS = {
    "Drum Beats": "#22c55e", "Bass Riffs": "#5b8def", "Guitar Licks": "#f97316",
    "Piano Patterns": "#38bdf8", "Synth Arps": "#a855f7", "Melodic Loops": "#2dd4bf",
  };  // prettier-ignore

  function esc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function matches(preset, needle) {
    if (!needle) {
      return true;
    }
    const hay = [preset.name, preset.family, preset.instrument, preset.category, (preset.tags || []).join(" "), preset.description]
      .join(" ")
      .toLowerCase();
    return needle
      .split(/\s+/)
      .filter(Boolean)
      .every((word) => hay.indexOf(word) >= 0);
  }

  class LibraryBrowser {
    constructor(root, deps) {
      this.root = root;
      this.deps = deps;
      const library = deps.library || { presets: [] };
      this.instruments = library.presets.filter((p) => p.engine === "sampler");
      this.loops = library.presets.filter((p) => p.engine === "pattern");
      this.byId = new Map(library.presets.map((p) => [p.id, p]));
      this.tab = "instruments";
      this.family = "all";
      this.loopKind = "all";
      this.query = "";
      this.transpose = 0;
      this.highlight = null;
      this.playing = null;
      this.selectedTrack = null;
      this.custom = []; // user-made timbres (rs_daw custom patches) shown as the "Custom" family
      this.customById = new Map();
    }

    /** Custom timbres from /api/timbres (source "custom") -> rows in the "Custom" family. */
    setCustom(patches) {
      this.custom = (patches || [])
        .filter((p) => p.source === "custom")
        .map((p) => ({
          id: p.id,
          name: p.name,
          family: CUSTOM_FAMILY,
          instrument: p.engine === "sample" ? "Sampled" : p.engine === "waveform" ? "Synth" : p.engine,
          category: p.family,
          tags: [p.engine, p.family],
          description: p.description || "",
          engine: "custom",
          patch: p,
        }));
      this.customById = new Map(this.custom.map((p) => [p.id, p]));
      if (this.refs && this.tab === "instruments") {
        this.renderChips();
        this.renderList();
      }
    }

    mount() {
      const transposeOptions = [];
      for (let t = -6; t <= 6; t += 1) {
        transposeOptions.push('<option value="' + t + '"' + (t === 0 ? " selected" : "") + ">" + (t === 0 ? "as written" : (t > 0 ? "+" : "") + t + " st") + "</option>");
      }
      this.root.innerHTML =
        '<div class="lib-tabs" role="tablist" aria-label="Library">' +
        '  <button type="button" role="tab" class="lib-tab" data-tab="instruments">Instruments <span>' + this.instruments.length + "</span></button>" +
        '  <button type="button" role="tab" class="lib-tab" data-tab="loops">Loops <span>' + this.loops.length + "</span></button>" +
        '  <button type="button" role="tab" class="lib-tab" data-tab="chords">Chords</button>' +
        "</div>" +
        '<div class="lib-pane" data-pane="list">' +
        '  <input class="mini-input wide lib-search" type="search" placeholder="Search…" aria-label="Search the library" data-role="search">' +
        '  <div class="lib-loopbar" data-role="loopbar"><label class="st-field">Key <select class="mini-select" data-role="transpose" aria-label="Transpose melodic loops">' + transposeOptions.join("") + "</select></label>" +
        '  <span class="lib-hint">Loops play at the session tempo</span></div>' +
        '  <div class="lib-chips" data-role="chips"></div>' +
        '  <div class="lib-custombar" data-role="custombar"><button type="button" class="mini-btn" data-global="import" title="Import a recording (WAV, MP3, M4A…) or build a synth sound">&#65291; Import sound…</button>' +
        '  <span class="lib-hint">Your sounds appear under “Custom”</span></div>' +
        '  <div class="lib-context" data-role="context"></div>' +
        '  <div class="lib-list" data-role="list" role="list"></div>' +
        "</div>" +
        '<div class="lib-pane lib-chords" data-pane="chords" hidden></div>';
      this.refs = {};
      this.root.querySelectorAll("[data-role]").forEach((el) => {
        this.refs[el.getAttribute("data-role")] = el;
      });
      this.chordsRoot = this.root.querySelector('[data-pane="chords"]');
      this.root.addEventListener("click", (ev) => this._click(ev));
      this.refs.search.addEventListener("input", () => {
        this.query = this.refs.search.value.trim().toLowerCase();
        this.renderList();
      });
      this.refs.transpose.addEventListener("change", () => {
        this.transpose = Number(this.refs.transpose.value) || 0;
      });
      this.setTab("instruments");
    }

    setTab(tab) {
      this.tab = tab;
      this.root.querySelectorAll("[data-tab]").forEach((b) => {
        const on = b.getAttribute("data-tab") === tab;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", String(on));
      });
      this.root.querySelector('[data-pane="list"]').hidden = tab === "chords";
      this.chordsRoot.hidden = tab !== "chords";
      if (tab !== "chords") {
        this.refs.loopbar.hidden = tab !== "loops";
        this.refs.custombar.hidden = tab !== "instruments";
        this.renderChips();
        this.renderList();
      }
    }

    setSelectedTrack(track) {
      this.selectedTrack = track || null;
      const el = this.refs && this.refs.context;
      if (el) {
        el.textContent = track ? "⇄ replaces the instrument of “" + track.name + "”" : "Select a track to swap its instrument";
      }
    }

    /** Show an instrument in the list (used when clicking a track's instrument name). */
    reveal(presetId) {
      const preset = this.byId.get(presetId) || this.customById.get(presetId);
      if (!preset) {
        return false;
      }
      this.highlight = presetId;
      this.query = "";
      if (this.refs.search) {
        this.refs.search.value = "";
      }
      if (preset.engine === "sampler" || preset.engine === "custom") {
        this.family = preset.family;
        this.setTab("instruments");
      }
      const row = this.root.querySelector('[data-id="' + presetId + '"]');
      if (row && row.scrollIntoView) {
        row.scrollIntoView({ block: "center" });
      }
      return true;
    }

    renderChips() {
      const isLoops = this.tab === "loops";
      const items = isLoops ? this.loops : this.instruments.concat(this.custom);
      const key = isLoops ? "instrument" : "family";
      const counts = new Map();
      if (!isLoops) {
        counts.set(CUSTOM_FAMILY, 0); // always offered, so imports are easy to find
      }
      items.forEach((p) => counts.set(p[key], (counts.get(p[key]) || 0) + 1));
      const active = isLoops ? this.loopKind : this.family;
      const chip = (value, label, count) =>
        '<button type="button" class="lib-chip' + (active === value ? " active" : "") + '" data-chip="' + esc(value) + '">' +
        esc(label) + " <span>" + count + "</span></button>";
      this.refs.chips.innerHTML =
        chip("all", "All", items.length) + Array.from(counts.entries()).map((entry) => chip(entry[0], entry[0], entry[1])).join("");
    }

    renderList() {
      const isLoops = this.tab === "loops";
      const filter = isLoops ? this.loopKind : this.family;
      const key = isLoops ? "instrument" : "family";
      const pool = isLoops ? this.loops : this.custom.concat(this.instruments);
      const items = pool.filter((p) => (filter === "all" || p[key] === filter) && matches(p, this.query));
      if (items.length === 0) {
        this.refs.list.innerHTML =
          filter === CUSTOM_FAMILY && !this.query
            ? '<p class="lib-empty">No custom sounds yet — press “Import sound…” to turn a recording into an instrument.</p>'
            : '<p class="lib-empty">Nothing matches “' + esc(this.query) + "”.</p>";
        return;
      }
      this.refs.list.innerHTML = items.map((p) => (isLoops ? this._loopRow(p) : p.engine === "custom" ? this._customRow(p) : this._instrumentRow(p))).join("");
      this._syncPlaying();
    }

    _instrumentRow(p) {
      const sub = [p.instrument || p.category, (p.tags || []).slice(0, 2).join(", ")].filter(Boolean).join(" · ");
      const song = p.song
        ? '<span class="lib-badge" title="Cut from the recording “' + esc(p.song.song) + "” by " + esc(p.song.artist) + '">recording</span>'
        : "";
      return (
        '<div class="lib-row' + (p.id === this.highlight ? " highlight" : "") + '" role="listitem" data-id="' + esc(p.id) + '" style="--fam:' + (FAMILY_COLORS[p.family] || "#94a3b8") + '" title="' + esc(p.description) + '">' +
        '<button type="button" class="lib-play" data-act="audition" aria-label="Audition ' + esc(p.name) + '">&#9654;</button>' +
        '<div class="lib-main"><span class="lib-name">' + esc(p.name) + song + '</span><span class="lib-sub">' + esc(sub) + "</span></div>" +
        '<button type="button" class="lib-icon" data-act="use" title="Use on the selected track" aria-label="Use ' + esc(p.name) + ' on the selected track">&#8644;</button>' +
        '<button type="button" class="lib-icon" data-act="add" title="Add as a new track" aria-label="Add ' + esc(p.name) + ' as a new track">+</button>' +
        "</div>"
      );
    }

    _customRow(p) {
      const sub = [p.instrument, p.category === "custom" ? "keys/other" : p.category, p.description].filter(Boolean).join(" · ");
      return (
        '<div class="lib-row custom' + (p.id === this.highlight ? " highlight" : "") + '" role="listitem" data-id="' + esc(p.id) + '" data-custom="1" style="--fam:' + FAMILY_COLORS[CUSTOM_FAMILY] + '" title="' + esc(p.description) + '">' +
        '<button type="button" class="lib-play" data-act="audition" aria-label="Audition ' + esc(p.name) + '">&#9654;</button>' +
        '<div class="lib-main"><span class="lib-name">' + esc(p.name) + '<span class="lib-badge">custom</span></span><span class="lib-sub">' + esc(sub) + "</span></div>" +
        '<button type="button" class="lib-icon" data-act="edit" title="Edit this sound" aria-label="Edit ' + esc(p.name) + '">&#9998;</button>' +
        '<button type="button" class="lib-icon" data-act="use" title="Use on the selected track" aria-label="Use ' + esc(p.name) + ' on the selected track">&#8644;</button>' +
        '<button type="button" class="lib-icon" data-act="add" title="Add as a new track" aria-label="Add ' + esc(p.name) + ' as a new track">+</button>' +
        "</div>"
      );
    }

    _loopRow(p) {
      const pat = p.pattern;
      const instrument = this.byId.get(pat.preset);
      const keyName = pat.drums ? "drums" : NOTE_NAMES[pat.root % 12];
      const sub = [instrument ? instrument.name : pat.preset, pat.bpm + " bpm", pat.bars + (pat.bars === 1 ? " bar" : " bars"), keyName, pat.swing ? "swing" : ""]
        .filter(Boolean)
        .join(" · ");
      return (
        '<div class="lib-row" role="listitem" data-id="' + esc(p.id) + '" style="--fam:' + (LOOP_COLORS[p.instrument] || "#94a3b8") + '" title="' + esc(p.description) + '">' +
        '<button type="button" class="lib-play" data-act="preview" aria-label="Preview ' + esc(p.name) + '">&#9654;</button>' +
        '<div class="lib-main"><span class="lib-name">' + esc(p.name) + '</span><span class="lib-sub">' + esc(sub) + "</span></div>" +
        '<button type="button" class="lib-icon" data-act="add-loop" title="Add to the session as a new track" aria-label="Add ' + esc(p.name) + ' to the session">+</button>' +
        "</div>"
      );
    }

    _syncPlaying() {
      this.root.querySelectorAll(".lib-row").forEach((row) => {
        const on = row.getAttribute("data-id") === this.playing;
        row.classList.toggle("playing", on);
        const btn = row.querySelector(".lib-play");
        if (btn) {
          btn.innerHTML = on ? "&#9632;" : "&#9654;";
        }
      });
    }

    setPlaying(id) {
      this.playing = id;
      this._syncPlaying();
    }

    _click(ev) {
      const tab = ev.target.closest("[data-tab]");
      if (tab) {
        this.setTab(tab.getAttribute("data-tab"));
        return;
      }
      const chip = ev.target.closest("[data-chip]");
      if (chip) {
        if (this.tab === "loops") {
          this.loopKind = chip.getAttribute("data-chip");
        } else {
          this.family = chip.getAttribute("data-chip");
        }
        this.renderChips();
        this.renderList();
        return;
      }
      const global_ = ev.target.closest("[data-global]");
      if (global_ && global_.getAttribute("data-global") === "import" && this.deps.onImport) {
        this.deps.onImport();
        return;
      }
      const btn = ev.target.closest("[data-act]");
      const row = ev.target.closest("[data-id]");
      if (!btn || !row) {
        return;
      }
      const act = btn.getAttribute("data-act");
      const d = this.deps;
      if (row.getAttribute("data-custom")) {
        const item = this.customById.get(row.getAttribute("data-id"));
        if (!item) {
          return;
        }
        if (act === "audition" && d.onAuditionCustom) {
          d.onAuditionCustom(item.patch);
        } else if (act === "edit" && d.onEditCustom) {
          d.onEditCustom(item.patch);
        } else if (act === "use") {
          d.onUseInstrument(item);
        } else if (act === "add") {
          d.onAddInstrument(item);
        }
        return;
      }
      const preset = this.byId.get(row.getAttribute("data-id"));
      if (act === "audition") {
        d.onAudition(preset);
      } else if (act === "preview") {
        d.onPreviewLoop(preset, this.playing === preset.id ? null : this.transpose);
      } else if (act === "use") {
        d.onUseInstrument(preset);
      } else if (act === "add") {
        d.onAddInstrument(preset);
      } else if (act === "add-loop") {
        d.onAddLoop(preset, preset.pattern.drums ? 0 : this.transpose);
      }
    }
  }

  RSDaw.LibraryBrowser = LibraryBrowser;
  RSDaw.LIBRARY_FAMILY_COLORS = FAMILY_COLORS;
  RSDaw.libraryMatches = matches;
})(typeof window !== "undefined" ? window : globalThis);
