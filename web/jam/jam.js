/* RS Studio DAW — Jam room: a library band that follows your tempo and dynamics
 *
 * Pick a style (drums + bass + comping from the preset library), a key and a tempo, then play
 * along on a MIDI keyboard or the computer keys. The band listens: TempoFollower (follower.js)
 * nudges its phase toward your timing and drifts its tempo toward yours within a range you set;
 * EnergyTracker turns how hard and how much you play into band dynamics (levels, thinning out
 * when you play softly, accents when you dig in). Meters show the band tempo, your tempo,
 * early/late timing, energy and the beat. "Save to Studio" turns the band + what you played in the
 * last loop into a Studio session. Everything runs offline on the bundled library samples.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const KEYMAP = {
    KeyA: 0, KeyW: 1, KeyS: 2, KeyE: 3, KeyD: 4, KeyF: 5, KeyT: 6, KeyG: 7, KeyY: 8,
    KeyH: 9, KeyU: 10, KeyJ: 11, KeyK: 12, KeyO: 13, KeyL: 14, KeyP: 15, Semicolon: 16, Quote: 17,
  };  // prettier-ignore
  const RESPONSE = { slow: 3.0, medium: 1.5, fast: 0.6 };
  const ROLE_NAMES = { drums: "Drums", bass: "Bass", comp: "Comping", lead: "Lead" };
  const DEFAULT_INSTRUMENT = "bright-piano";

  function esc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setText(el, text) {
    if (el && el.textContent !== text) {
      el.textContent = text;
    }
  }

  class JamView {
    constructor(root, store, deps) {
      this.root = root;
      this.store = store;
      this.deps = deps || {};
      this.synth = this.deps.synth;
      this.library = this.deps.library || global.RSDawLibrary || { presets: [] };
      this.libraryIndex = new Map(this.library.presets.map((p) => [p.id, p]));
      this.sampler = this.deps.sampler || (this.synth && this.synth.sampler) || new RSDaw.LibrarySampler({ library: this.library });
      this.api = this.deps.api || (RSDaw.StudioApi ? new RSDaw.StudioApi() : null);
      this.midi = this.deps.midi || null;
      this.sustain = RSDaw.SustainFilter ? new RSDaw.SustainFilter() : null;
      this.clock = new RSDaw.LoopClock();
      this.scheduler = new RSDaw.LoopScheduler({ onEvent: (ev, when) => this._playBand(ev, when), lookaheadSec: 0.1 });
      this.follower = new RSDaw.TempoFollower({ bpm: 104, strength: 0.6, rangePct: 8, responseSec: RESPONSE.medium });
      this.energy = new RSDaw.EnergyTracker();
      this.settings = {
        style: RSDaw.JamStyles.STYLES[0].id,
        key: RSDaw.JamStyles.STYLES[0].key,
        bpm: RSDaw.JamStyles.STYLES[0].bpm,
        strength: 0.6,
        rangePct: 8,
        response: "medium",
        dynamics: true,
        instrument: DEFAULT_INSTRUMENT,
        octave: 4,
        velocity: 100,
        click: false,
      };
      this.running = false;
      this.mounted = false;
      this.visible = false;
      this.band = null; // {events, loopBeats, shift}
      this.levels = RSDaw.bandLevels(0.35);
      this.performance = []; // your notes: {pitch, velocity, start, end} in absolute band beats
      this._voices = new Map();
      this._heldKeys = new Map();
      this._timer = null;
      this._raf = null;
      this._lastTick = null;
      this._lastUi = 0;
      this._lastBus = 0;
      if (this.midi) {
        this.midi.subscribe((ev) => this._onMidi(ev));
      }
    }

    get style() {
      return RSDaw.JamStyles.STYLES.find((s) => s.id === this.settings.style) || RSDaw.JamStyles.STYLES[0];
    }

    // -- lifecycle ---------------------------------------------------------------------------
    show() {
      this.visible = true;
      if (!this.mounted) {
        this._mount();
      }
      this._renderControls();
      this._renderMeters(true);
    }

    hide() {
      this.visible = false;
      this.stop();
      this._releaseAll();
    }

    _status(text) {
      this.store.setState({ statusText: text }, "jam:status");
    }

    // -- markup ------------------------------------------------------------------------------
    _mount() {
      this.mounted = true;
      const S = RSDaw.JamStyles;
      const styles = S.STYLES.map((s) => '<button type="button" class="jam-style" data-style="' + s.id + '">' + esc(s.name) + "<small>" + s.bpm + " bpm · " + esc(s.key) + "</small></button>").join("");
      const keys = S.KEYS.map((k) => '<option value="' + k + '">' + k + "</option>").join("");
      const instruments = this._instrumentOptions();
      this.root.innerHTML =
        '<div class="jam-layout">' +
        '  <section class="jam-panel jam-setup" aria-label="Jam setup">' +
        '    <h2>Jam room</h2><p class="jam-lede">A library band plays with you and follows your tempo and dynamics. Play on a MIDI keyboard or the computer keys (A – \'; Z/X octave).</p>' +
        '    <h3>Style</h3><div class="jam-styles" data-ref="styles">' + styles + "</div>" +
        '    <div class="jam-row"><label class="st-field">Key <select class="mini-select" data-ref="key" aria-label="Key">' + keys + "</select></label>" +
        '      <label class="st-field">Tempo <input class="mini-input num" type="number" min="50" max="200" step="1" data-ref="bpm" aria-label="Tempo (BPM)"></label>' +
        '      <label class="check"><input type="checkbox" data-ref="click"> Click</label></div>' +
        "    <h3>Band follows you</h3>" +
        '    <label class="jam-slider">Follow strength <input type="range" min="0" max="100" step="5" data-ref="strength" aria-label="Follow strength"><output data-ref="strengthOut"></output></label>' +
        '    <div class="jam-row"><label class="st-field">Tempo range <select class="mini-select" data-ref="range" aria-label="Tempo range">' +
        [3, 5, 8, 12, 20].map((r) => '<option value="' + r + '">±' + r + "%</option>").join("") + "</select></label>" +
        '      <label class="st-field">Response <select class="mini-select" data-ref="response" aria-label="Response speed"><option value="slow">Slow</option><option value="medium">Medium</option><option value="fast">Fast</option></select></label></div>' +
        '    <label class="check"><input type="checkbox" data-ref="dynamics"> Band follows your dynamics (how hard and how much you play)</label>' +
        "    <h3>You</h3>" +
        '    <div class="jam-row"><label class="st-field">Instrument <select class="mini-select" data-ref="instrument" aria-label="Your instrument">' + instruments + "</select></label>" +
        '      <button type="button" class="mini-btn" data-action="midi" title="Use a MIDI keyboard (Web MIDI, hot-plug)">MIDI: off</button></div>' +
        '    <div class="jam-actions"><button type="button" class="round-btn play jam-go" data-action="start" aria-label="Start the band">&#9654;</button>' +
        '      <button type="button" class="mini-btn accent" data-action="save" title="Make a Studio session from the band and the last loop you played">Save jam to Studio</button></div>' +
        "  </section>" +
        '  <section class="jam-panel jam-stage" aria-label="Jam meters">' +
        '    <div class="jam-big"><div class="jam-meter"><span>Band tempo</span><b data-ref="bandBpm">--</b><small>BPM</small></div>' +
        '      <div class="jam-meter"><span>Your tempo</span><b data-ref="youBpm">--</b><small data-ref="youConf">play a few notes</small></div>' +
        '      <div class="jam-meter"><span>Timing</span><b data-ref="timing">--</b><small data-ref="timingWord">early / late</small></div></div>' +
        '    <div class="jam-timing" aria-hidden="true"><span>early</span><div class="jam-track"><i data-ref="needle"></i><em></em></div><span>late</span></div>' +
        '    <div class="jam-beats" data-ref="beats" aria-label="Beat"></div>' +
        '    <div class="jam-energy"><span>Energy</span><div class="jam-bar"><i data-ref="energy"></i></div><output data-ref="energyOut">--</output></div>' +
        '    <div class="jam-parts" data-ref="parts"></div>' +
        '    <p class="jam-hint" data-ref="hint">Press ▶ to start the band, then play along.</p>' +
        "  </section>" +
        "</div>";
      this.refs = {};
      this.root.querySelectorAll("[data-ref]").forEach((el) => {
        this.refs[el.getAttribute("data-ref")] = el;
      });
      this.root.addEventListener("click", (ev) => this._onClick(ev));
      this.root.addEventListener("change", (ev) => this._onChange(ev));
      this.root.addEventListener("input", (ev) => this._onInput(ev));
      if (global.document) {
        global.document.addEventListener("keydown", (ev) => this._onKeyDown(ev));
        global.document.addEventListener("keyup", (ev) => this._onKeyUp(ev));
      }
      this._applyStyle(false);
    }

    _instrumentOptions() {
      const groups = new Map();
      this.library.presets
        .filter((p) => p.engine === "sampler" && p.family !== "Drums")
        .forEach((p) => {
          if (!groups.has(p.family)) {
            groups.set(p.family, []);
          }
          groups.get(p.family).push(p);
        });
      let html = "";
      groups.forEach((list, family) => {
        html += '<optgroup label="' + esc(family) + '">' + list.map((p) => '<option value="' + esc(p.id) + '">' + esc(p.name) + "</option>").join("") + "</optgroup>";
      });
      return html || '<option value="plucked_clean">Clean guitar (synth)</option>';
    }

    // -- settings -----------------------------------------------------------------------------
    _applyStyle(keepTempo) {
      const style = this.style;
      if (!keepTempo) {
        this.settings.bpm = style.bpm;
        this.settings.key = style.key;
      }
      this.band = RSDaw.JamStyles.bandEvents(style, this.settings.key, this.library);
      this.follower.setBase(this.settings.bpm);
      this.follower.configure({ swing: RSDaw.JamStyles.styleSwing(style, this.library) });
      const events = this.band.events.map((e) => Object.assign({}, e));
      this.scheduler.setEvents(events);
      this.scheduler.setClick(this.settings.click, this.band.loopBeats, 4, 1);
      this.clock.configure(this.settings.bpm, this.band.loopBeats);
      if (this.running) {
        this.scheduler.reset(this.clock);
        this._preload();
        this._syncBuses(true);
      }
      this._renderParts();
    }

    _configureFollower() {
      this.follower.configure({ strength: this.settings.strength, rangePct: this.settings.rangePct, responseSec: RESPONSE[this.settings.response] });
    }

    _preload() {
      const ctx = this.synth ? this.synth.ensureContext() : null;
      if (!ctx) {
        return Promise.resolve();
      }
      const ids = new Set(this.style.parts.map((p) => p.instrument || (this.libraryIndex.get(p.riff) || { pattern: {} }).pattern.preset));
      ids.add(this.settings.instrument);
      return Promise.all(Array.from(ids).filter((id) => id && this.sampler.has(id)).map((id) => this.sampler.load(ctx, id).catch(() => null)));
    }

    _patch(id) {
      const preset = this.libraryIndex.get(id);
      return preset ? { id: id, engine: "library", library_id: id, name: preset.name } : { id: id, builtin: true, engine: "builtin" };
    }

    // -- transport ----------------------------------------------------------------------------
    async start() {
      if (this.running || !this.synth) {
        return;
      }
      const ctx = this.synth.ensureContext();
      if (!ctx) {
        this._status("Web Audio is not available in this browser.");
        return;
      }
      this._setHint("Loading the band…");
      await this._preload();
      this.clock.setTimeSource(() => ctx.currentTime);
      this.follower.setBase(this.settings.bpm);
      this._configureFollower();
      this.energy.reset();
      this.performance = [];
      this.clock.configure(this.settings.bpm, this.band.loopBeats);
      this.clock.start(0);
      this.scheduler.reset(this.clock);
      this.running = true;
      this._lastTick = ctx.currentTime;
      this._syncBuses(true);
      this._timer = global.setInterval(() => this._tick(), 25);
      if (typeof global.requestAnimationFrame === "function") {
        this._raf = global.requestAnimationFrame(() => this._frame());
      }
      this._setHint("Play along — the band follows your tempo and dynamics.");
      this._status("Jam: " + this.style.name + " in " + this.settings.key + " at " + this.settings.bpm + " BPM.");
      this._renderControls();
    }

    stop() {
      if (!this.running) {
        return;
      }
      this.running = false;
      if (this._timer) {
        global.clearInterval(this._timer);
        this._timer = null;
      }
      if (this._raf && typeof global.cancelAnimationFrame === "function") {
        global.cancelAnimationFrame(this._raf);
      }
      this._raf = null;
      this.clock.stop();
      if (this.synth && this.synth.setBus) {
        this.style.parts.forEach((p, i) => this.synth.setBus("jam-p" + i, { gain: 0 })); // silence what is already scheduled
      }
      this._setHint("Stopped. Press ▶ to jam again" + (this.performance.length ? " or save it to the Studio." : "."));
      this._renderControls();
    }

    toggle() {
      if (this.running) {
        this.stop();
      } else {
        this.start();
      }
    }

    /** Scheduler + follower step (every 25 ms, independent of drawing). */
    _tick() {
      if (!this.running) {
        return;
      }
      const now = this.clock.now();
      const dt = Math.max(0, Math.min(0.25, now - (this._lastTick === null ? now : this._lastTick)));
      this._lastTick = now;
      this.follower.idle(now, 4);
      const res = this.follower.update(dt);
      if (Math.abs(res.bpm - this.clock.bpm) > 1e-4) {
        this.clock.configure(res.bpm, this.band.loopBeats);
      }
      if (res.nudge) {
        this.clock.nudge(res.nudge);
      }
      const energy = this.energy.update(now);
      this.levels = RSDaw.bandLevels(this.settings.dynamics ? energy : 0.55);
      if (now - this._lastBus > 0.1) {
        this._lastBus = now;
        this._syncBuses(false);
      }
      this.scheduler.tick(this.clock);
    }

    _frame() {
      this._raf = null;
      if (!this.running || !this.visible) {
        return;
      }
      this._renderMeters(false);
      this._raf = global.requestAnimationFrame(() => this._frame());
    }

    _syncBuses(immediate) {
      if (!this.synth || !this.synth.bus) {
        return;
      }
      const TS = RSDaw.TrackSound;
      this.style.parts.forEach((part, i) => {
        const instrument = part.instrument || (this.libraryIndex.get(part.riff) || { pattern: {} }).pattern.preset;
        const preset = this.libraryIndex.get(instrument);
        const fx = TS ? TS.busFx({}, { engine: "library" }, preset) : { chorus: 0, reverb: 0 };
        const settings = { gain: this.running ? (part.gain || 0.8) * (this.levels[part.role] || 0.7) : 0, pan: part.pan || 0 };
        if (immediate) {
          settings.chorus = fx.chorus;
          settings.reverb = fx.reverb;
        }
        this.synth.bus("jam-p" + i, settings);
      });
      this.synth.bus("jam-you", immediate ? { gain: 0.95, pan: 0, reverb: 0.12, chorus: 0 } : { gain: 0.95 });
    }

    _playBand(ev, when) {
      if (ev.click) {
        this.synth.triggerMetronome(ev.downbeat, when);
        return;
      }
      const lv = this.levels;
      if (lv.thin && !ev.core && (ev.role === "drums" || ev.role === "comp")) {
        return; // playing softly: the band leaves space
      }
      let vel = ev.velocity * lv.velocityScale;
      if (lv.full && ev.drums && ev.core) {
        vel *= 1.08;
      }
      const durSec = (ev.durBeats * 60) / this.clock.bpm;
      this.synth.playPatch(this._patch(ev.instrument), ev.pitch, durSec, Math.max(1, Math.min(127, Math.round(vel))), { when: when, bus: "jam-p" + ev.part });
    }

    // -- your notes ---------------------------------------------------------------------------
    noteOn(pitch, velocity) {
      if (!this.synth) {
        return;
      }
      const ctx = this.synth.ensureContext();
      const vel = velocity || this.settings.velocity;
      const prev = this._voices.get(pitch);
      if (prev && prev.release) {
        prev.release();
      }
      if (this.sampler.has(this.settings.instrument) && !this.sampler.isReady(this.settings.instrument)) {
        this.sampler.load(ctx, this.settings.instrument).catch(() => null);
      }
      this.synth.bus("jam-you", { gain: 0.95 });
      this._voices.set(pitch, this.synth.playPatch(this._patch(this.settings.instrument), pitch, 0.5, vel, { bus: "jam-you", hold: true }));
      if (this.running) {
        const t = ctx.currentTime;
        const beat = this.clock.absoluteBeats(t);
        this.follower.onset(t, beat);
        this.energy.onset(t, vel);
        this.performance.push({ pitch: pitch, velocity: vel, start: beat, end: null });
        if (this.performance.length > 4000) {
          this.performance.splice(0, 1000);
        }
      }
    }

    noteOff(pitch) {
      const v = this._voices.get(pitch);
      this._voices.delete(pitch);
      if (v && v.release) {
        v.release();
      }
      if (this.running) {
        const beat = this.clock.absoluteBeats();
        for (let i = this.performance.length - 1; i >= 0; i -= 1) {
          const n = this.performance[i];
          if (n.pitch === pitch && n.end === null) {
            n.end = beat;
            break;
          }
        }
      }
    }

    _releaseAll() {
      Array.from(this._voices.keys()).forEach((p) => this.noteOff(p));
      if (this.sustain) {
        this.sustain.reset();
      }
    }

    _onMidi(ev) {
      if (ev.type === "status") {
        const btn = this.root && this.root.querySelector('[data-action="midi"]');
        setText(btn, "MIDI: " + this.midi.label());
        return;
      }
      if (!this.visible || this.store.getState().route !== "jam") {
        return;
      }
      const out = this.sustain ? this.sustain.feed(ev) : [ev];
      out.forEach((e) => {
        if (e.type === "noteon") {
          this.noteOn(e.pitch, e.velocity);
        } else if (e.type === "noteoff") {
          this.noteOff(e.pitch);
        } else if (e.type === "allnotesoff") {
          this._releaseAll();
        }
      });
    }

    _isTyping(ev) {
      const tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      return tag === "input" || tag === "select" || tag === "textarea";
    }

    _onKeyDown(ev) {
      if (!this.visible || this.store.getState().route !== "jam" || this._isTyping(ev) || ev.ctrlKey || ev.metaKey || ev.altKey) {
        return;
      }
      if (ev.code === "Space") {
        ev.preventDefault();
        this.toggle();
      } else if ((ev.code === "KeyZ" || ev.code === "KeyX") && !ev.repeat) {
        this.settings.octave = Math.max(1, Math.min(7, this.settings.octave + (ev.code === "KeyX" ? 1 : -1)));
        this._setHint("Computer keys: octave " + this.settings.octave + " (A = " + RSDaw.TimbreDsp.midiName((this.settings.octave + 1) * 12) + ").");
      } else if (Object.prototype.hasOwnProperty.call(KEYMAP, ev.code) && !ev.repeat) {
        ev.preventDefault();
        const pitch = Math.min(127, (this.settings.octave + 1) * 12 + KEYMAP[ev.code]);
        this._heldKeys.set(ev.code, pitch);
        this.noteOn(pitch, this.settings.velocity);
      }
    }

    _onKeyUp(ev) {
      const pitch = this._heldKeys.get(ev.code);
      if (pitch !== undefined) {
        this._heldKeys.delete(ev.code);
        this.noteOff(pitch);
      }
    }

    // -- save ---------------------------------------------------------------------------------
    /** Your notes from the last full loop, as [pitch, start, duration, velocity] in loop beats. */
    lastLoopNotes() {
      const L = this.band.loopBeats;
      const now = this.clock.absoluteBeats();
      return this.performance
        .filter((n) => n.start >= now - L && n.start <= now)
        .map((n) => {
          const pos = ((n.start % L) + L) % L;
          const dur = Math.max(0.05, Math.min(L, (n.end === null ? now : n.end) - n.start));
          return [n.pitch, Math.round(pos * 1000) / 1000, Math.round(dur * 1000) / 1000, n.velocity];
        });
    }

    async saveToStudio() {
      if (!this.api) {
        return null;
      }
      const style = this.style;
      const bpm = Math.round(this.running ? this.clock.bpm : this.follower.bpm);
      const notes = this.lastLoopNotes();
      const bars = Math.max(1, Math.round(this.band.loopBeats / 4));
      try {
        await this.api.health();
      } catch (err) {
        this._setHint("Saving needs the local server (python3 -m rs_daw quickstart).");
        return null;
      }
      this._setHint("Saving the jam…");
      try {
        let session = (await this.api.createSession({ title: "Jam — " + style.name + " in " + this.settings.key, bpm: bpm, loop_bars: bars })).session;
        const shift = this.band.shift;
        for (const part of style.parts) {
          const riff = this.libraryIndex.get(part.riff);
          const drums = riff && riff.pattern && riff.pattern.drums;
          const body = { loop_id: part.riff, transpose: drums ? 0 : (part.transpose || 0) + shift, name: ROLE_NAMES[part.role] || part.role, gain: part.gain || 0.8, pan: part.pan || 0 };
          if (part.instrument) {
            body.instrument = part.instrument;
          }
          session = (await this.api.mutate(session, "POST", "/loops", body)).session;
        }
        if (notes.length) {
          const added = await this.api.addTrack(session, { timbre: this.settings.instrument, name: "You" });
          session = added.session;
          session = (await this.api.record(session, added.track_id, { notes: notes, units: "beats", take_name: "Jam" })).session;
        }
        this.stop();
        this._setHint("Saved as '" + session.title + "' — opening the Studio.");
        if (this.deps.openSessionInStudio) {
          await this.deps.openSessionInStudio(session.id);
        }
        return session;
      } catch (err) {
        this._setHint("Could not save the jam: " + err.message);
        return null;
      }
    }

    // -- events -------------------------------------------------------------------------------
    _onClick(ev) {
      const style = ev.target.closest("[data-style]");
      if (style) {
        this.settings.style = style.getAttribute("data-style");
        this._applyStyle(false);
        this._renderControls();
        return;
      }
      const btn = ev.target.closest("[data-action]");
      if (!btn) {
        return;
      }
      const action = btn.getAttribute("data-action");
      if (action === "start") {
        this.toggle();
      } else if (action === "midi" && this.midi) {
        if (this.midi.enabled) {
          this.midi.disable();
        } else {
          this.midi.enable();
        }
      } else if (action === "save") {
        this.saveToStudio();
      }
    }

    _onInput(ev) {
      const el = ev.target;
      if (el === this.refs.strength) {
        this.settings.strength = Number(el.value) / 100;
        this._configureFollower();
        setText(this.refs.strengthOut, Math.round(this.settings.strength * 100) + "%");
      }
    }

    _onChange(ev) {
      const el = ev.target;
      const r = this.refs;
      if (el === r.key) {
        this.settings.key = el.value;
        this._applyStyle(true);
      } else if (el === r.bpm) {
        const bpm = Math.max(50, Math.min(200, Math.round(Number(el.value) || this.settings.bpm)));
        this.settings.bpm = bpm;
        this.follower.setBase(bpm);
        this._configureFollower();
        this.clock.configure(bpm, this.band.loopBeats);
      } else if (el === r.range) {
        this.settings.rangePct = Number(el.value);
        this._configureFollower();
      } else if (el === r.response) {
        this.settings.response = el.value;
        this._configureFollower();
      } else if (el === r.dynamics) {
        this.settings.dynamics = el.checked;
      } else if (el === r.click) {
        this.settings.click = el.checked;
        this.scheduler.setClick(this.settings.click, this.band.loopBeats, 4, 1);
      } else if (el === r.instrument) {
        this.settings.instrument = el.value;
        this._preload();
      }
      this._renderControls();
    }

    // -- render -------------------------------------------------------------------------------
    _setHint(text) {
      setText(this.refs && this.refs.hint, text);
    }

    _renderControls() {
      if (!this.mounted) {
        return;
      }
      const r = this.refs;
      const s = this.settings;
      this.root.querySelectorAll("[data-style]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-style") === s.style));
      r.key.value = s.key;
      if (global.document && global.document.activeElement !== r.bpm) {
        r.bpm.value = String(s.bpm);
      }
      r.strength.value = String(Math.round(s.strength * 100));
      setText(r.strengthOut, Math.round(s.strength * 100) + "%");
      r.range.value = String(s.rangePct);
      r.response.value = s.response;
      r.dynamics.checked = s.dynamics;
      r.click.checked = s.click;
      if (this.libraryIndex.has(s.instrument)) {
        r.instrument.value = s.instrument;
      }
      const go = this.root.querySelector('[data-action="start"]');
      go.classList.toggle("active", this.running);
      go.innerHTML = this.running ? "&#9632;" : "&#9654;";
      go.setAttribute("aria-label", this.running ? "Stop the band" : "Start the band");
      setText(this.root.querySelector('[data-action="midi"]'), "MIDI: " + (this.midi ? this.midi.label() : "n/a"));
      this._renderParts();
    }

    _renderParts() {
      if (!this.mounted) {
        return;
      }
      const html = this.style.parts
        .map((part, i) => {
          const riff = this.libraryIndex.get(part.riff);
          const instrument = this.libraryIndex.get(part.instrument || (riff && riff.pattern ? riff.pattern.preset : ""));
          return (
            '<div class="jam-part" data-part="' + i + '"><span class="jam-role">' + esc(ROLE_NAMES[part.role] || part.role) + "</span>" +
            '<span class="jam-inst">' + esc(riff ? riff.name : part.riff) + " · " + esc(instrument ? instrument.name : "?") + "</span>" +
            '<div class="jam-bar small"><i data-level="' + i + '"></i></div></div>'
          );
        })
        .join("");
      if (this.refs.parts.innerHTML !== html) {
        this.refs.parts.innerHTML = html;
      }
      const beats = 4;
      if (this.refs.beats.childElementCount !== beats) {
        let dots = "";
        for (let b = 0; b < beats; b += 1) {
          dots += '<i class="jam-dot' + (b === 0 ? " down" : "") + '"></i>';
        }
        this.refs.beats.innerHTML = dots;
      }
    }

    /** Meter values (also used by tests): band/you tempo, timing, energy, beat. */
    meters() {
      const f = this.follower;
      const pos = this.running ? this.clock.position() : 0;
      return {
        running: this.running,
        bandBpm: this.running ? this.clock.bpm : this.settings.bpm,
        userBpm: f.userBpm,
        confidence: f.confidence,
        errorMs: f.lastErrorMs,
        energy: this.energy.energy,
        beat: Math.floor(pos % 4),
        bar: Math.floor(pos / 4) + 1,
        levels: this.levels,
        notes: this.performance.length,
      };
    }

    _renderMeters(force) {
      if (!this.mounted || !this.visible) {
        return;
      }
      const now = global.performance ? global.performance.now() : Date.now();
      if (!force && now - this._lastUi < 60) {
        return;
      }
      this._lastUi = now;
      const m = this.meters();
      const r = this.refs;
      setText(r.bandBpm, m.bandBpm.toFixed(1));
      setText(r.youBpm, m.userBpm ? m.userBpm.toFixed(1) : "--");
      setText(r.youConf, m.userBpm ? "confidence " + Math.round(m.confidence * 100) + "%" : "play a few notes");
      if (m.errorMs === null || m.errorMs === undefined) {
        setText(r.timing, "--");
        setText(r.timingWord, "early / late");
        r.needle.style.left = "50%";
      } else {
        const ms = Math.round(m.errorMs);
        setText(r.timing, (ms > 0 ? "+" : "") + ms + " ms");
        setText(r.timingWord, Math.abs(ms) < 12 ? "in the pocket" : ms > 0 ? "late" : "early");
        r.needle.style.left = Math.max(2, Math.min(98, 50 + (ms / 80) * 48)) + "%";
      }
      r.energy.style.transform = "scaleX(" + Math.max(0.02, Math.min(1, m.energy)).toFixed(3) + ")";
      setText(r.energyOut, Math.round(m.energy * 100) + "%");
      const dots = r.beats.children;
      for (let i = 0; i < dots.length; i += 1) {
        dots[i].classList.toggle("on", this.running && i === m.beat);
      }
      this.style.parts.forEach((part, i) => {
        const el = this.root.querySelector('[data-level="' + i + '"]');
        if (el) {
          const lv = this.synth && this.synth.meter ? Math.min(1, this.synth.meter("jam-p" + i) * 2.2) : 0;
          el.style.transform = "scaleX(" + lv.toFixed(3) + ")";
        }
      });
    }
  }

  RSDaw.JamView = JamView;
})(typeof window !== "undefined" ? window : globalThis);
