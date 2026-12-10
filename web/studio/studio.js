/* RS Studio DAW — Studio DAW view: library browser, multi-track loop recorder, mixer
 *
 * Data flow: the session document lives on the local server (rs_daw.session). Every edit goes
 * through one serialized mutation queue (so expected_revision is always current) and the returned
 * session replaces the one in the store. Playback, recording, live groove previews, the mixer and
 * the (optional) chart preview are computed client-side from that document. Instruments from the
 * RockShiny preset library play their real samples through per-track mixer buses.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const TRACK_COLORS = [
    "#5b8def", "#f97316", "#22c55e", "#a855f7", "#f5c542", "#ec4899", "#14b8a6", "#e5484d",
    "#38bdf8", "#84cc16", "#fb7185", "#c084fc", "#fbbf24", "#2dd4bf", "#60a5fa", "#f472b6",
  ];  // prettier-ignore
  const KEYMAP = {
    KeyA: 0, KeyW: 1, KeyS: 2, KeyE: 3, KeyD: 4, KeyF: 5, KeyT: 6, KeyG: 7, KeyY: 8,
    KeyH: 9, KeyU: 10, KeyJ: 11, KeyK: 12, KeyO: 13, KeyL: 14, KeyP: 15, Semicolon: 16, Quote: 17,
  };  // prettier-ignore
  const METERS = [[4, 4], [3, 4], [6, 8], [7, 8], [5, 4], [12, 8]];
  const LOOP_BARS = [1, 2, 4, 8, 16];
  const GRIDS = ["1/4", "1/8", "1/16", "1/32", "1/8T", "1/16T"];
  const FIRST_RUN_DEMO = "funk-night";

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

  function trackColor(track) {
    const n = parseInt(String(track.id).replace(/\D/g, ""), 10) || 1;
    return TRACK_COLORS[(n - 1) % TRACK_COLORS.length];
  }

  function nowMs() {
    return global.performance ? global.performance.now() : Date.now();
  }

  class StudioView {
    constructor(container, store, deps) {
      this.root = container;
      this.store = store;
      this.synth = deps.synth;
      this.governor = deps.governor || new RSDaw.FrameGovernor();
      this.api = deps.api || new RSDaw.StudioApi();
      this.openChartInHighway = deps.openChartInHighway || function () {};
      this.library = deps.library || global.RSDawLibrary || { presets: [] };
      this.libraryIndex = new Map(this.library.presets.map((p) => [p.id, p]));
      this.sampler = deps.sampler || new RSDaw.LibrarySampler({ library: this.library });
      if (this.synth) {
        this.synth.sampler = this.sampler;
      }
      this.clock = new RSDaw.LoopClock();
      this.scheduler = new RSDaw.LoopScheduler({ onEvent: (ev, when) => this._playEvent(ev, when) });
      this.recorder = new RSDaw.TakeRecorder();
      this.refs = {};
      this.mounted = false;
      this.visible = false;
      this.booting = null;
      this.preview = new Map(); // trackId -> previewed notes (groove active)
      this.previewMaps = new Map(); // trackId -> Map(old start tick -> new start tick)
      this.inflight = []; // recorded notes sent to the server but not yet confirmed
      this.chart = null;
      this.patches = new Map();
      this.splitters = [];
      this._queue = Promise.resolve();
      this._raf = null;
      this._dirty = { base: true, highway: true };
      this._last = {};
      this._heldKeys = new Map();
      this._voices = new Map(); // pitch -> held voice (live keyboard / MIDI)
      this._capture = []; // recent live notes for "Capture" [{pitch, velocity, start, end}]
      this.midi = deps.midi || (RSDaw.WebMidiInput ? new RSDaw.WebMidiInput() : null);
      this.sustain = RSDaw.SustainFilter ? new RSDaw.SustainFilter() : null;
      if (this.midi) {
        this.midi.subscribe((ev) => this._onMidi(ev));
      }
      this._chartTimer = null;
      this._bannerTimer = null;
      this._recPass = 0;
      this._lastReadout = 0;
      this._previewBus = 0;
      this._previewTimer = null;
      this.governor.onChange(() => this._syncFps());
    }

    // ---------------------------------------------------------------------------------------
    // lifecycle
    // ---------------------------------------------------------------------------------------
    show() {
      this.visible = true;
      if (!this.mounted) {
        this._mount();
      }
      if (!this.booting) {
        this.booting = this._boot();
      }
      this._layout();
      this.render();
    }

    hide() {
      if (this.clock.running) {
        this.stop();
      }
      this._releaseAll();
      this._stopLoopPreview();
      this.visible = false;
    }

    get studio() {
      return this.store.getState().studio;
    }

    get session() {
      return this.studio.session;
    }

    _status(text) {
      this.store.setState({ statusText: text }, "studio:status");
    }

    _banner(text, kind) {
      const el = this.refs.banner;
      if (!el) {
        return;
      }
      el.textContent = text;
      el.className = "st-banner" + (kind ? " " + kind : "");
      el.hidden = !text;
      if (this._bannerTimer) {
        global.clearTimeout(this._bannerTimer);
      }
      if (text && kind !== "progress") {
        this._bannerTimer = global.setTimeout(() => {
          el.hidden = true;
        }, kind === "error" ? 7000 : 3500);
      }
    }

    async _boot() {
      try {
        const health = await this.api.health();
        if ((health.capabilities || []).indexOf("sessions") < 0) {
          throw new Error("Local server is too old for the Studio (no session API)");
        }
      } catch (err) {
        this.store.updateStudio({ available: false }, "studio:offline");
        return;
      }
      try {
        const results = await Promise.all([this.api.timbres(), this.api.presets(), this.api.listSessions(), this.api.request("GET", "/api/demos")]);
        this._ingestTimbres(results[0]);
        this.builder.mount(results[1].presets, this.store.getState().tunings, this._builderSounds());
        const sessions = results[2].sessions;
        this.store.updateStudio({ available: true, sessions: sessions, demos: results[3].demos || [] }, "studio:boot");
        if (this._pendingSession) {
          const sid = this._pendingSession;
          this._pendingSession = null;
          await this.loadSession(sid);
        } else if (this._pendingDemo) {
          const demo = this._pendingDemo;
          this._pendingDemo = null;
          await this.openDemo(demo);
        } else if (sessions.length > 0) {
          await this.loadSession(sessions[sessions.length - 1].id);
        } else if ((results[3].demos || []).some((d) => d.id === FIRST_RUN_DEMO)) {
          await this.openDemo(FIRST_RUN_DEMO);
        } else {
          await this.createStarterSession();
        }
      } catch (err) {
        this._banner(err.message, "error");
      }
    }

    _ingestTimbres(payload) {
      const timbres = payload.timbres || [];
      this.patches = new Map(timbres.map((p) => [p.id, p]));
      (payload.samples || []).forEach((meta) => {
        if (this.synth && this.synth.registerSample) {
          this.synth.registerSample(meta, this.api.sampleWavUrl(meta.id));
        }
      });
      this.store.updateStudio({ timbres: timbres }, "studio:timbres");
      if (this.browser) {
        this.browser.setCustom(timbres);
      }
    }

    async _refreshTimbres() {
      try {
        this._ingestTimbres(await this.api.timbres());
      } catch (err) {
        this._banner("Could not refresh sounds: " + err.message, "error");
      }
    }

    /** A custom sound was saved in the editor: make it playable now and refresh tracks using it. */
    async _afterTimbreSaved(timbre) {
      const st = this.timbreEditor.state;
      if (timbre.engine === "sample" && st.mono && this.synth && this.synth.ensureContext()) {
        const meta = (await this.api.request("GET", "/api/samples/" + encodeURIComponent(timbre.sample_id))).sample;
        const ctx = this.synth.ensureContext();
        const buf = ctx.createBuffer(1, st.mono.length, st.sampleRate);
        buf.getChannelData(0).set(st.mono);
        this.synth.registerLocalSample(meta, buf, this.api.sampleWavUrl(meta.id));
      }
      await this._refreshTimbres();
      this.browser.family = "Custom";
      this.browser.setTab("instruments");
      this._dirty.base = true;
      this.render();
      this._status("Saved the sound '" + timbre.name + "' — find it under Custom; ⇄ puts it on the selected track.");
    }

    async _afterTimbreDeleted(id) {
      await this._refreshTimbres();
      this._status("Deleted the sound '" + id + "'.");
    }

    /** Audition a custom sound: a short arpeggio around its root (or a few hits for drums). */
    auditionCustom(patch) {
      if (!this.synth || !patch) {
        return;
      }
      const ctx = this.synth.ensureContext();
      if (!ctx) {
        return;
      }
      this.synth.bus("audition", { gain: 0.9, pan: 0, chorus: 0, reverb: 0 });
      const t0 = ctx.currentTime + 0.05;
      const meta = patch.sample_id && this.synth._samples.get(patch.sample_id) ? this.synth._samples.get(patch.sample_id).meta : null;
      const root = meta && meta.root_pitch !== undefined ? meta.root_pitch : 60;
      const seq = patch.family === "drums" ? [[root, 0], [root, 0.25], [root, 0.5]] : [[root, 0], [root + 4, 0.22], [root + 7, 0.44], [root + 12, 0.66]];
      seq.forEach((n) => this.synth.playPatch(patch, n[0], 0.3, 100, { when: t0 + n[1], bus: "audition" }));
      this._status(patch.name + " — custom " + (patch.engine === "sample" ? "sampled" : "synth") + " sound");
    }

    /** Instruments offered by the chord builder (library presets grouped by role). */
    _builderSounds() {
      const pick = (families) => this.library.presets.filter((p) => p.engine === "sampler" && families.indexOf(p.family) >= 0).map((p) => [p.id, p.name]);
      return {
        guitar: [["plucked_clean", "Clean guitar (synth)"]].concat(pick(["Guitars"])),
        keys: [["epiano", "Electric piano (synth)"]].concat(pick(["Keyboards", "Synths", "Strings", "Brass", "Mallets", "Voices"])),
        bass: [["bass_finger", "Finger bass (synth)"]].concat(pick(["Bass"])),
      };
    }

    // ---------------------------------------------------------------------------------------
    // session I/O
    // ---------------------------------------------------------------------------------------
    /** Serialize all server writes; each one sees the latest revision. */
    _enqueue(label, fn) {
      const run = async () => {
        this.store.updateStudio({ busy: true }, "studio:busy");
        try {
          const res = await fn();
          if (res && res.session) {
            this._applySession(res.session);
          }
          return res;
        } catch (err) {
          if (err.status === 409 && this.session) {
            this._banner("Session changed in another window — reloaded the latest version.", "warn");
            await this.loadSession(this.session.id);
          } else {
            this._banner(label + ": " + err.message, "error");
          }
          return null;
        } finally {
          this.store.updateStudio({ busy: false }, "studio:busy");
        }
      };
      this._queue = this._queue.then(run, run);
      return this._queue;
    }

    _applySession(session) {
      const studio = this.studio;
      let selected = studio.selectedTrackId;
      if (!session.tracks.some((t) => t.id === selected)) {
        selected = session.tracks.length ? session.tracks[0].id : null;
      }
      const sessions = studio.sessions.some((s) => s.id === session.id)
        ? studio.sessions.map((s) => (s.id === session.id ? Object.assign({}, s, { title: session.title, revision: session.revision }) : s))
        : studio.sessions.concat([{ id: session.id, title: session.title }]);
      const patch = { session: session, selectedTrackId: selected, sessions: sessions };
      if (selected !== studio.selectedTrackId) {
        patch.octave = this._octaveFor(session.tracks.find((t) => t.id === selected));
      }
      this.store.updateStudio(patch, "studio:session");
      this.builder.setTimeSignature(session.time_signature);
      this._preloadInstruments(session);
      this._scheduleChartFetch();
    }

    /** Decode every library instrument the session uses (in the background). */
    _preloadInstruments(session) {
      const ctx = this.synth ? this.synth.ensureContext() : null;
      if (!ctx) {
        return Promise.resolve();
      }
      const ids = Array.from(new Set(session.tracks.map((t) => t.timbre).filter((id) => this.sampler.has(id))));
      return Promise.all(ids.map((id) => this.sampler.load(ctx, id).catch(() => null)));
    }

    async loadSession(sessionId) {
      try {
        const res = await this.api.getSession(sessionId);
        this.inflight = [];
        this._applySession(res.session);
        this._status("Studio session '" + res.session.title + "' loaded (" + res.session.tracks.length + " tracks).");
      } catch (err) {
        this._banner("Could not load session: " + err.message, "error");
      }
    }

    _rememberSession(session) {
      const studio = this.studio;
      if (!studio.sessions.some((s) => s.id === session.id)) {
        this.store.updateStudio({ sessions: studio.sessions.concat([{ id: session.id, title: session.title }]) }, "studio:sessions");
      }
      this._applySession(session);
    }

    async createSession(fields) {
      const res = await this.api.createSession(fields);
      this._rememberSession(res.session);
      return res.session;
    }

    /** Open an existing session (public: used by the Jam room's "Save to Studio"). */
    async openSession(sessionId) {
      if (!this.mounted || this.studio.available !== true) {
        this._pendingSession = sessionId; // picked up once the Studio has booted
        return;
      }
      this.stop();
      await this.loadSession(sessionId);
    }

    /** Open a demo song from the library as a new session (public: used by the Song Library). */
    async openDemo(demoId) {
      if (!this.mounted || this.studio.available !== true) {
        this._pendingDemo = demoId; // picked up once the Studio has booted
        return null;
      }
      this.stop();
      try {
        const res = await this.api.createSession({ demo: demoId });
        this._rememberSession(res.session);
        this._status("Opened the demo song '" + res.session.title + "' — Space plays, R records on the selected track.");
        return res.session;
      } catch (err) {
        this._banner("Could not open the demo: " + err.message, "error");
        return null;
      }
    }

    /** A synth-only starter: chords + bass from the progression engine, plus a drum beat. */
    async createStarterSession() {
      try {
        const session = await this.createSession({ title: "Starter Groove", bpm: 96, loop_bars: 4 });
        await this._enqueue("Add chords", () =>
          this.api.insertProgression(this.session, { key: "A", mode: "natural_minor", preset: "epic_minor", pattern: "strum", instrument: "guitar", tuning: "e_standard" })
        );
        const drums = await this._enqueue("Add drums", () => this.api.addTrack(this.session, { timbre: "drum_kit", name: "Drums" }));
        if (drums) {
          const beat = [];
          for (let bar = 0; bar < 4; bar += 1) {
            const b = bar * 4;
            beat.push([36, b, 0.25, 108], [42, b, 0.2, 70], [42, b + 0.5, 0.2, 60], [38, b + 1, 0.25, 100], [42, b + 1, 0.2, 70], [42, b + 1.5, 0.2, 60]);
            beat.push([36, b + 2, 0.25, 100], [36, b + 2.5, 0.2, 84], [42, b + 2, 0.2, 70], [42, b + 2.5, 0.2, 60], [38, b + 3, 0.25, 104], [42, b + 3, 0.2, 70], [46, b + 3.5, 0.3, 66]);
          }
          await this._enqueue("Record drums", () => this.api.record(this.session, drums.track_id, { notes: beat, units: "beats", take_name: "Starter beat" }));
        }
        this._status("Created '" + session.title + "' — press Space to play, R to record on the selected track.");
      } catch (err) {
        this._banner("Could not create a session: " + err.message, "error");
      }
    }

    _scheduleChartFetch() {
      if (this._chartTimer) {
        global.clearTimeout(this._chartTimer);
      }
      const session = this.session;
      if (!session) {
        return;
      }
      const revision = session.revision;
      this._chartTimer = global.setTimeout(async () => {
        try {
          const chart = await this.api.chart(session.id);
          const current = this.session;
          if (current && current.id === session.id && current.revision === revision) {
            this.chart = chart;
            this._dirty.highway = true;
            this._refreshHighwayData();
            this._syncLinkedHighway();
          }
        } catch (err) {
          /* the chart keeps its previous data */
        }
      }, 220);
    }

    // ---------------------------------------------------------------------------------------
    // markup
    // ---------------------------------------------------------------------------------------
    _mount() {
      this.mounted = true;
      const meterOptions = METERS.map((m) => '<option value="' + m[0] + "/" + m[1] + '">' + m[0] + "/" + m[1] + "</option>").join("");
      const gridOptions = GRIDS.map((g) => '<option value="' + g + '">' + g + "</option>").join("");
      this.root.innerHTML =
        '<div class="studio-offline" data-ref="offline" hidden>' +
        '  <div class="panel"><div class="panel-body">' +
        "    <h2>Studio DAW needs the local server</h2>" +
        '    <p class="card-desc">Sessions, recording, the instrument library and exports are served by the bundled Python server. Start it with:</p>' +
        '    <pre class="st-cmd">python3 -m rs_daw quickstart</pre>' +
        '    <p class="card-desc">then reload this page. The Song Library and 3D Highway keep working offline without it.</p>' +
        "  </div></div>" +
        "</div>" +
        '<div class="studio-layout" data-ref="layout">' +
        '  <aside class="panel st-browser" data-ref="browser" aria-label="Library"></aside>' +
        '  <div class="st-split st-split-x" data-ref="splitBrowser"></div>' +
        '  <div class="studio-main" data-ref="main">' +
        '    <section class="panel panel-arrange">' +
        '      <header class="st-sessionbar">' +
        '        <select class="mini-select st-session-select" data-ref="sessionSelect" aria-label="Open session"></select>' +
        '        <input class="mini-input st-title-input" data-ref="titleInput" maxlength="120" aria-label="Session title" placeholder="Session title">' +
        '        <details class="menu" data-ref="newMenu"><summary class="mini-btn">New &#9662;</summary><div class="menu-list" data-ref="newList"></div></details>' +
        '        <span class="st-banner" data-ref="banner" hidden></span>' +
        '        <span class="spacer"></span>' +
        '        <span class="panel-sub" data-ref="sessionMeta"></span>' +
        '        <details class="menu menu-right" data-ref="exportMenu"><summary class="mini-btn accent">Export &#9662;</summary><div class="menu-list">' +
        '          <button type="button" class="menu-item" data-action="export-wav" data-loops="1">WAV mixdown · 1 loop</button>' +
        '          <button type="button" class="menu-item" data-action="export-wav" data-loops="4">WAV mixdown · 4 loops</button>' +
        '          <a class="menu-item" data-ref="exportMid" download>MIDI file (.mid)</a>' +
        '          <a class="menu-item" data-ref="exportChart" download>Chart for RockShiny (.chart.json)</a>' +
        '        </div></details>' +
        '        <button type="button" class="mini-btn danger" data-action="delete-session" title="Delete this session">&#128465;</button>' +
        "      </header>" +
        '      <div class="st-transport">' +
        '        <button type="button" class="round-btn play" data-action="play" title="Play / stop (Space)" aria-label="Play">&#9654;</button>' +
        '        <button type="button" class="round-btn rec" data-action="record" title="Record on the selected track (R)" aria-label="Record">&#9679;</button>' +
        '        <select class="mini-select" data-ref="recordMode" aria-label="Record mode" title="Record mode">' +
        '          <option value="overdub">Overdub</option><option value="replace">Replace</option><option value="punch">Punch-in</option></select>' +
        '        <span class="st-pos" data-ref="position" title="Bar . beat">1.1</span>' +
        '        <label class="st-field">Loop <select class="mini-select" data-ref="loopBars"></select></label>' +
        '        <label class="st-field">BPM <input class="mini-input num" type="number" min="20" max="400" step="1" data-ref="bpm"></label>' +
        '        <label class="st-field">Meter <select class="mini-select" data-ref="meter">' + meterOptions + "</select></label>" +
        '        <button type="button" class="mini-btn toggle" data-action="metronome" title="Metronome (M)">Click</button>' +
        '        <span class="spacer"></span>' +
        '        <button type="button" class="mini-btn" data-action="undo" title="Undo (Ctrl+Z)">&#8630; Undo</button>' +
        '        <button type="button" class="mini-btn" data-action="redo" title="Redo (Ctrl+Shift+Z)">&#8631; Redo</button>' +
        "      </div>" +
        '      <div class="st-groove">' +
        '        <span class="st-groove-label">Groove</span>' +
        '        <label class="st-field">Grid <select class="mini-select" data-ref="grooveGrid">' + gridOptions + "</select></label>" +
        '        <label class="st-field slider-field">Swing <input type="range" min="50" max="75" step="1" data-ref="swing"><output data-ref="swingOut">50%</output></label>' +
        '        <label class="st-field slider-field">Strength <input type="range" min="0" max="100" step="5" data-ref="strength"><output data-ref="strengthOut">100%</output></label>' +
        '        <select class="mini-select" data-ref="grooveScope" aria-label="Groove scope"><option value="track">Selected track</option><option value="all">All tracks</option></select>' +
        '        <label class="check" title="Snap recorded notes to this groove as they are committed"><input type="checkbox" data-ref="qrec"> Quantize input</label>' +
        '        <span class="spacer"></span>' +
        '        <span class="preview-badge" data-ref="previewBadge" hidden>Live preview</span>' +
        '        <button type="button" class="mini-btn" data-action="restore-timing" title="Quantize is non-destructive: put the notes back on the timing you played">&#8634; Restore timing</button>' +
        '        <button type="button" class="mini-btn" data-action="groove-reset">Reset</button>' +
        '        <button type="button" class="mini-btn accent" data-action="groove-apply">Apply</button>' +
        "      </div>" +
        '      <div class="st-arrange" data-ref="arrange">' +
        '        <div class="st-headers" data-ref="headers"></div>' +
        '        <div class="st-lanes" data-ref="lanesWrap"><canvas data-ref="lanesBase"></canvas><canvas class="overlay" data-ref="lanesOverlay"></canvas></div>' +
        "      </div>" +
        '      <div class="st-addtrack"><button type="button" class="mini-btn" data-action="add-track">+ Track</button>' +
        '        <span class="lib-hint">Pick instruments and loops in the library on the left.</span></div>' +
        "    </section>" +
        '    <div class="st-split st-split-y" data-ref="splitBottom"></div>' +
        '    <div class="studio-bottom" data-ref="bottom">' +
        '      <section class="panel panel-notes">' +
        '        <header class="panel-head"><h3>Notes</h3><span class="panel-sub" data-ref="notesTitle"></span>' +
        '          <span class="spacer"></span>' +
        '          <label class="st-field slider-field">Velocity <input type="range" min="20" max="127" step="1" data-ref="velocity"><output data-ref="velocityOut">100</output></label>' +
        '          <span class="kbd-hint" data-ref="kbdHint"></span>' +
        '          <button type="button" class="mini-btn" data-action="capture" title="Capture: keep what you just played over the loop as a take (no need to press record)">&#10515; Capture</button>' +
        '          <button type="button" class="mini-btn" data-action="midi" title="Use a connected MIDI keyboard (Web MIDI, hot-plug)">MIDI: off</button>' +
        "        </header>" +
        '        <div class="st-roll" data-ref="rollWrap"><canvas data-ref="rollBase"></canvas><canvas class="overlay" data-ref="rollOverlay"></canvas></div>' +
        '        <p class="st-foot">Click to add &middot; drag to move &middot; drag the right edge to resize &middot; double-click or right-click to delete &middot; wheel scrolls pitch &middot; click the keys to audition</p>' +
        "      </section>" +
        '      <div class="st-split st-split-x" data-ref="splitDock"></div>' +
        '      <section class="panel panel-dock" data-ref="dock"></section>' +
        "    </div>" +
        "  </div>" +
        "</div>";

      this.root.querySelectorAll("[data-ref]").forEach((el) => {
        this.refs[el.getAttribute("data-ref")] = el;
      });
      const r = this.refs;
      r.loopBars.innerHTML = LOOP_BARS.map((b) => '<option value="' + b + '">' + b + (b === 1 ? " bar" : " bars") + "</option>").join("");

      // Library browser (instruments, loops, chord builder) ------------------------------------
      this.browser = new RSDaw.LibraryBrowser(r.browser, {
        library: this.library,
        onAudition: (preset) => this.auditionPreset(preset),
        onPreviewLoop: (riff, transpose) => (transpose === null ? this._stopLoopPreview() : this.previewLoop(riff, transpose)),
        onUseInstrument: (preset) => this.useInstrument(preset),
        onAddInstrument: (preset) => this.addInstrumentTrack(preset),
        onAddLoop: (riff, transpose) => this.addLoop(riff, transpose),
        onImport: () => this.timbreEditor.openNew(),
        onEditCustom: (patch) => this.timbreEditor.openEdit(patch),
        onAuditionCustom: (patch) => this.auditionCustom(patch),
      });
      this.browser.mount();
      this.timbreEditor = new RSDaw.TimbreEditor(this.root, {
        synth: this.synth,
        api: this.api,
        patches: () => this.patches,
        onSaved: (timbre) => this._afterTimbreSaved(timbre),
        onDeleted: (id) => this._afterTimbreDeleted(id),
      });
      this.builder = new RSDaw.ChordBuilder(this.browser.chordsRoot, {
        api: this.api,
        onInsert: (spec) => this.insertProgression(spec),
        onAudition: (chord) => this._auditionChord(chord),
      });

      // Editors --------------------------------------------------------------------------------
      this.lanes = new RSDaw.ArrangementLanes(r.lanesBase, r.lanesOverlay, {
        onSeek: (tick) => this.seekTicks(tick),
        onSelectTrack: (id) => this.selectTrack(id),
      });
      this.roll = new RSDaw.PianoRoll(r.rollBase, r.rollOverlay, {
        onCommit: (notes) => this._commitNotes(notes),
        onAudition: (pitch, vel) => this._audition(pitch, vel),
        onBlocked: (msg) => this._banner(msg, "warn"),
      });

      // Dock: inspector, mixer, chart ------------------------------------------------------------
      this.dock = new RSDaw.StudioDock(r.dock, {
        preset: (id) => this.libraryIndex.get(id) || null,
        getMaster: () => (this.synth ? this.synth.masterGain : 0.52),
        onMaster: (value) => this.synth && this.synth.setMasterGain(value),
        onLive: (trackId, fields) => this._liveTrack(trackId, fields),
        onCommit: (trackId, fields) => this._enqueue("Mix", () => this.api.updateTrack(this.session, trackId, fields)),
        onToggle: (trackId, field) => this._toggleTrack(trackId, field),
        onSelect: (trackId) => this.selectTrack(trackId),
        onDeleteTake: (trackId, takeId) => this._enqueue("Delete take", () => this.api.mutate(this.session, "DELETE", "/tracks/" + encodeURIComponent(trackId) + "/takes/" + encodeURIComponent(takeId))),
        onReveal: (trackId) => this._revealInstrument(trackId),
        onSoundLive: (trackId, key, value) => this._soundLive(trackId, key, value),
        onSoundCommit: (trackId, key, value) => this._soundCommit(trackId, key, value),
        onSoundReset: (trackId) => this._enqueue("Reset sound", () => this.api.updateTrack(this.session, trackId, { sound: {} })),
        onChartTrack: (value) => this.store.updateStudio({ highwayTrackId: value }, "studio:highway-track"),
        onAction: (action) => this._dockAction(action),
        onTab: (tab) => this._onDockTab(tab),
      });
      this.dock.mount();
      this.highway = new RSDaw.HighwayRenderer(this.dock.chartCanvas, { governor: this.governor, lookaheadSec: 2.0 });

      // Resizable layout ---------------------------------------------------------------------------
      const layout = r.layout;
      this.splitters = [
        new RSDaw.Splitter(r.splitBrowser, {
          host: layout, variable: "--st-browser-w", axis: "x", key: "browser", label: "Resize the library",
          initial: 300, min: 230, max: () => Math.max(230, layout.clientWidth - 700),
        }),
        new RSDaw.Splitter(r.splitBottom, {
          host: layout, variable: "--st-bottom-h", axis: "y", sign: -1, key: "bottom", label: "Resize the notes and mixer area",
          initial: 340, min: 170, max: () => Math.max(170, r.main.clientHeight - 230),
        }),
        new RSDaw.Splitter(r.splitDock, {
          host: layout, variable: "--st-dock-w", axis: "x", sign: -1, key: "dock", label: "Resize the inspector",
          initial: 360, min: 280, max: () => Math.max(280, r.bottom.clientWidth - 380),
        }),
      ];  // prettier-ignore

      this.root.addEventListener("click", (ev) => this._onClick(ev));
      this.root.addEventListener("change", (ev) => this._onChange(ev));
      this.root.addEventListener("input", (ev) => this._onInput(ev));
      this.root.addEventListener("dblclick", (ev) => this._onDblClick(ev));

      if (typeof global.ResizeObserver === "function") {
        this._resizeObserver = new global.ResizeObserver(() => this._layout());
        [r.lanesWrap, r.rollWrap, this.dock.chartCanvas].forEach((el) => this._resizeObserver.observe(el));
      }
      if (global.addEventListener) {
        global.addEventListener("resize", () => {
          this.splitters.forEach((s) => s.apply());
          this._layout();
        });
      }
      if (global.document) {
        global.document.addEventListener("keydown", (ev) => this._onKeyDown(ev));
        global.document.addEventListener("keyup", (ev) => this._onKeyUp(ev));
      }
    }

    // ---------------------------------------------------------------------------------------
    // derived data
    // ---------------------------------------------------------------------------------------
    grooveSettings() {
      const g = this.studio.groove;
      return { grid: g.grid, swing: g.swing, strength: g.strength };
    }

    _grooveTargets() {
      const session = this.session;
      const studio = this.studio;
      if (!session || !studio.groove.active) {
        return [];
      }
      return studio.groove.scope === "all" ? session.tracks.slice() : session.tracks.filter((t) => t.id === studio.selectedTrackId);
    }

    _recomputePreview() {
      this.preview = new Map();
      this.previewMaps = new Map();
      const session = this.session;
      const targets = this._grooveTargets();
      if (!session || targets.length === 0) {
        return;
      }
      const settings = this.grooveSettings();
      const ts = [{ tick: 0, numerator: session.time_signature[0], denominator: session.time_signature[1] }];
      targets.forEach((track) => {
        if (track.notes.length === 0) {
          return;
        }
        this.preview.set(track.id, RSDaw.Groove.quantizeTrackPreview(track.notes, settings, session, track.channel));
        const spans = track.notes.map((n, i) => {
          const rs = n.raw_start_tick != null ? n.raw_start_tick : n.start_tick;
          const rd = n.raw_duration_ticks != null ? n.raw_duration_ticks : n.duration_ticks;
          return { pitch: n.pitch, velocity: n.velocity, start: rs, end: rs + rd, channel: track.channel, order: i };
        });
        const moved = RSDaw.Groove.quantizeNotes(spans, Object.assign({ resolve_overlaps: false }, settings), session.ticks_per_beat, ts).notes;
        const map = new Map();
        moved.forEach((q) => map.set(track.notes[q.order].start_tick, ((q.start % session.loop_ticks) + session.loop_ticks) % session.loop_ticks));
        this.previewMaps.set(track.id, map);
      });
    }

    displayNotes(track) {
      return this.preview.get(track.id) || track.notes;
    }

    audibleTracks() {
      const tracks = this.session ? this.session.tracks : [];
      const soloed = tracks.some((t) => t.solo);
      return tracks.filter((t) => !t.mute && (t.solo || !soloed));
    }

    /** Every track is scheduled; mute/solo act instantly through the track bus gain. */
    _rebuildEvents() {
      const session = this.session;
      if (!session) {
        this.scheduler.setEvents([]);
        return;
      }
      const tpb = session.ticks_per_beat;
      const secPerTick = 60 / session.bpm / tpb;
      const events = [];
      session.tracks.forEach((track) => {
        this.displayNotes(track).forEach((n) => {
          events.push({ beat: n.start_tick / tpb, durSec: n.duration_ticks * secPerTick, pitch: n.pitch, velocity: n.velocity, trackId: track.id });
        });
      });
      this.scheduler.setEvents(events);
      const beatUnit = 4 / session.time_signature[1];
      this.scheduler.setClick(this.studio.metronome, session.loop_ticks / tpb, session.time_signature[0] * beatUnit, beatUnit);
      this._syncBuses();
    }

    _syncBuses() {
      const session = this.session;
      if (!session || !this.synth || !this.synth.bus) {
        return;
      }
      const audible = new Set(this.audibleTracks().map((t) => t.id));
      session.tracks.forEach((t) => {
        if (this.synth.context || this.clock.running) {
          this.synth.bus(t.id, this._busSettings(t, audible.has(t.id)));
        }
      });
    }

    /** Mixer-bus settings for a track: fader, pan, and its chorus/reverb (track sound). */
    _busSettings(track, audible) {
      const patch = this.patches.get(track.timbre);
      const fx = RSDaw.TrackSound.busFx(track, patch, this.libraryIndex.get(patch && patch.library_id ? patch.library_id : track.timbre));
      return { gain: audible ? track.gain : 0, pan: track.pan, chorus: fx.chorus, reverb: fx.reverb };
    }

    _liveTrack(trackId, fields) {
      const track = this.store.getStudioTrack(trackId);
      if (!track) {
        return;
      }
      Object.assign(track, fields); // live while dragging; committed on "change"
      const audible = this.audibleTracks().some((t) => t.id === trackId);
      if (this.synth && this.synth.context) {
        this.synth.bus(trackId, this._busSettings(track, audible));
      }
    }

    /** A sound slider moves: hear it at once (next notes + bus effects); saved on release. */
    _soundLive(trackId, key, value) {
      const track = this.store.getStudioTrack(trackId);
      if (!track) {
        return;
      }
      track.sound = Object.assign({}, track.sound || {}, { [key]: value });
      if (this.synth && this.synth.ensureContext()) {
        const audible = this.audibleTracks().some((t) => t.id === trackId);
        this.synth.bus(trackId, this._busSettings(track, audible));
      }
    }

    _soundCommit(trackId, key, value) {
      this._soundLive(trackId, key, value);
      const track = this.store.getStudioTrack(trackId);
      if (!track) {
        return;
      }
      const sound = Object.assign({}, track.sound);
      this._enqueue("Sound", () => this.api.updateTrack(this.session, trackId, { sound: sound }));
    }

    _highwayTrack() {
      const session = this.session;
      if (!session || !this.chart) {
        return null;
      }
      const fretted = (t) => t.family === "guitar" || t.family === "bass";
      const pinned = this.studio.highwayTrackId;
      const selected = this.store.getSelectedStudioTrack();
      if (pinned && pinned !== "follow") {
        const t = session.tracks.find((x) => x.id === pinned);
        if (t) {
          return t;
        }
      }
      if (selected && fretted(selected)) {
        return selected;
      }
      return session.tracks.find(fretted) || null;
    }

    /** Chart with the live groove preview applied (for the chart preview and the main 3D highway). */
    previewChart() {
      if (!this.chart || !this.session) {
        return null;
      }
      const session = this.session;
      const secPerTick = 60 / session.bpm / session.ticks_per_beat;
      const arrangements = (this.chart.arrangements || []).map((arr) => {
        const track = session.tracks[arr.track_index - 1];
        const map = track ? this.previewMaps.get(track.id) : null;
        if (!map) {
          return arr;
        }
        const notes = arr.notes.map((n) => {
          const tick = map.has(n.tick) ? map.get(n.tick) : n.tick;
          return tick === n.tick ? n : Object.assign({}, n, { tick: tick, time_sec: Math.round(tick * secPerTick * 10000) / 10000 });
        });
        notes.sort((a, b) => a.time_sec - b.time_sec || a.string_index - b.string_index);
        return Object.assign({}, arr, { notes: notes });
      });
      return Object.assign({}, this.chart, { arrangements: arrangements, studioSessionId: session.id, studioRevision: session.revision });
    }

    _refreshHighwayData() {
      const track = this._highwayTrack();
      const chart = this.previewChart();
      const arr = track && chart ? chart.arrangements.find((a) => a.track_index === this.session.tracks.indexOf(track) + 1) : null;
      const loopSec = this.session ? this.session.loop_seconds : 0;
      if (!arr) {
        this.highway.setData({
          notes: [],
          beats: chart ? chart.beats : [],
          loopSec: loopSec,
          emptyMessage: this.session && this.session.tracks.some((t) => t.family === "guitar" || t.family === "bass")
            ? "Record or draw notes on a guitar/bass track"
            : "Charts show guitar and bass tracks",
        });
      } else {
        this.highway.setData({ notes: arr.notes, beats: chart.beats, tuning: arr.tuning, loopSec: loopSec });
      }
      this._highwayLabel = arr ? (arr.name.indexOf(arr.tuning.name) >= 0 ? arr.name : arr.name + " · " + arr.tuning.name) : "";
      this._dirty.highway = false;
      this._drawFrame(true);
    }

    _syncLinkedHighway() {
      const active = this.store.getState().activeChart;
      if (active && this.session && active.studioSessionId === this.session.id) {
        const chart = this.previewChart();
        if (chart) {
          this.store.setState({ activeChart: chart }, "studio:chart-sync");
        }
      }
    }

    // ---------------------------------------------------------------------------------------
    // render
    // ---------------------------------------------------------------------------------------
    render() {
      if (!this.mounted) {
        return;
      }
      const studio = this.studio;
      const r = this.refs;
      const offline = studio.available === false;
      r.offline.hidden = !offline;
      r.layout.hidden = offline;
      if (offline) {
        return;
      }
      const session = studio.session;
      const last = this._last;
      const sessionChanged = last.session !== session;
      const grooveChanged = last.groove !== studio.groove;
      const selChanged = last.selected !== studio.selectedTrackId;
      const timbresChanged = last.timbres !== studio.timbres;

      if (sessionChanged || grooveChanged || selChanged) {
        this._recomputePreview();
        this._rebuildEvents();
        this._dirty.base = true;
        this._dirty.highway = true;
      } else if (last.metronome !== studio.metronome) {
        this._rebuildEvents();
      }
      if (sessionChanged && session) {
        this.clock.configure(session.bpm, session.loop_ticks / session.ticks_per_beat);
        if (last.session && last.session.id !== session.id) {
          this.stop();
          this.clock.seek(0);
        }
      }

      this._renderSessionBar(studio, session);
      this._renderTransport(studio, session);
      if (sessionChanged || selChanged || timbresChanged) {
        this._renderHeaders(studio, session);
        this.browser.setSelectedTrack(this.store.getSelectedStudioTrack());
      }
      if (sessionChanged || selChanged || timbresChanged || last.demos !== studio.demos) {
        this._renderNewMenu(studio);
        this.dock.render(session, studio.selectedTrackId, this.patches, trackColor, new Set(this.audibleTracks().map((t) => t.id)));
      }
      if (sessionChanged || selChanged || studio.highwayTrackId !== last.highwayTrackId) {
        this._renderChartSelect(studio, session);
        this._dirty.highway = true;
      }
      this._renderNotesHeader(studio);
      if (this._dirty.base) {
        this._drawBase();
      }
      if (this._dirty.highway) {
        this._refreshHighwayData();
        this._syncLinkedHighway();
      }
      this._syncFps();
      this._last = {
        session: session,
        groove: studio.groove,
        selected: studio.selectedTrackId,
        timbres: studio.timbres,
        metronome: studio.metronome,
        highwayTrackId: studio.highwayTrackId,
        demos: studio.demos,
      };
      this._drawFrame(true);
    }

    _renderSessionBar(studio, session) {
      const r = this.refs;
      const options = studio.sessions
        .map((s) => '<option value="' + esc(s.id) + '"' + (session && s.id === session.id ? " selected" : "") + ">" + esc(s.title) + " (" + esc(s.id) + ")</option>")
        .join("");
      if (r.sessionSelect.innerHTML !== options) {
        r.sessionSelect.innerHTML = options;
      }
      if (!session) {
        return;
      }
      if (global.document && global.document.activeElement !== r.titleInput) {
        r.titleInput.value = session.title;
      }
      const notes = session.tracks.reduce((sum, t) => sum + t.note_count, 0);
      setText(r.sessionMeta, session.tracks.length + " tracks · " + notes + " notes" + (studio.busy ? " · saving…" : ""));
      r.exportMid.href = this.api.exportUrl(session.id, "mid", { loops: 1 });
      r.exportChart.href = this.api.exportUrl(session.id, "chart.json", { loops: 1 });
      const dl = this.dock.refs["chart-download"];
      if (dl) {
        dl.href = r.exportChart.href;
      }
    }

    _renderNewMenu(studio) {
      const demos = studio.demos || [];
      const html =
        '<button type="button" class="menu-item" data-action="new-session">Empty session</button>' +
        '<button type="button" class="menu-item" data-action="new-starter">Starter groove (synth voices)</button>' +
        (demos.length ? '<div class="menu-label">Demo songs</div>' : "") +
        demos
          .map((d) => '<button type="button" class="menu-item" data-action="open-demo" data-demo="' + esc(d.id) + '">' + esc(d.title) + " <small>" + esc(d.genre) + " · " + d.bpm + " bpm · " + esc(d.key) + "</small></button>")
          .join("");
      if (this.refs.newList.innerHTML !== html) {
        this.refs.newList.innerHTML = html;
      }
    }

    _renderTransport(studio, session) {
      const r = this.refs;
      const playing = this.clock.running;
      const playBtn = this.root.querySelector('[data-action="play"]');
      const recBtn = this.root.querySelector('[data-action="record"]');
      playBtn.classList.toggle("active", playing);
      playBtn.innerHTML = playing ? "&#9632;" : "&#9654;";
      playBtn.setAttribute("aria-label", playing ? "Stop" : "Play");
      recBtn.classList.toggle("active", studio.isRecording);
      r.recordMode.value = studio.recordMode;
      this.root.querySelector('[data-action="metronome"]').classList.toggle("active", studio.metronome);
      const hist = session ? session.history : null;
      const undo = this.root.querySelector('[data-action="undo"]');
      const redo = this.root.querySelector('[data-action="redo"]');
      undo.disabled = !hist || !hist.can_undo;
      redo.disabled = !hist || !hist.can_redo;
      undo.title = hist && hist.undo_label ? "Undo " + hist.undo_label + " (Ctrl+Z)" : "Nothing to undo";
      redo.title = hist && hist.redo_label ? "Redo " + hist.redo_label + " (Ctrl+Shift+Z)" : "Nothing to redo";
      if (session) {
        if (!r.loopBars.querySelector('option[value="' + session.loop_bars + '"]')) {
          r.loopBars.insertAdjacentHTML("beforeend", '<option value="' + session.loop_bars + '">' + session.loop_bars + " bars</option>");
        }
        r.loopBars.value = String(session.loop_bars);
        if (global.document && global.document.activeElement !== r.bpm) {
          r.bpm.value = String(Math.round(session.bpm * 100) / 100);
        }
        r.meter.value = session.time_signature[0] + "/" + session.time_signature[1];
      }
      const g = studio.groove;
      r.grooveGrid.value = g.grid;
      r.swing.value = String(Math.round(g.swing * 100));
      setText(r.swingOut, Math.round(g.swing * 100) + "%");
      r.strength.value = String(Math.round(g.strength * 100));
      setText(r.strengthOut, Math.round(g.strength * 100) + "%");
      r.grooveScope.value = g.scope;
      r.qrec.checked = studio.quantizeOnRecord;
      r.previewBadge.hidden = !g.active;
      this.root.querySelector('[data-action="groove-apply"]').disabled = !g.active || this.preview.size === 0;
      this.root.querySelector('[data-action="restore-timing"]').disabled = this._restoreTargets().length === 0;
      this.root.classList.toggle("is-busy", studio.busy);
    }

    _instrumentName(timbreId) {
      const patch = this.patches.get(timbreId);
      return patch ? patch.name : timbreId;
    }

    _renderHeaders(studio, session) {
      const r = this.refs;
      if (!session) {
        r.headers.innerHTML = "";
        return;
      }
      r.headers.innerHTML = session.tracks
        .map((t) => {
          const color = trackColor(t);
          return (
            '<div class="st-track' + (t.id === studio.selectedTrackId ? " selected" : "") + (t.mute ? " muted" : "") + '" data-track-id="' + esc(t.id) + '" style="--track-color:' + color + '">' +
            '  <div class="st-track-top">' +
            '    <span class="st-track-name" title="Double-click to rename">' + esc(t.name) + "</span>" +
            '    <button type="button" class="tiny-btn' + (t.mute ? " on mute" : "") + '" data-track-action="mute" title="Mute" aria-pressed="' + t.mute + '">M</button>' +
            '    <button type="button" class="tiny-btn' + (t.solo ? " on solo" : "") + '" data-track-action="solo" title="Solo" aria-pressed="' + t.solo + '">S</button>' +
            '    <button type="button" class="tiny-btn" data-track-action="remove" title="Delete track">&times;</button>' +
            "  </div>" +
            '  <div class="st-track-row">' +
            '    <button type="button" class="st-inst" data-track-action="instrument" title="Change the instrument (opens the library)">' + esc(this._instrumentName(t.timbre)) + "</button>" +
            '    <span class="st-track-count" title="Notes">' + t.note_count + "</span>" +
            "  </div>" +
            '  <input type="range" class="track-gain" min="0" max="1.5" step="0.01" value="' + t.gain + '" data-track-action="gain" aria-label="' + esc(t.name) + ' volume">' +
            "</div>"
          );
        })
        .join("");
      this._layout();
    }

    _renderChartSelect(studio, session) {
      const sel = this.dock.refs["chart-track"];
      const fretted = session ? session.tracks.filter((t) => t.family === "guitar" || t.family === "bass") : [];
      const html = '<option value="follow">Follow selected</option>' + fretted.map((t) => '<option value="' + esc(t.id) + '">' + esc(t.name) + "</option>").join("");
      if (sel.innerHTML !== html) {
        sel.innerHTML = html;
      }
      sel.value = studio.highwayTrackId && fretted.some((t) => t.id === studio.highwayTrackId) ? studio.highwayTrackId : "follow";
    }

    _renderNotesHeader(studio) {
      const r = this.refs;
      const track = this.store.getSelectedStudioTrack();
      setText(r.notesTitle, track ? track.name + " · " + this._instrumentName(track.timbre) : "No track selected");
      r.velocity.value = String(studio.velocity);
      setText(r.velocityOut, String(studio.velocity));
      const base = (studio.octave + 1) * 12;
      setText(r.kbdHint, "Keys A–' play " + RSDaw.studioNoteName(base) + "–" + RSDaw.studioNoteName(base + 17) + " · Z/X octave");
      setText(this.root.querySelector('[data-action="midi"]'), "MIDI: " + studio.midiStatus);
    }

    _layout() {
      if (!this.mounted || !this.visible) {
        return;
      }
      const r = this.refs;
      const session = this.session;
      const dprCap = this.governor.pixelRatioCap;
      if (session) {
        this.lanes.setData(session, this._laneTracks());
        this.lanes.layout(r.lanesWrap.clientWidth, dprCap);
        r.headers.style.paddingTop = this.lanes.rulerH + "px";
      }
      this.roll.layout(r.rollWrap.clientWidth, r.rollWrap.clientHeight || 300, dprCap);
      if (this.dock.tab === "chart") {
        this.highway.resize();
      }
      this._dirty.base = true;
      this._drawBase();
      this._drawFrame(true);
    }

    _laneTracks() {
      const studio = this.studio;
      const audible = new Set(this.audibleTracks().map((t) => t.id));
      return (this.session ? this.session.tracks : []).map((t) => {
        const preview = this.preview.get(t.id);
        return {
          id: t.id,
          color: trackColor(t),
          notes: preview || t.notes,
          ghost: preview ? t.notes : null,
          muted: !audible.has(t.id),
          selected: t.id === studio.selectedTrackId,
        };
      });
    }

    _drawBase() {
      const session = this.session;
      if (!session || !this.lanes.baseCtx) {
        return;
      }
      this.lanes.setData(session, this._laneTracks());
      if (this.refs.lanesBase.clientHeight !== this.lanes.height) {
        this.lanes.layout(this.refs.lanesWrap.clientWidth, this.governor.pixelRatioCap);
      }
      this.lanes.drawBase();
      const track = this.store.getSelectedStudioTrack();
      const g = this.studio.groove;
      const patch = track ? this.patches.get(track.timbre) : null;
      this.roll.rowLabels = patch && patch.library && patch.library.kit ? patch.library.kit : null;
      this.roll.velocity = this.studio.velocity;
      this.roll.setData(session, track, track ? track.notes : [], track ? this.preview.get(track.id) || null : null, { grid: g.grid, swing: g.swing }, track ? trackColor(track) : null);
      this.roll.drawBase();
      this._dirty.base = false;
    }

    _syncFps() {
      const el = this.dock && this.dock.refs.fps;
      if (!el) {
        return;
      }
      const st = this.governor.stats();
      setText(el, (this.clock.running && st.fps ? st.fps : st.targetFps) + " fps" + (st.mode === "auto" ? " · auto" : ""));
      el.title =
        "Frame rate " + (st.mode === "auto" ? "auto (picks 30 or 60 fps for this machine)" : "fixed at " + st.mode + " fps") +
        " · device tier " + st.tier + " · frame cost " + st.workMs + " ms" + (st.lowDetail ? " · light mode" : "") +
        "\nClick to switch: Auto → 60 → 30";
    }

    _onDockTab(tab) {
      if (tab === "chart" && this.highway) {
        this.highway.resize();
        this._dirty.highway = true;
        this._refreshHighwayData();
      }
      if (tab === "mixer" && this.session) {
        this.dock.render(this.session, this.studio.selectedTrackId, this.patches, trackColor, new Set(this.audibleTracks().map((t) => t.id)));
      }
    }

    _dockAction(action) {
      if (action === "open-highway") {
        this.openInHighway();
      } else if (action === "fps-cycle") {
        const order = ["auto", "60", "30"];
        const next = order[(order.indexOf(this.store.getState().frameRateMode || "auto") + 1) % order.length];
        this.store.setState({ frameRateMode: next }, "studio:fps");
        this._status("Chart frame rate: " + (next === "auto" ? "auto (30/60 by machine)" : next + " fps"));
      }
    }

    // ---------------------------------------------------------------------------------------
    // frame loop
    // ---------------------------------------------------------------------------------------
    _loop(ts) {
      this._raf = null;
      if (!this.visible || !this.clock.running) {
        return;
      }
      this.scheduler.tick(this.clock);
      if (this.recorder.active) {
        const pass = this.clock.pass();
        if (pass > this._recPass) {
          this._recPass = pass;
          this._commitChunk(this.recorder.takeChunk());
        }
      }
      if (this.governor.shouldRender(ts)) {
        const t0 = nowMs();
        this._drawFrame(false);
        this.governor.reportWork(nowMs() - t0, ts);
      }
      this._raf = global.requestAnimationFrame((t) => this._loop(t));
    }

    _pendingNotes() {
      const session = this.session;
      const out = {};
      if (!session) {
        return out;
      }
      const tpb = session.ticks_per_beat;
      const loop = session.loop_ticks;
      const add = (trackId, n) => {
        const start = ((Math.round(n.start * tpb) % loop) + loop) % loop;
        (out[trackId] = out[trackId] || []).push({ pitch: n.pitch, startTick: start, durTicks: Math.min(loop - start, Math.max(1, Math.round(n.duration * tpb))) });
      };
      if (this.recorder.active && this._recTrackId) {
        this.recorder.pending(this.clock.absoluteBeats()).forEach((n) => add(this._recTrackId, n));
      }
      this.inflight.forEach((item) => item.notes.forEach((n) => add(item.trackId, n)));
      return out;
    }

    _drawFrame(force) {
      const session = this.session;
      if (!session || !this.visible) {
        return;
      }
      const tpb = session.ticks_per_beat;
      const posBeats = this.clock.position();
      const posTicks = posBeats * tpb;
      const pending = this._pendingNotes();
      this.lanes.drawOverlay(posTicks, pending);
      this.roll.drawOverlay(posTicks, pending[this.studio.selectedTrackId] || null);
      if (this.dock.tab === "chart") {
        this.highway.draw((posBeats * 60) / session.bpm, { lookaheadSec: 2.0 });
      } else if (this.dock.tab === "mixer" && this.synth && this.synth.meter) {
        this.dock.updateMeters((key) => (key === "__master" ? 0 : this.synth.meter(key)));
      }
      const now = nowMs();
      if (force || now - this._lastReadout > 100) {
        this._lastReadout = now;
        const beatUnit = 4 / session.time_signature[1];
        const beatsPerBar = session.time_signature[0] * beatUnit;
        const bar = Math.floor(posBeats / beatsPerBar) + 1;
        const beat = Math.floor((posBeats % beatsPerBar) / beatUnit) + 1;
        setText(this.refs.position, bar + "." + beat);
        setText(this.dock.refs.hud, this._highwayLabel ? this._highwayLabel + " · bar " + bar : "bar " + bar);
        if (force) {
          this._syncFps();
        }
      }
    }

    // ---------------------------------------------------------------------------------------
    // transport
    // ---------------------------------------------------------------------------------------
    async play() {
      const session = this.session;
      if (!session || this.clock.running || this._starting) {
        return;
      }
      const ctx = this.synth ? this.synth.ensureContext() : null;
      if (ctx) {
        this.clock.setTimeSource(() => ctx.currentTime);
        const missing = session.tracks.filter((t) => this.sampler.has(t.timbre) && !this.sampler.isReady(t.timbre));
        if (missing.length) {
          this._starting = true;
          this._banner("Loading " + missing.length + " instrument" + (missing.length > 1 ? "s" : "") + "…", "progress");
          try {
            await this._preloadInstruments(session);
          } finally {
            this._starting = false;
            this._banner("");
          }
          if (this.session !== session && this.session && this.session.id !== session.id) {
            return;
          }
        }
      }
      this.clock.configure(session.bpm, session.loop_ticks / session.ticks_per_beat);
      this._rebuildEvents();
      this.clock.start();
      this._syncBuses();
      this.scheduler.reset(this.clock);
      this.governor.invalidate();
      this.store.updateStudio({ isPlaying: true }, "studio:transport");
      if (this._raf === null && typeof global.requestAnimationFrame === "function") {
        this._raf = global.requestAnimationFrame((t) => this._loop(t));
      }
    }

    stop() {
      if (this.recorder.active) {
        this.stopRecording();
      }
      if (this._raf !== null && typeof global.cancelAnimationFrame === "function") {
        global.cancelAnimationFrame(this._raf);
      }
      this._raf = null;
      this.clock.stop();
      if (this.studio.isPlaying) {
        this.store.updateStudio({ isPlaying: false }, "studio:transport");
      }
      this._drawFrame(true);
    }

    togglePlay() {
      if (this.clock.running) {
        this.stop();
      } else {
        this.play();
      }
    }

    seekTicks(tick) {
      const session = this.session;
      if (!session) {
        return;
      }
      this.clock.seek(tick / session.ticks_per_beat);
      this.scheduler.reset(this.clock);
      this._drawFrame(true);
    }

    _playEvent(ev, when) {
      if (!this.synth) {
        return;
      }
      if (ev.click) {
        this.synth.triggerMetronome(ev.downbeat, when);
        return;
      }
      const track = this.store.getStudioTrack(ev.trackId);
      if (!track) {
        return;
      }
      this.synth.playPatch(this.patches.get(track.timbre), ev.pitch, ev.durSec, ev.velocity, { when: when, bus: track.id, sound: RSDaw.TrackSound.voiceSound(track) });
    }

    // ---------------------------------------------------------------------------------------
    // recording & live input
    // ---------------------------------------------------------------------------------------
    toggleRecord() {
      if (this.recorder.active) {
        this.stopRecording();
      } else {
        this.startRecording();
      }
    }

    async startRecording() {
      const track = this.store.getSelectedStudioTrack();
      if (!track) {
        this._banner("Select or add a track to record on.", "warn");
        return;
      }
      if (!this.clock.running) {
        await this.play();
        if (!this.clock.running) {
          return;
        }
      }
      this._recTrackId = track.id;
      this.recorder.begin(this.clock.absoluteBeats(), this.studio.recordMode);
      this._recPass = this.clock.pass();
      this.store.updateStudio({ isRecording: true }, "studio:record");
      this._status("Recording on '" + track.name + "' (" + this.studio.recordMode + ") — every loop pass becomes a take.");
    }

    stopRecording() {
      if (!this.recorder.active) {
        return;
      }
      this._commitChunk(this.recorder.end(this.clock.absoluteBeats()));
      this.store.updateStudio({ isRecording: false }, "studio:record");
    }

    _commitChunk(chunk) {
      if (!chunk || !this._recTrackId) {
        return;
      }
      const trackId = this._recTrackId;
      const item = { trackId: trackId, notes: chunk.notes };
      this.inflight.push(item);
      const body = { notes: chunk.notes, mode: chunk.mode, units: "beats" };
      if (this.studio.quantizeOnRecord) {
        body.quantize = this.grooveSettings();
      }
      this._enqueue("Record", () => this.api.record(this.session, trackId, body)).then(() => {
        this.inflight = this.inflight.filter((x) => x !== item);
        this._drawFrame(true);
      });
    }

    /** A live key goes down (computer keyboard or MIDI): hold a voice, record, remember for Capture. */
    noteOn(pitch, velocity) {
      const vel = velocity || this.studio.velocity;
      const prev = this._voices.get(pitch);
      if (prev && prev.release) {
        prev.release();
      }
      this._voices.set(pitch, this._startVoice(pitch, vel));
      const beat = this.clock.absoluteBeats();
      if (this.recorder.active) {
        this.recorder.noteOn(pitch, vel, beat);
      } else if (this.clock.running) {
        this._capture.push({ pitch: pitch, velocity: vel, start: beat, end: null });
        this._trimCapture(beat);
      }
    }

    noteOff(pitch) {
      const voice = this._voices.get(pitch);
      this._voices.delete(pitch);
      if (voice && voice.release) {
        voice.release();
      }
      const beat = this.clock.absoluteBeats();
      if (this.recorder.active) {
        this.recorder.noteOff(pitch, beat);
      }
      for (let i = this._capture.length - 1; i >= 0; i -= 1) {
        const n = this._capture[i];
        if (n.pitch === pitch && n.end === null) {
          n.end = beat;
          break;
        }
      }
    }

    /** Start a held voice on the selected track (released by noteOff). */
    _startVoice(pitch, velocity) {
      const track = this.store.getSelectedStudioTrack();
      if (!this.synth || !track) {
        return null;
      }
      const ctx = this.synth.ensureContext();
      if (this.sampler.has(track.timbre) && !this.sampler.isReady(track.timbre)) {
        this.sampler.load(ctx, track.timbre).catch(() => null);
      }
      this.synth.bus(track.id, this._busSettings(track, true));
      return this.synth.playPatch(this.patches.get(track.timbre), pitch, 0.45, velocity, {
        bus: track.id,
        sound: RSDaw.TrackSound.voiceSound(track),
        hold: true,
      });
    }

    _trimCapture(beat) {
      const keep = 2 * (this.clock.loopBeats || 16);
      this._capture = this._capture.filter((n) => n.start >= beat - keep);
    }

    /** Capture: turn what was just played over the running loop (not recording) into a take. */
    captureTake() {
      const session = this.session;
      const track = this.store.getSelectedStudioTrack();
      if (!session || !track) {
        this._banner("Select a track to capture onto.", "warn");
        return null;
      }
      const loopBeats = session.loop_ticks / session.ticks_per_beat;
      const now = this.clock.absoluteBeats();
      const recent = this._capture.filter((n) => n.start >= now - loopBeats && n.start <= now);
      if (recent.length === 0) {
        this._banner("Nothing to capture — play along with the loop first (no need to arm recording).", "warn");
        return null;
      }
      const notes = recent.map((n) => {
        const pos = ((n.start % loopBeats) + loopBeats) % loopBeats;
        const dur = Math.max(0.05, Math.min(loopBeats, (n.end === null ? now : n.end) - n.start));
        return [n.pitch, Math.round(pos * 1000) / 1000, Math.round(dur * 1000) / 1000, n.velocity];
      });
      this._capture = this._capture.filter((n) => recent.indexOf(n) < 0);
      const body = { notes: notes, mode: "overdub", units: "beats", take_name: "Capture" };
      if (this.studio.quantizeOnRecord) {
        body.quantize = this.grooveSettings();
      }
      this._status("Captured " + notes.length + " note" + (notes.length > 1 ? "s" : "") + " onto '" + track.name + "'.");
      return this._enqueue("Capture", () => this.api.record(this.session, track.id, body));
    }


    /** Play one note on the selected track's instrument, through its mixer channel. */
    _audition(pitch, velocity) {
      const track = this.store.getSelectedStudioTrack();
      if (!this.synth || !track) {
        return;
      }
      const ctx = this.synth.ensureContext();
      if (this.sampler.has(track.timbre) && !this.sampler.isReady(track.timbre)) {
        this.sampler.load(ctx, track.timbre).catch(() => null);
      }
      this.synth.bus(track.id, this._busSettings(track, true));
      this.synth.playPatch(this.patches.get(track.timbre), pitch, 0.45, velocity || this.studio.velocity, { bus: track.id, sound: RSDaw.TrackSound.voiceSound(track) });
    }

    _auditionChord(chord) {
      if (!this.synth || !chord) {
        return;
      }
      const ctx = this.synth.ensureContext();
      const when = ctx ? ctx.currentTime + 0.02 : 0;
      (chord.voicing || []).forEach((p, i) => this.synth.triggerNote(p, 1.1, 92, "epiano", { when: when + i * 0.012 }));
      if (chord.bass_pitch !== null && chord.bass_pitch !== undefined) {
        this.synth.triggerNote(chord.bass_pitch, 1.1, 90, "bass_finger", { when: when });
      }
    }

    /** Audition a library instrument: a short phrase in its own range (or a beat for kits). */
    async auditionPreset(preset) {
      if (!this.synth || !preset) {
        return;
      }
      const ctx = this.synth.ensureContext();
      try {
        await this.sampler.load(ctx, preset.id);
      } catch (err) {
        this._banner("Could not load " + preset.name + ": " + err.message, "error");
        return;
      }
      const patch = this.patches.get(preset.id) || { id: preset.id, engine: "library", library_id: preset.id };
      const bus = "audition";
      const c = preset.controls || {};
      this.synth.bus(bus, { gain: 0.9, pan: 0, reverb: c.reverb || 0, chorus: c.chorus || 0 });
      const t0 = ctx.currentTime + 0.03;
      const sampler = preset.sampler || {};
      if (sampler.kit) {
        [[36, 0], [42, 0.2], [38, 0.4], [42, 0.6], [36, 0.8], [36, 0.9], [38, 1.2], [46, 1.4]].forEach((hit) =>
          this.synth.playPatch(patch, hit[0], 0.2, 100, { when: t0 + hit[1], bus: bus })
        );
        return;
      }
      const roots = (sampler.zones || []).map((z) => z.root).sort((a, b) => a - b);
      const mid = roots.length ? roots[Math.floor(roots.length / 2)] : 60;
      const base = mid - (mid % 12); // a C near the middle of the instrument's range
      [0, 4, 7, 12].forEach((semi, i) => this.synth.playPatch(patch, base + semi, 0.28, 96, { when: t0 + i * 0.22, bus: bus }));
      [0, 4, 7].forEach((semi) => this.synth.playPatch(patch, base + semi, 1.0, 90, { when: t0 + 0.95, bus: bus }));
      this._status(preset.name + " — " + (preset.description || preset.family));
    }

    /** Preview a riff on its own instrument at the session tempo (once; click again to stop). */
    async previewLoop(riff, transpose) {
      this._stopLoopPreview();
      if (!this.synth) {
        return;
      }
      const ctx = this.synth.ensureContext();
      const pattern = riff.pattern;
      try {
        await this.sampler.load(ctx, pattern.preset);
      } catch (err) {
        this._banner("Could not load the loop instrument: " + err.message, "error");
        return;
      }
      const patch = this.patches.get(pattern.preset) || { id: pattern.preset, engine: "library", library_id: pattern.preset };
      const bpm = this.session ? this.session.bpm : pattern.bpm;
      const beatSec = 60 / bpm;
      this._previewBus += 1;
      const bus = "loop-preview-" + this._previewBus;
      const lc = (this.libraryIndex.get(pattern.preset) || {}).controls || {};
      this.synth.bus(bus, { gain: 0.85, pan: 0, reverb: lc.reverb || 0, chorus: lc.chorus || 0 });
      this._previewKey = bus;
      const swing = Math.min(0.75, 0.5 + (pattern.swing || 0) / 2);
      const warp = (beat) => {
        const pair = Math.floor(beat);
        const p = beat - pair;
        return pair + (p <= 0.5 ? p * 2 * swing : swing + (p - 0.5) * 2 * (1 - swing));
      };
      const t0 = ctx.currentTime + 0.05;
      const passes = pattern.bars === 1 ? 2 : 1;
      const length = pattern.bars * pattern.beats;
      for (let k = 0; k < passes; k += 1) {
        pattern.notes.forEach((n) => {
          const pitch = pattern.drums ? n.m : pattern.root + n.m + (transpose || 0);
          const start = k * length + (swing > 0.5 ? warp(n.t) : n.t);
          this.synth.playPatch(patch, pitch, n.d * beatSec, Math.round((n.v || 0.8) * 127), { when: t0 + start * beatSec, bus: bus });
        });
      }
      this.browser.setPlaying(riff.id);
      this._previewTimer = global.setTimeout(() => this._stopLoopPreview(), (passes * length * beatSec + 0.4) * 1000);
    }

    _stopLoopPreview() {
      if (this._previewTimer) {
        global.clearTimeout(this._previewTimer);
        this._previewTimer = null;
      }
      if (this._previewKey && this.synth && this.synth.setBus) {
        this.synth.setBus(this._previewKey, { gain: 0 }); // silences everything already scheduled
        this._previewKey = null;
      }
      if (this.browser) {
        this.browser.setPlaying(null);
      }
    }

    /** Connect / disconnect MIDI keyboards (shared RSDaw.WebMidiInput; hot-plug aware). */
    async toggleMidi() {
      if (!this.midi) {
        return;
      }
      if (this.midi.enabled) {
        this.midi.disable();
        return;
      }
      const st = await this.midi.enable();
      if (st.state === "unsupported") {
        this._banner("Web MIDI is not available in this browser — use the computer keyboard.", "warn");
      } else if (st.state === "blocked") {
        this._banner("MIDI access was not granted.", "warn");
      } else if (st.state === "no-devices") {
        this._banner("No MIDI keyboard found — plug one in; it connects automatically.", "warn");
      } else {
        this._status("MIDI: " + st.inputs.join(", ") + " — play to audition, R to record.");
      }
    }

    _onMidi(ev) {
      if (ev.type === "status") {
        this.store.updateStudio({ midiStatus: this.midi.label() }, "studio:midi");
        if (ev.state !== "on") {
          this._releaseAll();
        }
        return;
      }
      if (!this.visible || this.store.getState().route !== "studio") {
        return; // another view (the Jam room) owns the keyboard right now
      }
      if (this.timbreEditor && this.timbreEditor.open) {
        if (ev.type === "noteon") {
          this.timbreEditor.noteOn(ev.pitch, ev.velocity);
        } else if (ev.type === "noteoff") {
          this.timbreEditor.noteOff(ev.pitch);
        }
        return; // the sound editor is auditioning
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

    _releaseAll() {
      Array.from(this._voices.keys()).forEach((pitch) => this.noteOff(pitch));
      if (this.sustain) {
        this.sustain.reset();
      }
    }

    _isTyping(ev) {
      const tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      return tag === "input" || tag === "select" || tag === "textarea" || (ev.target && ev.target.isContentEditable);
    }

    _onKeyDown(ev) {
      if (!this.visible || this.store.getState().route !== "studio" || this._isTyping(ev) || !this.session) {
        return;
      }
      if (ev.target && ev.target.getAttribute && ev.target.getAttribute("role") === "separator") {
        return; // arrow keys resize the focused splitter
      }
      if (this.timbreEditor && this.timbreEditor.open) {
        // The sound editor is open: the note keys audition it; Studio shortcuts are paused.
        if (Object.prototype.hasOwnProperty.call(KEYMAP, ev.code) && !ev.repeat && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
          ev.preventDefault();
          const pitch = Math.min(127, (this.studio.octave + 1) * 12 + KEYMAP[ev.code]);
          this._heldKeys.set(ev.code, pitch);
          this.timbreEditor.noteOn(pitch, this.studio.velocity);
        }
        return;
      }
      const mod = ev.ctrlKey || ev.metaKey;
      if (mod && ev.code === "KeyZ") {
        ev.preventDefault();
        if (ev.shiftKey) {
          this.redo();
        } else {
          this.undo();
        }
        return;
      }
      if (mod && ev.code === "KeyY") {
        ev.preventDefault();
        this.redo();
        return;
      }
      if (mod || ev.altKey) {
        return;
      }
      if (ev.code === "Space") {
        ev.preventDefault();
        this.togglePlay();
      } else if (ev.code === "KeyR" && !ev.repeat) {
        this.toggleRecord();
      } else if (ev.code === "KeyM" && !ev.repeat) {
        this.store.updateStudio({ metronome: !this.studio.metronome }, "studio:metronome");
      } else if (ev.code === "KeyZ" || ev.code === "KeyX") {
        const octave = Math.max(0, Math.min(8, this.studio.octave + (ev.code === "KeyX" ? 1 : -1)));
        this.store.updateStudio({ octave: octave }, "studio:octave");
      } else if (ev.code === "Delete" || ev.code === "Backspace") {
        if (this.roll.deleteSelected()) {
          ev.preventDefault();
        }
      } else if (ev.code === "Escape") {
        if (this.recorder.active) {
          this.stopRecording();
        }
        this._stopLoopPreview();
      } else if (Object.prototype.hasOwnProperty.call(KEYMAP, ev.code) && !ev.repeat) {
        ev.preventDefault();
        const pitch = Math.min(127, (this.studio.octave + 1) * 12 + KEYMAP[ev.code]);
        this._heldKeys.set(ev.code, pitch);
        this.noteOn(pitch, this.studio.velocity);
      }
    }

    _onKeyUp(ev) {
      const pitch = this._heldKeys.get(ev.code);
      if (pitch !== undefined) {
        this._heldKeys.delete(ev.code);
        if (this.timbreEditor && this.timbreEditor.open) {
          this.timbreEditor.noteOff(pitch);
        }
        this.noteOff(pitch);
      }
    }

    // ---------------------------------------------------------------------------------------
    // actions
    // ---------------------------------------------------------------------------------------
    selectTrack(trackId) {
      if (trackId === this.studio.selectedTrackId) {
        return;
      }
      if (this.recorder.active) {
        this.stopRecording();
      }
      const track = this.store.getStudioTrack(trackId);
      this.store.updateStudio({ selectedTrackId: trackId, octave: this._octaveFor(track) }, "studio:select");
    }

    /** Computer-keyboard octave per track: drums/bass start at C2 (A = kick, S = snare, T = hat). */
    _octaveFor(track) {
      if (!track) {
        return this.studio.octave;
      }
      return track.family === "drums" || track.family === "bass" ? 2 : 4;
    }

    undo() {
      if (this.session && this.session.history.can_undo) {
        this._enqueue("Undo", () => this.api.undo(this.session)).then((res) => res && this._status("Undid: " + res.undone));
      }
    }

    redo() {
      if (this.session && this.session.history.can_redo) {
        this._enqueue("Redo", () => this.api.redo(this.session)).then((res) => res && this._status("Redid: " + res.redone));
      }
    }

    insertProgression(spec) {
      return this._enqueue("Add progression", () => this.api.insertProgression(this.session, spec)).then((res) => {
        if (res) {
          this.selectTrack(res.track_ids[0]);
          this._status("Added " + res.progression.symbols.join(" – ") + " as " + res.track_ids.length + " track(s).");
        }
      });
    }

    addInstrumentTrack(preset) {
      if (!this.session) {
        return null;
      }
      return this._enqueue("Add track", () => this.api.addTrack(this.session, { timbre: preset.id, name: preset.name })).then((res) => {
        if (res) {
          this.selectTrack(res.track_id);
          this._status("Added a " + preset.name + " track — record with R or draw notes in the piano roll.");
        }
      });
    }

    useInstrument(preset) {
      const track = this.store.getSelectedStudioTrack();
      if (!track) {
        this._banner("Select a track first, or press + to add a new one.", "warn");
        return null;
      }
      // Auto-named tracks follow their instrument; names the user typed are kept.
      const fields = { timbre: preset.id };
      if (track.name === this._instrumentName(track.timbre)) {
        fields.name = preset.name;
      }
      return this._enqueue("Change instrument", () => this.api.updateTrack(this.session, track.id, fields)).then(
        (res) => res && this._status("'" + track.name + "' now plays " + preset.name + ".")
      );
    }

    addLoop(riff, transpose) {
      if (!this.session) {
        return null;
      }
      this._stopLoopPreview();
      return this._enqueue("Add loop", () => this.api.mutate(this.session, "POST", "/loops", { loop_id: riff.id, transpose: transpose || 0 })).then((res) => {
        if (res) {
          this.selectTrack(res.track_id);
          this._status("Added the loop '" + riff.name + "'" + (transpose ? " (" + (transpose > 0 ? "+" : "") + transpose + " st)" : "") + ".");
        }
      });
    }

    _revealInstrument(trackId) {
      const track = this.store.getStudioTrack(trackId);
      if (!track) {
        return;
      }
      this.selectTrack(trackId);
      if (!this.browser.reveal(track.timbre)) {
        this.browser.setTab("instruments");
        this._banner("'" + this._instrumentName(track.timbre) + "' is a built-in synth voice — pick a library instrument and press ⇄.", "warn");
      }
    }

    _toggleTrack(trackId, field) {
      const track = this.store.getStudioTrack(trackId);
      if (!track) {
        return;
      }
      const fields = {};
      fields[field] = !track[field];
      this._enqueue("Update track", () => this.api.updateTrack(this.session, trackId, fields));
    }

    _commitNotes(notes) {
      const track = this.store.getSelectedStudioTrack();
      if (!track) {
        return;
      }
      this._enqueue("Edit notes", () => this.api.setNotes(this.session, track.id, notes));
    }

    applyGroove() {
      const targets = this._grooveTargets().filter((t) => t.notes.length > 0);
      if (targets.length === 0) {
        return;
      }
      const settings = this.grooveSettings();
      targets.forEach((track) => {
        this._enqueue("Quantize", () => this.api.quantize(this.session, track.id, settings));
      });
      this._queue.then(() => {
        this.store.updateStudio({ groove: Object.assign({}, this.studio.groove, { active: false }) }, "studio:groove");
        this._status("Applied " + settings.grid + " grid, " + Math.round(settings.swing * 100) + "% swing to " + targets.length + " track(s).");
      });
    }

    /** Tracks in the groove scope whose notes play away from their raw (as-played) timing. */
    _restoreTargets() {
      const session = this.session;
      if (!session) {
        return [];
      }
      const scope = this.studio.groove.scope === "all" ? session.tracks : session.tracks.filter((t) => t.id === this.studio.selectedTrackId);
      return scope.filter((t) => RSDaw.Groove.isQuantized(t.notes));
    }

    restoreTiming() {
      const targets = this._restoreTargets();
      if (targets.length === 0) {
        this._status("Nothing to restore: the notes already play as recorded.");
        return;
      }
      targets.forEach((track) => {
        this._enqueue("Restore timing", () => this.api.restoreTiming(this.session, track.id));
      });
      this._queue.then(() => {
        this.store.updateStudio({ groove: Object.assign({}, this.studio.groove, { active: false }) }, "studio:groove");
        this._status("Restored the played timing on " + targets.length + " track(s).");
      });
    }

    _setGroove(patch) {
      const groove = Object.assign({}, this.studio.groove, patch, { active: true });
      this.store.updateStudio({ groove: groove }, "studio:groove");
    }

    openInHighway() {
      const chart = this.previewChart();
      if (!chart || !(chart.arrangements || []).length) {
        this._banner("Add notes on a guitar or bass track first — charts show fretted parts.", "warn");
        return;
      }
      this.stop();
      const track = this._highwayTrack();
      const idx = Math.max(0, chart.arrangements.findIndex((a) => track && a.track_index === this.session.tracks.indexOf(track) + 1));
      this.openChartInHighway(chart, idx);
    }

    async exportWav(loops) {
      const session = this.session;
      if (!session || this._exporting) {
        return;
      }
      this._exporting = true;
      this._banner("Rendering the mixdown with the real samples…", "progress");
      try {
        await this._customSamplesReady(session);
        const result = await RSDaw.StudioExporter.renderSessionWav(session, { patches: this.patches, sampler: this.sampler, samplesFrom: this.synth, loops: loops });
        RSDaw.StudioExporter.downloadBlob(result.wav, session.title.replace(/[^\w\- ]+/g, "").trim().replace(/\s+/g, "-") + ".wav", "audio/wav");
        this._banner("Exported " + result.seconds.toFixed(1) + " s WAV (peak " + (20 * Math.log10(Math.max(1e-6, result.peak))).toFixed(1) + " dBFS).", "ok");
        this.lastExport = { seconds: result.seconds, peak: result.peak, bytes: result.wav.byteLength };
      } catch (err) {
        this._banner("Export failed: " + err.message, "error");
      } finally {
        this._exporting = false;
      }
    }

    /** Wait until every imported (custom sample) timbre the session uses is decoded. */
    _customSamplesReady(session) {
      if (!this.synth || !this.synth.whenSampleReady) {
        return Promise.resolve();
      }
      const ids = new Set();
      session.tracks.forEach((t) => {
        const p = this.patches.get(t.timbre);
        if (p && p.engine === "sample" && p.sample_id) {
          ids.add(p.sample_id);
        }
      });
      return Promise.all(Array.from(ids).map((id) => this.synth.whenSampleReady(id)));
    }

    _closeMenus() {
      this.root.querySelectorAll("details.menu[open]").forEach((d) => {
        d.open = false;
      });
    }

    _onClick(ev) {
      if (!ev.target.closest("details.menu")) {
        this._closeMenus();
      }
      const el = ev.target.closest("[data-action], [data-track-action]");
      if (!el) {
        const header = ev.target.closest(".st-track[data-track-id]");
        if (header) {
          this.selectTrack(header.getAttribute("data-track-id"));
        }
        return;
      }
      const trackEl = ev.target.closest(".st-track[data-track-id]");
      const trackAction = el.getAttribute("data-track-action");
      if (trackAction && trackEl) {
        const trackId = trackEl.getAttribute("data-track-id");
        const track = this.store.getStudioTrack(trackId);
        if (trackAction === "mute" || trackAction === "solo") {
          el.classList.toggle("on", !track[trackAction]); // optimistic
          this._toggleTrack(trackId, trackAction);
        } else if (trackAction === "remove") {
          if (!global.confirm || global.confirm("Delete track '" + track.name + "'? (Undo restores it.)")) {
            this._enqueue("Delete track", () => this.api.removeTrack(this.session, trackId));
          }
        } else if (trackAction === "instrument") {
          this._revealInstrument(trackId);
        } else {
          this.selectTrack(trackId);
        }
        return;
      }
      const action = el.getAttribute("data-action");
      if (!action || el.closest(".panel-dock") || el.closest(".st-browser")) {
        return; // the dock and the browser handle their own buttons
      }
      const session = this.session;
      if (el.classList.contains("menu-item")) {
        this._closeMenus();
      }
      if (action === "play") {
        this.togglePlay();
      } else if (action === "record") {
        this.toggleRecord();
      } else if (action === "metronome") {
        this.store.updateStudio({ metronome: !this.studio.metronome }, "studio:metronome");
      } else if (action === "undo") {
        this.undo();
      } else if (action === "redo") {
        this.redo();
      } else if (action === "add-track") {
        this.browser.setTab("instruments");
        if (this.browser.refs.search) {
          this.browser.refs.search.focus();
        }
        this._banner("Pick an instrument in the library and press + to add it as a track.", "ok");
      } else if (action === "groove-apply") {
        this.applyGroove();
      } else if (action === "restore-timing") {
        this.restoreTiming();
      } else if (action === "groove-reset") {
        this.store.updateStudio({ groove: Object.assign({}, this.studio.groove, { active: false }) }, "studio:groove");
      } else if (action === "midi") {
        this.toggleMidi();
      } else if (action === "capture") {
        this.captureTake();
      } else if (action === "export-wav") {
        this.exportWav(Number(el.getAttribute("data-loops")) || 1);
      } else if (action === "open-demo") {
        this.openDemo(el.getAttribute("data-demo"));
      } else if (action === "new-session") {
        this.stop();
        this.createSession({ title: "Session " + (this.studio.sessions.length + 1), bpm: session ? session.bpm : 100, loop_bars: 4 }).catch((err) =>
          this._banner(err.message, "error")
        );
      } else if (action === "new-starter") {
        this.stop();
        this.createStarterSession();
      } else if (action === "delete-session" && session) {
        if (!global.confirm || global.confirm("Delete session '" + session.title + "' permanently?")) {
          this.stop();
          this.api
            .deleteSession(session.id)
            .then(() => {
              const rest = this.studio.sessions.filter((s) => s.id !== session.id);
              this.store.updateStudio({ sessions: rest, session: null, selectedTrackId: null }, "studio:sessions");
              return rest.length ? this.loadSession(rest[rest.length - 1].id) : this.openDemo(FIRST_RUN_DEMO);
            })
            .catch((err) => this._banner(err.message, "error"));
        }
      }
    }

    _onChange(ev) {
      const el = ev.target;
      const r = this.refs;
      const session = this.session;
      const trackEl = el.closest(".st-track[data-track-id]");
      const trackAction = el.getAttribute("data-track-action");
      if (trackAction === "gain" && trackEl && session) {
        // Capture input values now: a re-render may reset the control before the queued job runs.
        const trackId = trackEl.getAttribute("data-track-id");
        const gain = Number(el.value);
        this._enqueue("Volume", () => this.api.updateTrack(this.session, trackId, { gain: gain }));
        return;
      }
      if (el === r.sessionSelect) {
        this.stop();
        this.loadSession(el.value);
      } else if (el === r.titleInput && session && el.value.trim() && el.value.trim() !== session.title) {
        const title = el.value.trim();
        this._enqueue("Rename session", () => this.api.updateSettings(this.session, { title: title }));
      } else if (el === r.meter && session) {
        const parts = el.value.split("/").map(Number);
        this._enqueue("Meter", () => this.api.updateSettings(this.session, { time_signature: parts }));
      } else if (el === r.recordMode) {
        this.store.updateStudio({ recordMode: el.value }, "studio:record-mode");
      } else if (el === r.loopBars && session) {
        const bars = Number(el.value);
        this._enqueue("Loop length", () => this.api.updateSettings(this.session, { loop_bars: bars }));
      } else if (el === r.bpm && session) {
        const bpm = Math.max(20, Math.min(400, Number(el.value) || session.bpm));
        this._enqueue("Tempo", () => this.api.updateSettings(this.session, { bpm: bpm }));
      } else if (el === r.grooveGrid) {
        this._setGroove({ grid: el.value });
      } else if (el === r.grooveScope) {
        this._setGroove({ scope: el.value });
      } else if (el === r.qrec) {
        this.store.updateStudio({ quantizeOnRecord: el.checked }, "studio:qrec");
      }
    }

    _onInput(ev) {
      const el = ev.target;
      const r = this.refs;
      if (el === r.swing) {
        setText(r.swingOut, el.value + "%");
        this._setGroove({ swing: Number(el.value) / 100 });
      } else if (el === r.strength) {
        setText(r.strengthOut, el.value + "%");
        this._setGroove({ strength: Number(el.value) / 100 });
      } else if (el === r.velocity) {
        this.store.updateStudio({ velocity: Number(el.value) }, "studio:velocity");
      } else if (el.getAttribute("data-track-action") === "gain") {
        this._liveTrack(el.closest("[data-track-id]").getAttribute("data-track-id"), { gain: Number(el.value) });
      }
    }

    _onDblClick(ev) {
      const nameEl = ev.target.closest(".st-track-name");
      if (!nameEl || !this.session) {
        return;
      }
      const trackId = nameEl.closest("[data-track-id]").getAttribute("data-track-id");
      const input = global.document.createElement("input");
      input.className = "mini-input rename";
      input.value = nameEl.textContent;
      input.maxLength = 80;
      nameEl.replaceWith(input);
      input.focus();
      input.select();
      let done = false;
      const finish = (save) => {
        if (done) {
          return;
        }
        done = true;
        const value = input.value.trim();
        if (save && value && value !== nameEl.textContent) {
          this._enqueue("Rename track", () => this.api.updateTrack(this.session, trackId, { name: value }));
        } else {
          input.replaceWith(nameEl);
        }
      };
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          finish(true);
        } else if (e.key === "Escape") {
          finish(false);
        }
      });
      input.addEventListener("blur", () => finish(true));
    }
  }

  RSDaw.StudioView = StudioView;
  RSDaw.STUDIO_TRACK_COLORS = TRACK_COLORS;
  RSDaw.studioTrackColor = trackColor;
})(typeof window !== "undefined" ? window : globalThis);
