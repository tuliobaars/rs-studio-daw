/* RS Studio DAW — Chord-progression builder panel (live preview via the local progression engine) */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const KEYS = ["C", "C#", "Db", "D", "Eb", "E", "F", "F#", "Gb", "G", "Ab", "A", "Bb", "B"];
  const MODES = [
    ["major", "Major"],
    ["natural_minor", "Minor"],
    ["dorian", "Dorian"],
    ["mixolydian", "Mixolydian"],
    ["lydian", "Lydian"],
    ["phrygian", "Phrygian"],
    ["harmonic_minor", "Harmonic minor"],
    ["locrian", "Locrian"],
  ];
  const CADENCES = ["authentic", "plagal", "half", "deceptive", "none"];
  const FUNCTION_LABELS = {
    tonic: "Tonic",
    predominant: "Pre-dominant",
    dominant: "Dominant",
    applied: "Applied",
    borrowed: "Borrowed",
    chromatic: "Chromatic",
  };

  function esc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function options(list, selected) {
    return list
      .map((item) => {
        const value = Array.isArray(item) ? item[0] : item;
        const label = Array.isArray(item) ? item[1] : item;
        return '<option value="' + esc(value) + '"' + (String(value) === String(selected) ? " selected" : "") + ">" + esc(label) + "</option>";
      })
      .join("");
  }

  class ChordBuilder {
    constructor(container, deps) {
      this.root = container;
      this.api = deps.api;
      this.onInsert = deps.onInsert;
      this.onAudition = deps.onAudition;
      this.onStatus = deps.onStatus || function () {};
      this.presets = [];
      this.tunings = [];
      this.timeSignature = [4, 4];
      this.result = null;
      this.error = null;
      this.busy = false;
      this._seq = 0;
      this._timer = null;
      this.spec = {
        key: "C",
        mode: "major",
        source: "preset",
        preset: "pop",
        text: "I-V-vi-IV",
        length: 8,
        cadence: "authentic",
        sevenths: false,
        seed: 1,
        beats_per_chord: 4,
        pattern: "strum",
        instrument: "guitar",
        tuning: "e_standard",
        include_bass: true,
        chord_timbre: "clean-guitar",
        bass_timbre: "finger-bass",
      };
      this.sounds = { guitar: [], keys: [], bass: [] };
    }

    /** sounds: {guitar: [[id, name]], keys: [...], bass: [...]} — instruments for the new tracks. */
    mount(presets, tunings, sounds) {
      this.sounds = sounds || this.sounds;
      const has = (list, id) => list.some((item) => item[0] === id);
      if (!has(this.sounds.guitar, this.spec.chord_timbre)) {
        this.spec.chord_timbre = this.sounds.guitar.length ? this.sounds.guitar[0][0] : null;
      }
      if (!has(this.sounds.bass, this.spec.bass_timbre)) {
        this.spec.bass_timbre = this.sounds.bass.length ? this.sounds.bass[0][0] : null;
      }
      this.presets = presets || [];
      this.tunings = (tunings || []).filter((t) => t.instrument_type === "guitar");
      if (this.tunings.length === 0) {
        this.tunings = [{ id: "e_standard", name: "E Standard" }];
      }
      this._renderForm();
      this.requestPreview();
    }

    setTimeSignature(ts) {
      if (!ts || (ts[0] === this.timeSignature[0] && ts[1] === this.timeSignature[1])) {
        return;
      }
      this.timeSignature = ts.slice();
      const beatsPerBar = (ts[0] * 4) / ts[1];
      this.spec.beats_per_chord = beatsPerBar;
      const select = this.root.querySelector('[data-field="beats_per_chord"]');
      if (select) {
        select.innerHTML = this._beatOptions();
      }
      this.requestPreview();
    }

    _beatOptions() {
      const bar = (this.timeSignature[0] * 4) / this.timeSignature[1];
      const values = Array.from(new Set([bar / 2, bar, bar * 2].filter((v) => v >= 1))).sort((a, b) => a - b);
      return options(values.map((v) => [v, v + (v === bar ? " beats (1 bar)" : " beats")]), this.spec.beats_per_chord);
    }

    _renderForm() {
      const s = this.spec;
      const presetOptions = this.presets.map((p) => [p.id, p.id.replace(/_/g, " ")]);
      this.root.innerHTML =
        '<div class="cb-row">' +
        '  <label class="cb-field"><span>Key</span><select class="mini-select" data-field="key">' + options(KEYS, s.key) + "</select></label>" +
        '  <label class="cb-field"><span>Mode</span><select class="mini-select" data-field="mode">' + options(MODES, s.mode) + "</select></label>" +
        "</div>" +
        '<div class="seg" role="tablist" aria-label="Progression source">' +
        ["preset", "write", "generate"]
          .map((src) => '<button type="button" class="seg-btn' + (s.source === src ? " active" : "") + '" data-source="' + src + '">' + src[0].toUpperCase() + src.slice(1) + "</button>")
          .join("") +
        "</div>" +
        '<div class="cb-source" data-pane="preset"' + (s.source === "preset" ? "" : " hidden") + ">" +
        '  <select class="mini-select wide" data-field="preset" aria-label="Preset">' + options(presetOptions, s.preset) + "</select>" +
        '  <p class="cb-hint" data-role="preset-desc"></p>' +
        "</div>" +
        '<div class="cb-source" data-pane="write"' + (s.source === "write" ? "" : " hidden") + ">" +
        '  <input class="mini-input wide" data-field="text" spellcheck="false" autocomplete="off" value="' + esc(s.text) + '" aria-label="Progression text">' +
        '  <p class="cb-hint">Roman numerals (<code>ii7-V7-Imaj7</code>, <code>V7/V</code>) or symbols (<code>Am F C G/B</code>); <code>:2</code> sets beats.</p>' +
        "</div>" +
        '<div class="cb-source" data-pane="generate"' + (s.source === "generate" ? "" : " hidden") + ">" +
        '  <div class="cb-row">' +
        '    <label class="cb-field"><span>Chords</span><select class="mini-select" data-field="length">' + options([4, 6, 8, 12, 16], s.length) + "</select></label>" +
        '    <label class="cb-field"><span>Cadence</span><select class="mini-select" data-field="cadence">' + options(CADENCES, s.cadence) + "</select></label>" +
        "  </div>" +
        '  <div class="cb-row">' +
        '    <label class="check"><input type="checkbox" data-field="sevenths"' + (s.sevenths ? " checked" : "") + "> 7th chords</label>" +
        '    <button type="button" class="mini-btn wide-btn" data-action="reroll" title="New random seed">&#9860; Seed <span data-role="seed">' + s.seed + "</span></button>" +
        "  </div>" +
        "</div>" +
        '<div class="cb-chips" data-role="chips" aria-live="polite"></div>' +
        '<div class="cb-row">' +
        '  <label class="cb-field"><span>Pattern</span><select class="mini-select" data-field="pattern">' + options(["strum", "block", "arpeggio"], s.pattern) + "</select></label>" +
        '  <label class="cb-field"><span>Chord length</span><select class="mini-select" data-field="beats_per_chord">' + this._beatOptions() + "</select></label>" +
        "</div>" +
        '<div class="cb-row">' +
        '  <label class="cb-field"><span>Play on</span><select class="mini-select" data-field="instrument">' + options([["guitar", "Guitar"], ["keys", "Keys"]], s.instrument) + "</select></label>" +
        '  <label class="cb-field"><span>Tuning</span><select class="mini-select" data-field="tuning"' + (s.instrument === "guitar" ? "" : " disabled") + ">" + options(this.tunings.map((t) => [t.id, t.name]), s.tuning) + "</select></label>" +
        "</div>" +
        '<div class="cb-row">' +
        '  <label class="cb-field"><span>Chord sound</span><select class="mini-select" data-field="chord_timbre">' + options(this.sounds[s.instrument] || [], s.chord_timbre) + "</select></label>" +
        "</div>" +
        '<div class="cb-row">' +
        '  <label class="check"><input type="checkbox" data-field="include_bass"' + (s.include_bass ? " checked" : "") + "> Bass</label>" +
        '  <label class="cb-field"><span>Bass sound</span><select class="mini-select" data-field="bass_timbre"' + (s.include_bass ? "" : " disabled") + ">" + options(this.sounds.bass || [], s.bass_timbre) + "</select></label>" +
        "</div>" +
        '<button type="button" class="btn btn-accent wide-btn" data-action="insert">+ Add to session</button>';

      this.root.addEventListener("change", (ev) => this._onField(ev));
      this.root.addEventListener("input", (ev) => {
        if (ev.target.getAttribute("data-field") === "text") {
          this._onField(ev);
        }
      });
      this.root.addEventListener("click", (ev) => this._onClick(ev));
      this._syncPresetDesc();
    }

    _syncPresetDesc() {
      const el = this.root.querySelector('[data-role="preset-desc"]');
      const preset = this.presets.find((p) => p.id === this.spec.preset);
      if (el) {
        el.textContent = preset ? preset.progression + " — " + preset.description : "";
      }
    }

    _onField(ev) {
      const field = ev.target.getAttribute("data-field");
      if (!field) {
        return;
      }
      const el = ev.target;
      let value = el.type === "checkbox" ? el.checked : el.value;
      if (field === "length" || field === "beats_per_chord") {
        value = Number(value);
      }
      this.spec[field] = value;
      if (field === "preset") {
        const preset = this.presets.find((p) => p.id === value);
        if (preset) {
          this.spec.mode = preset.mode;
          const modeSel = this.root.querySelector('[data-field="mode"]');
          if (modeSel) {
            modeSel.value = preset.mode;
          }
        }
        this._syncPresetDesc();
      }
      if (field === "instrument") {
        const tuningSel = this.root.querySelector('[data-field="tuning"]');
        if (tuningSel) {
          tuningSel.disabled = value !== "guitar";
        }
        const soundSel = this.root.querySelector('[data-field="chord_timbre"]');
        const list = this.sounds[value] || [];
        this.spec.chord_timbre = list.length ? list[0][0] : null;
        if (soundSel) {
          soundSel.innerHTML = options(list, this.spec.chord_timbre);
        }
      }
      if (field === "include_bass") {
        const bassSel = this.root.querySelector('[data-field="bass_timbre"]');
        if (bassSel) {
          bassSel.disabled = !value;
        }
      }
      if (["pattern", "include_bass", "chord_timbre", "bass_timbre"].indexOf(field) >= 0) {
        return; // render options do not change the chords
      }
      this.requestPreview(field === "text" ? 260 : 60);
    }

    _onClick(ev) {
      const srcBtn = ev.target.closest("[data-source]");
      if (srcBtn) {
        this.spec.source = srcBtn.getAttribute("data-source");
        this.root.querySelectorAll("[data-source]").forEach((b) => b.classList.toggle("active", b === srcBtn));
        this.root.querySelectorAll("[data-pane]").forEach((pane) => {
          pane.hidden = pane.getAttribute("data-pane") !== this.spec.source;
        });
        this.requestPreview(0);
        return;
      }
      const action = ev.target.closest("[data-action]");
      if (action) {
        const name = action.getAttribute("data-action");
        if (name === "reroll") {
          this.spec.seed = 1 + Math.floor(Math.random() * 9999);
          const seedEl = this.root.querySelector('[data-role="seed"]');
          if (seedEl) {
            seedEl.textContent = String(this.spec.seed);
          }
          this.requestPreview(0);
        } else if (name === "insert") {
          this._insert(action);
        }
        return;
      }
      const chip = ev.target.closest("[data-chord-index]");
      if (chip && this.result && this.onAudition) {
        this.onAudition(this.result.progression.chords[Number(chip.getAttribute("data-chord-index"))]);
      }
    }

    /** Body for /api/progression/preview (chord content only). */
    previewSpec() {
      const s = this.spec;
      const body = { key: s.key, mode: s.mode, beats_per_chord: s.beats_per_chord, time_signature: this.timeSignature.slice() };
      if (s.source === "preset") {
        body.preset = s.preset;
      } else if (s.source === "write") {
        body.progression = s.text;
      } else {
        body.length = s.length;
        body.cadence = s.cadence;
        body.sevenths = s.sevenths;
        body.seed = s.seed;
      }
      if (s.instrument === "guitar") {
        body.tuning = s.tuning;
      }
      return body;
    }

    /** Body for POST /api/sessions/<sid>/progression (chords + how to render them). */
    insertSpec() {
      const body = this.previewSpec();
      delete body.time_signature;
      delete body.tuning;
      body.pattern = this.spec.pattern;
      body.instrument = this.spec.instrument;
      body.include_bass = this.spec.include_bass;
      if (this.spec.instrument === "guitar") {
        body.tuning = this.spec.tuning;
      }
      if (this.spec.chord_timbre) {
        body.chord_timbre = this.spec.chord_timbre;
      }
      if (this.spec.include_bass && this.spec.bass_timbre) {
        body.bass_timbre = this.spec.bass_timbre;
      }
      return body;
    }

    requestPreview(delayMs) {
      if (this._timer) {
        global.clearTimeout(this._timer);
      }
      this._timer = global.setTimeout(() => this._preview(), delayMs === undefined ? 60 : delayMs);
    }

    async _preview() {
      const seq = ++this._seq;
      if (this.spec.source === "write" && !String(this.spec.text || "").trim()) {
        this.result = null;
        this.error = "Type a progression, e.g. I-V-vi-IV";
        this._renderChips();
        return;
      }
      try {
        const res = await this.api.previewProgression(this.previewSpec());
        if (seq !== this._seq) {
          return; // a newer preview is in flight
        }
        this.result = res;
        this.error = null;
      } catch (err) {
        if (seq !== this._seq) {
          return;
        }
        this.result = null;
        this.error = err.message;
      }
      this._renderChips();
    }

    _renderChips() {
      const el = this.root.querySelector('[data-role="chips"]');
      if (!el) {
        return;
      }
      if (this.error) {
        el.innerHTML = '<p class="cb-error">' + esc(this.error) + "</p>";
        return;
      }
      if (!this.result) {
        el.innerHTML = "";
        return;
      }
      const prog = this.result.progression;
      const shapes = this.result.shapes || [];
      el.innerHTML =
        prog.chords
          .map(
            (c, i) =>
              '<button type="button" class="chord-chip fn-' + esc(c.function) + '" data-chord-index="' + i + '" title="' +
              esc((FUNCTION_LABELS[c.function] || c.function) + " · click to audition") + '">' +
              '<span class="chip-symbol">' + esc(c.symbol) + "</span>" +
              '<span class="chip-roman">' + esc(c.roman) + "</span>" +
              (shapes[i] ? '<span class="chip-shape">' + esc(shapes[i]) + "</span>" : "") +
              "</button>"
          )
          .join("") +
        '<p class="cb-summary">' + esc(prog.key.name) + " · " + prog.chords.length + " chords · " + prog.total_beats + " beats</p>";
    }

    async _insert(button) {
      if (this.busy || !this.onInsert) {
        return;
      }
      this.busy = true;
      button.disabled = true;
      try {
        await this.onInsert(this.insertSpec());
      } finally {
        this.busy = false;
        button.disabled = false;
      }
    }
  }

  RSDaw.ChordBuilder = ChordBuilder;
})(typeof window !== "undefined" ? window : globalThis);
