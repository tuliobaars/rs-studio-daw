/* RS Studio DAW — Custom sound (timbre) editor: import a recording and play it as an instrument
 *
 * Import WAV / MP3 / M4A / OGG / FLAC files: the browser decodes them offline (decodeAudioData);
 * if it cannot (e.g. AAC in some builds) the local server decodes them instead. The editor shows
 * the waveform, detects the root note (YIN pitch detection; override with the note menu), sets
 * sustain-loop points (drag the markers or "Auto"), and shapes the sound: engine/waveform, ADSR,
 * low-pass cutoff + resonance, drive, gain, velocity response, pitch tracking, one-shot. Every
 * change is heard immediately on the mini keyboard (or a MIDI keyboard) through the same synth
 * as playback. Saving uploads a mono 16-bit WAV (POST /api/samples) and the patch (POST
 * /api/timbres); patches can be exported/imported as JSON (with the sample embedded).
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const PREVIEW_SAMPLE = "__timbre_preview__";
  const MAX_SECONDS = 30; // server limit (rs_daw.audio.MAX_SAMPLE_SECONDS)
  const BUNDLE_FORMAT = "rs-daw-timbre/1";
  const WAVEFORMS = ["sine", "triangle", "saw", "square", "epiano", "bass_finger"];
  const FAMILIES = [["custom", "Keys / other"], ["guitar", "Guitar (fretboard chart)"], ["bass", "Bass (fretboard chart)"], ["drums", "Drums (channel 10)"]];

  function esc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function midiName(pitch) {
    return NOTE_NAMES[((pitch % 12) + 12) % 12] + (Math.floor(pitch / 12) - 1);
  }

  function slugify(text) {
    const s = String(text || "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 40);
    return /^[a-z0-9]/.test(s) ? s : "sound" + (s ? "-" + s : "");
  }

  // ------------------------------------------------------------------------------------------
  // DSP helpers (pure; unit-tested in node)
  // ------------------------------------------------------------------------------------------
  /** Average all channels of an AudioBuffer-like ({numberOfChannels, getChannelData}) to mono. */
  function downmix(buffer) {
    const n = buffer.length;
    const chans = buffer.numberOfChannels;
    if (chans === 1) {
      return new Float32Array(buffer.getChannelData(0));
    }
    const out = new Float32Array(n);
    for (let c = 0; c < chans; c += 1) {
      const data = buffer.getChannelData(c);
      for (let i = 0; i < n; i += 1) {
        out[i] += data[i] / chans;
      }
    }
    return out;
  }

  /** YIN fundamental estimate on one window; returns {freq, clarity} or null. */
  function yin(data, start, size, sampleRate, minHz, maxHz) {
    const minTau = Math.max(2, Math.floor(sampleRate / maxHz));
    const maxTau = Math.min(Math.floor(size / 2), Math.ceil(sampleRate / minHz));
    if (maxTau <= minTau + 2 || start + size > data.length) {
      return null;
    }
    const w = size - maxTau;
    const d = new Float32Array(maxTau + 1);
    for (let tau = 1; tau <= maxTau; tau += 1) {
      let sum = 0;
      for (let i = 0; i < w; i += 1) {
        const diff = data[start + i] - data[start + i + tau];
        sum += diff * diff;
      }
      d[tau] = sum;
    }
    // cumulative mean normalized difference
    const cmnd = new Float32Array(maxTau + 1);
    cmnd[0] = 1;
    let running = 0;
    for (let tau = 1; tau <= maxTau; tau += 1) {
      running += d[tau];
      cmnd[tau] = running > 0 ? (d[tau] * tau) / running : 1;
    }
    let best = -1;
    for (let tau = minTau; tau <= maxTau; tau += 1) {
      if (cmnd[tau] < 0.15) {
        while (tau + 1 <= maxTau && cmnd[tau + 1] < cmnd[tau]) {
          tau += 1;
        }
        best = tau;
        break;
      }
    }
    if (best < 0) {
      let min = Infinity;
      for (let tau = minTau; tau <= maxTau; tau += 1) {
        if (cmnd[tau] < min) {
          min = cmnd[tau];
          best = tau;
        }
      }
      if (min > 0.35) {
        return null;
      }
    }
    // parabolic interpolation around the dip
    let tauF = best;
    if (best > 1 && best < maxTau) {
      const a = cmnd[best - 1];
      const b = cmnd[best];
      const c = cmnd[best + 1];
      const den = a - 2 * b + c;
      if (den !== 0) {
        tauF = best + (0.5 * (a - c)) / den;
      }
    }
    return { freq: sampleRate / tauF, clarity: Math.max(0, Math.min(1, 1 - cmnd[best])) };
  }

  /**
   * Root-note detection: YIN on a few windows after the attack, median frequency.
   * Returns {midi, freq, cents, confidence} or null for unpitched / silent material.
   */
  function detectPitch(data, sampleRate) {
    const n = data.length;
    if (n < 2048) {
      return null;
    }
    let peak = 0;
    let peakAt = 0;
    for (let i = 0; i < n; i += 1) {
      const v = Math.abs(data[i]);
      if (v > peak) {
        peak = v;
        peakAt = i;
      }
    }
    if (peak < 1e-3) {
      return null;
    }
    const size = Math.min(4096, Math.pow(2, Math.floor(Math.log2(Math.min(n, Math.round(sampleRate * 0.09))))));
    const startMin = Math.min(n - size, peakAt + Math.round(sampleRate * 0.03));
    const results = [];
    for (let k = 0; k < 5; k += 1) {
      const start = Math.max(0, Math.min(n - size, startMin + Math.round(k * sampleRate * 0.06)));
      const r = yin(data, start, size, sampleRate, 30, 2000);
      if (r && r.clarity > 0.5) {
        results.push(r);
      }
    }
    if (results.length === 0) {
      return null;
    }
    results.sort((a, b) => a.freq - b.freq);
    const med = results[Math.floor(results.length / 2)];
    const exact = 69 + 12 * Math.log2(med.freq / 440);
    const midi = Math.max(0, Math.min(127, Math.round(exact)));
    const confidence = (results.length / 5) * results.reduce((s, r) => s + r.clarity, 0) / results.length;
    return { midi: midi, freq: med.freq, cents: Math.round((exact - midi) * 100), confidence: Math.round(confidence * 100) / 100 };
  }

  function rmsAt(data, center, half) {
    let sum = 0;
    let count = 0;
    for (let i = Math.max(0, center - half); i < Math.min(data.length, center + half); i += 1) {
      sum += data[i] * data[i];
      count += 1;
    }
    return count ? Math.sqrt(sum / count) : 0;
  }

  function zeroCrossingNear(data, index, radius) {
    let best = index;
    let bestDist = Infinity;
    for (let i = Math.max(1, index - radius); i < Math.min(data.length - 1, index + radius); i += 1) {
      if (data[i - 1] <= 0 && data[i] > 0) {
        const d = Math.abs(i - index);
        if (d < bestDist) {
          bestDist = d;
          best = i;
        }
      }
    }
    return best;
  }

  /**
   * Suggest sustain-loop points [start, end) in frames: inside the sustained part of the sound
   * (after the attack, before the fade-out), both on rising zero crossings, with the end chosen
   * so the waveform continues smoothly across the loop seam. Null if too short or decaying.
   */
  function findLoopPoints(data, sampleRate) {
    const n = data.length;
    if (n < sampleRate * 0.2) {
      return null;
    }
    const hop = Math.max(64, Math.round(sampleRate * 0.01));
    const env = [];
    for (let i = 0; i < n; i += hop) {
      env.push(rmsAt(data, i, hop));
    }
    const peak = Math.max.apply(null, env);
    if (peak < 1e-3) {
      return null;
    }
    const peakIdx = env.indexOf(peak);
    let last = env.length - 1;
    while (last > peakIdx && env[last] < peak * 0.3) {
      last -= 1;
    }
    // The sustain plateau: its median level; the loop must end before the sound fades below it.
    const plateau = env.slice(peakIdx, last + 1).sort((a, b) => a - b)[Math.floor((last - peakIdx) / 2)];
    while (last > peakIdx && env[last] < plateau * 0.85) {
      last -= 1;
    }
    last = Math.max(peakIdx, last - 2);
    const susStart = Math.min(n - 1, (peakIdx + Math.round((last - peakIdx) * 0.25)) * hop);
    const susEnd = Math.min(n - 1, last * hop);
    if (susEnd - susStart < sampleRate * 0.08) {
      return null;
    }
    const start = zeroCrossingNear(data, susStart, Math.round(sampleRate * 0.02));
    const target = zeroCrossingNear(data, susEnd, Math.round(sampleRate * 0.02));
    // refine the end: the rising zero crossing whose following waveform best matches the start
    const win = Math.min(256, Math.round(sampleRate * 0.006));
    let bestEnd = target;
    let bestErr = Infinity;
    const radius = Math.round(sampleRate * 0.03);
    for (let i = Math.max(start + win * 4, target - radius); i < Math.min(n - win - 1, target + radius); i += 1) {
      if (!(data[i - 1] <= 0 && data[i] > 0)) {
        continue;
      }
      let err = 0;
      for (let k = 0; k < win; k += 1) {
        const diff = data[i + k] - data[start + k];
        err += diff * diff;
      }
      if (err < bestErr) {
        bestErr = err;
        bestEnd = i;
      }
    }
    if (bestEnd - start < 64) {
      return null;
    }
    return [start, bestEnd];
  }

  /** Min/max pairs per pixel column for drawing. */
  function peaks(data, columns) {
    const out = new Float32Array(columns * 2);
    const per = data.length / columns;
    for (let c = 0; c < columns; c += 1) {
      let lo = 0;
      let hi = 0;
      const a = Math.floor(c * per);
      const b = Math.min(data.length, Math.floor((c + 1) * per) + 1);
      for (let i = a; i < b; i += 1) {
        const v = data[i];
        if (v < lo) {
          lo = v;
        }
        if (v > hi) {
          hi = v;
        }
      }
      out[2 * c] = lo;
      out[2 * c + 1] = hi;
    }
    return out;
  }

  function encodeMonoWav(mono, sampleRate) {
    return RSDaw.StudioExporter.encodeWav([mono], sampleRate);
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return global.btoa(bin);
  }

  // ------------------------------------------------------------------------------------------
  // Editor
  // ------------------------------------------------------------------------------------------
  function defaultState() {
    return {
      mode: "new",
      id: "",
      idTouched: false,
      name: "",
      family: "custom",
      engine: "sample",
      waveform: "saw",
      root: 60,
      detected: null,
      loopOn: false,
      loop: [0, 0], // frames
      oneShot: false,
      pitchTracking: true,
      attack: 0.005,
      decay: 0.1,
      sustain: 1.0,
      release: 0.25,
      cutoff: 20000,
      resonance: 0,
      drive: 0,
      gain: 1.0,
      velocity: 1.0,
      buffer: null, // AudioBuffer (any channel count)
      mono: null, // Float32Array
      sampleRate: 44100,
      fileName: "",
      tempSample: null, // server-decoded upload to clean up
      dirtySample: false,
    };
  }

  class TimbreEditor {
    constructor(host, deps) {
      this.host = host;
      this.deps = deps;
      this.state = defaultState();
      this.open = false;
      this._voices = new Map();
      this._drag = null;
    }

    get synth() {
      return this.deps.synth;
    }

    _ctx() {
      return this.synth ? this.synth.ensureContext() : null;
    }

    // -- lifecycle -----------------------------------------------------------------------------
    openNew() {
      this.state = defaultState();
      this._show();
      this._status("Drop an audio file (WAV, MP3, M4A, OGG, FLAC) or pick one, or start from a synth waveform.");
    }

    /** Copy a patch's settings into an editor state. */
    _applyPatchFields(st, patch) {
      st.name = patch.name || patch.id || "";
      st.family = ["custom", "guitar", "bass", "drums", "keyboard"].indexOf(patch.family) >= 0 ? (patch.family === "keyboard" ? "custom" : patch.family) : "custom";
      st.engine = patch.engine === "waveform" ? "waveform" : "sample";
      st.waveform = WAVEFORMS.indexOf(patch.waveform) >= 0 ? patch.waveform : "saw";
      const env = patch.envelope || {};
      st.attack = env.attack_sec !== undefined ? env.attack_sec : st.attack;
      st.decay = env.decay_sec !== undefined ? env.decay_sec : st.decay;
      st.sustain = env.sustain_level !== undefined ? env.sustain_level : st.sustain;
      st.release = env.release_sec !== undefined ? env.release_sec : st.release;
      st.cutoff = patch.cutoff_hz || 20000;
      st.resonance = patch.resonance || 0;
      st.drive = patch.drive || 0;
      st.gain = patch.gain === undefined ? 1 : patch.gain;
      st.velocity = patch.velocity_sensitivity === undefined ? 1 : patch.velocity_sensitivity;
      st.pitchTracking = patch.pitch_tracking !== false;
      st.oneShot = Boolean(patch.one_shot);
    }

    async openEdit(patch) {
      const st = defaultState();
      st.mode = "edit";
      st.id = patch.id;
      st.idTouched = true;
      this._applyPatchFields(st, patch);
      this.state = st;
      this._show();
      if (patch.engine === "sample" && patch.sample_id) {
        try {
          const meta = (await this.deps.api.request("GET", "/api/samples/" + encodeURIComponent(patch.sample_id))).sample;
          const resp = await global.fetch(this.deps.api.sampleWavUrl(patch.sample_id), { cache: "no-store" });
          const buffer = await this._decode(await resp.arrayBuffer());
          this._setBuffer(buffer, meta.name || patch.sample_id);
          st.root = meta.root_pitch;
          st.loopOn = meta.loop_start !== null && meta.loop_start !== undefined;
          if (st.loopOn) {
            st.loop = [meta.loop_start, meta.loop_end];
          }
          st.dirtySample = false;
          this._render();
        } catch (err) {
          this._status("Could not load the sample: " + err.message, "error");
        }
      }
    }

    close() {
      this._releaseAll();
      this.open = false;
      if (this.root) {
        this.root.hidden = true;
      }
      if (this.state.tempSample) {
        this._deleteSample(this.state.tempSample);
        this.state.tempSample = null;
      }
      if (this.deps.onClose) {
        this.deps.onClose();
      }
    }

    _show() {
      this._mount();
      this.open = true;
      this.root.hidden = false;
      this._render();
      const name = this.root.querySelector('[data-te="name"]');
      if (name && name.focus) {
        name.focus();
      }
    }

    _status(text, kind) {
      if (this.refs && this.refs.status) {
        this.refs.status.textContent = text || "";
        this.refs.status.className = "te-status" + (kind ? " " + kind : "");
      }
    }

    // -- markup --------------------------------------------------------------------------------
    _mount() {
      if (this.root) {
        return;
      }
      const doc = global.document;
      const root = doc.createElement("div");
      root.className = "te-overlay";
      root.hidden = true;
      root.setAttribute("role", "dialog");
      root.setAttribute("aria-modal", "true");
      root.setAttribute("aria-label", "Custom sound editor");
      const noteOptions = [];
      for (let p = 12; p <= 108; p += 1) {
        noteOptions.push('<option value="' + p + '">' + midiName(p) + " (" + p + ")</option>");
      }
      const slider = (key, label, min, max, step, title) =>
        '<label class="te-field" title="' + esc(title || "") + '"><span>' + label + '</span><input type="range" data-te="' + key + '" min="' + min + '" max="' + max + '" step="' + step + '"><output data-out="' + key + '"></output></label>';
      root.innerHTML =
        '<div class="te-dialog">' +
        '  <header class="te-head"><h3 data-te="title">Import sound</h3><span class="spacer"></span>' +
        '    <button type="button" class="mini-btn" data-te-act="import-json" title="Load a sound exported as JSON">Import JSON…</button>' +
        '    <button type="button" class="mini-btn" data-te-act="export-json" title="Download this sound as JSON (sample included)">Export JSON</button>' +
        '    <button type="button" class="tiny-btn te-close" data-te-act="close" aria-label="Close">&times;</button></header>' +
        '  <div class="te-body">' +
        '    <div class="te-source">' +
        '      <label class="te-drop" data-te="drop"><input type="file" data-te="file" accept=".wav,.wave,.mp3,.m4a,.aac,.mp4,.ogg,.oga,.flac,audio/*" hidden>' +
        '        <b>Drop an audio file here</b> or <u>choose a file</u><small>WAV · MP3 · M4A/AAC · OGG · FLAC — decoded on this computer</small></label>' +
        '      <input type="file" data-te="json" accept=".json,application/json" hidden>' +
        '      <div class="te-wave"><canvas data-te="canvas" height="120"></canvas><div class="te-wave-info" data-te="waveInfo">No sample loaded</div></div>' +
        "    </div>" +
        '    <div class="te-grid">' +
        '      <section><h4>Sound</h4>' +
        '        <label class="te-field"><span>Name</span><input class="mini-input" data-te="name" maxlength="80" placeholder="My sound"></label>' +
        '        <label class="te-field"><span>ID</span><input class="mini-input" data-te="id" maxlength="48" pattern="[a-z0-9][a-z0-9_-]*"></label>' +
        '        <label class="te-field"><span>Engine</span><select class="mini-select" data-te="engine"><option value="sample">Sample (the recording)</option><option value="waveform">Synth waveform</option></select></label>' +
        '        <label class="te-field" data-te-row="waveform"><span>Waveform</span><select class="mini-select" data-te="waveform">' + WAVEFORMS.map((w) => '<option value="' + w + '">' + w.replace("_", " ") + "</option>").join("") + "</select></label>" +
        '        <label class="te-field"><span>Track type</span><select class="mini-select" data-te="family">' + FAMILIES.map((f) => '<option value="' + f[0] + '">' + esc(f[1]) + "</option>").join("") + "</select></label>" +
        "      </section>" +
        '      <section data-te-row="sample"><h4>Pitch &amp; loop</h4>' +
        '        <label class="te-field"><span>Root note</span><select class="mini-select" data-te="root">' + noteOptions.join("") + '</select><button type="button" class="tiny-btn" data-te-act="detect" title="Detect the pitch of the recording">Detect</button></label>' +
        '        <div class="te-detect" data-te="detectInfo"></div>' +
        '        <label class="check"><input type="checkbox" data-te="pitchTracking"> Pitch tracking (in tune on every key)</label>' +
        '        <label class="check"><input type="checkbox" data-te="oneShot"> One-shot (play the whole sample)</label>' +
        '        <label class="check"><input type="checkbox" data-te="loopOn"> Sustain loop</label>' +
        '        <div class="te-loop"><label>Start <input class="mini-input num" type="number" step="0.001" min="0" data-te="loopStart"> s</label>' +
        '          <label>End <input class="mini-input num" type="number" step="0.001" min="0" data-te="loopEnd"> s</label>' +
        '          <button type="button" class="tiny-btn" data-te-act="auto-loop" title="Find smooth loop points in the sustain">Auto</button></div>' +
        "      </section>" +
        '      <section><h4>Envelope</h4>' +
        slider("attack", "Attack", 0, 1000, 1, "Fade-in") + slider("decay", "Decay", 0, 1000, 1, "Time to fall to the sustain level") +
        slider("sustain", "Sustain", 0, 100, 1, "Level while held") + slider("release", "Release", 0, 1000, 1, "Fade-out after the note ends") +
        "      </section>" +
        '      <section><h4>Tone</h4>' +
        slider("cutoff", "Cutoff", 0, 1000, 1, "Low-pass filter") + slider("resonance", "Resonance", 0, 100, 1, "Filter peak") +
        slider("drive", "Drive", 0, 100, 1, "Saturation") + slider("gain", "Gain", 0, 200, 1, "Output level") +
        slider("velocity", "Velocity", 0, 100, 1, "Velocity sensitivity (0 = fixed level)") +
        "      </section>" +
        "    </div>" +
        '    <div class="te-keys" data-te="keys" aria-label="Preview keyboard"></div>' +
        "  </div>" +
        '  <footer class="te-foot"><span class="te-status" data-te="status"></span><span class="spacer"></span>' +
        '    <button type="button" class="mini-btn danger" data-te-act="delete">Delete</button>' +
        '    <button type="button" class="mini-btn" data-te-act="close">Cancel</button>' +
        '    <button type="button" class="mini-btn accent" data-te-act="save">Save sound</button></footer>' +
        "</div>";
      this.host.appendChild(root);
      this.root = root;
      this.refs = {};
      root.querySelectorAll("[data-te]").forEach((el) => {
        this.refs[el.getAttribute("data-te")] = el;
      });
      this.refs.status = root.querySelector('[data-te="status"]');
      root.addEventListener("click", (ev) => this._click(ev));
      root.addEventListener("input", (ev) => this._input(ev));
      root.addEventListener("change", (ev) => this._change(ev));
      root.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") {
          ev.stopPropagation();
          this.close();
        }
      });
      const drop = this.refs.drop;
      drop.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        drop.classList.add("over");
      });
      drop.addEventListener("dragleave", () => drop.classList.remove("over"));
      drop.addEventListener("drop", (ev) => {
        ev.preventDefault();
        drop.classList.remove("over");
        const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
        if (file) {
          this.loadFile(file);
        }
      });
      this.refs.file.addEventListener("change", () => {
        const file = this.refs.file.files && this.refs.file.files[0];
        if (file) {
          this.loadFile(file);
        }
        this.refs.file.value = "";
      });
      this.refs.json.addEventListener("change", () => {
        const file = this.refs.json.files && this.refs.json.files[0];
        if (file) {
          this.importJson(file);
        }
        this.refs.json.value = "";
      });
      this._mountKeys();
      const canvas = this.refs.canvas;
      canvas.addEventListener("pointerdown", (ev) => this._wavePointer(ev, "down"));
      canvas.addEventListener("pointermove", (ev) => this._wavePointer(ev, "move"));
      canvas.addEventListener("pointerup", (ev) => this._wavePointer(ev, "up"));
    }

    _mountKeys() {
      const keys = this.refs.keys;
      keys.addEventListener("pointerdown", (ev) => {
        const key = ev.target.closest("[data-pitch]");
        if (key) {
          ev.preventDefault();
          this.noteOn(Number(key.getAttribute("data-pitch")), 100);
          key.classList.add("down");
        }
      });
      const up = (ev) => {
        const key = ev.target.closest && ev.target.closest("[data-pitch]");
        if (key) {
          this.noteOff(Number(key.getAttribute("data-pitch")));
          key.classList.remove("down");
        }
      };
      keys.addEventListener("pointerup", up);
      keys.addEventListener("pointerleave", () => this._releaseAll(), true);
    }

    _renderKeys() {
      const st = this.state;
      const center = st.engine === "sample" ? st.root : 60;
      const lo = Math.max(12, center - 12 - (((center - 12) % 12) + 12) % 12);
      let html = "";
      for (let p = lo; p < lo + 25; p += 1) {
        const black = [1, 3, 6, 8, 10].indexOf(p % 12) >= 0;
        html += '<button type="button" class="te-key' + (black ? " black" : "") + (p === center ? " root" : "") + '" data-pitch="' + p + '" title="' + midiName(p) + '">' + (p % 12 === 0 || p === center ? midiName(p) : "") + "</button>";
      }
      if (this._keysLo !== lo || this.refs.keys.childElementCount === 0 || this._keysRoot !== center) {
        this.refs.keys.innerHTML = html;
        this._keysLo = lo;
        this._keysRoot = center;
      }
    }

    // -- loading ----------------------------------------------------------------------------
    _decode(arrayBuffer) {
      const ctx = this._ctx();
      if (!ctx) {
        return Promise.reject(new Error("Web Audio is not available"));
      }
      return RSDaw.decodeAudio(ctx, arrayBuffer.slice(0));
    }

    /** Decode a picked/dropped file in the browser; fall back to the local server's decoder. */
    async loadFile(file) {
      this._status("Decoding " + file.name + "…");
      const bytes = await file.arrayBuffer();
      let buffer = null;
      try {
        buffer = await this._decode(bytes);
      } catch (err) {
        buffer = null;
      }
      if (!buffer) {
        try {
          buffer = await this._serverDecode(file, bytes);
        } catch (err) {
          this._status("Could not decode " + file.name + ": " + err.message, "error");
          return false;
        }
      }
      this._setBuffer(buffer, file.name);
      const st = this.state;
      if (!st.name) {
        st.name = file.name.replace(/\.[^.]+$/, "").replace(/[_]+/g, " ").slice(0, 80);
      }
      if (!st.idTouched && st.mode === "new") {
        st.id = slugify(st.name);
      }
      st.engine = "sample";
      this.detect();
      this._render();
      return true;
    }

    async _serverDecode(file, bytes) {
      const ext = (file.name.split(".").pop() || "").toLowerCase();
      const type = { mp3: "audio/mpeg", m4a: "audio/mp4", aac: "audio/aac", mp4: "audio/mp4", ogg: "audio/ogg", oga: "audio/ogg", flac: "audio/flac", wav: "audio/wav" }[ext] || file.type || "application/octet-stream";
      const tempId = "import-" + Date.now().toString(36);
      const res = await this.deps.api.uploadSample(tempId, bytes, { type: type, root: 60, name: file.name });
      this.state.tempSample = res.sample.id;
      const resp = await global.fetch(this.deps.api.sampleWavUrl(res.sample.id), { cache: "no-store" });
      return this._decode(await resp.arrayBuffer());
    }

    _setBuffer(buffer, fileName) {
      const st = this.state;
      st.buffer = buffer;
      st.mono = downmix(buffer);
      st.sampleRate = buffer.sampleRate;
      st.fileName = fileName || "";
      st.dirtySample = true;
      if (st.mono.length > MAX_SECONDS * st.sampleRate) {
        st.mono = st.mono.subarray(0, MAX_SECONDS * st.sampleRate);
        this._status("Trimmed to the first " + MAX_SECONDS + " s (the sample limit).", "warn");
      }
      st.loop = [Math.floor(st.mono.length * 0.5), st.mono.length];
      st.loopOn = false;
      this._registerPreview();
    }

    detect() {
      const st = this.state;
      if (!st.mono) {
        return null;
      }
      const found = detectPitch(st.mono, st.sampleRate);
      st.detected = found;
      if (found) {
        st.root = found.midi;
        st.pitchTracking = true;
      }
      this._registerPreview();
      return found;
    }

    autoLoop() {
      const st = this.state;
      if (!st.mono) {
        return null;
      }
      const pts = findLoopPoints(st.mono, st.sampleRate);
      if (pts) {
        st.loop = pts;
        st.loopOn = true;
        st.oneShot = false;
        this._status("Loop " + (pts[0] / st.sampleRate).toFixed(3) + "–" + (pts[1] / st.sampleRate).toFixed(3) + " s.");
      } else {
        this._status("No steady sustain to loop — try a longer, held note.", "warn");
      }
      this._registerPreview();
      return pts;
    }

    // -- patch ------------------------------------------------------------------------------
    /** The SynthPatch JSON for the current settings (sample_id = the patch id). */
    buildPatch(sampleId) {
      const st = this.state;
      const patch = {
        id: st.id,
        name: st.name.trim() || st.id,
        engine: st.engine,
        family: st.family,
        description: st.engine === "sample" ? "Imported from " + (st.fileName || "a recording") : "Custom synth (" + st.waveform + ")",
        gain: Math.round(st.gain * 100) / 100,
        velocity_sensitivity: Math.round(st.velocity * 100) / 100,
        envelope: { attack_sec: st.attack, decay_sec: st.decay, sustain_level: st.sustain, release_sec: st.release },
        cutoff_hz: st.cutoff < 19000 ? Math.round(st.cutoff) : null,
        resonance: Math.round(st.resonance * 100) / 100,
        drive: Math.round(st.drive * 100) / 100,
      };
      if (st.engine === "sample") {
        patch.sample_id = sampleId || st.id;
        patch.pitch_tracking = st.pitchTracking;
        patch.one_shot = st.oneShot;
      } else {
        patch.waveform = st.waveform;
      }
      return patch;
    }

    sampleMeta(id) {
      const st = this.state;
      const loopOn = st.loopOn && !st.oneShot && st.loop[1] - st.loop[0] >= 2;
      return {
        id: id,
        name: st.fileName || id,
        sample_rate: st.sampleRate,
        frame_count: st.mono ? st.mono.length : 0,
        root_pitch: st.root,
        loop_start: loopOn ? Math.round(st.loop[0]) : null,
        loop_end: loopOn ? Math.round(st.loop[1]) : null,
      };
    }

    _registerPreview() {
      const st = this.state;
      if (!this.synth || !st.mono || !this._ctx()) {
        return;
      }
      const ctx = this._ctx();
      const buf = ctx.createBuffer(1, st.mono.length, st.sampleRate);
      buf.getChannelData(0).set(st.mono);
      this.synth.registerLocalSample(this.sampleMeta(PREVIEW_SAMPLE), buf);
    }

    _previewPatch() {
      const p = this.buildPatch(PREVIEW_SAMPLE);
      p.id = "__timbre_preview__";
      p.builtin = false;
      p.source = "custom";
      return p;
    }

    noteOn(pitch, velocity) {
      if (!this.synth || !this._ctx()) {
        return;
      }
      if (this.state.engine === "sample" && !this.state.mono) {
        this._status("Load a sample first (or switch the engine to a synth waveform).", "warn");
        return;
      }
      this.noteOff(pitch);
      this.synth.bus("timbre-preview", { gain: 1, pan: 0 });
      const voice = this.synth.playPatch(this._previewPatch(), pitch, 1.0, velocity || 100, { bus: "timbre-preview", hold: true });
      this._voices.set(pitch, voice);
    }

    noteOff(pitch) {
      const v = this._voices.get(pitch);
      this._voices.delete(pitch);
      if (v && v.release) {
        v.release();
      }
    }

    _releaseAll() {
      Array.from(this._voices.keys()).forEach((p) => this.noteOff(p));
    }

    // -- save / delete / json -------------------------------------------------------------------
    _validate() {
      const st = this.state;
      if (!/^[a-z0-9][a-z0-9_-]{0,47}$/.test(st.id)) {
        return "The ID must be 1-48 characters of a-z, 0-9, '-' or '_' (starting with a letter or digit).";
      }
      if (st.mode === "new" && this.deps.patches && this.deps.patches().has(st.id)) {
        return "A sound with the ID '" + st.id + "' already exists — pick another ID.";
      }
      if (st.engine === "sample" && !st.mono) {
        return "Load a sample first (or switch the engine to a synth waveform).";
      }
      return null;
    }

    async save() {
      const problem = this._validate();
      if (problem) {
        this._status(problem, "error");
        return null;
      }
      const st = this.state;
      const api = this.deps.api;
      this._status("Saving…");
      try {
        if (st.engine === "sample") {
          const meta = this.sampleMeta(st.id);
          const wav = encodeMonoWav(st.mono, st.sampleRate);
          await api.uploadSample(st.id, wav, {
            type: "audio/wav",
            root: st.root,
            name: meta.name,
            loopStart: meta.loop_start,
            loopEnd: meta.loop_end,
            overwrite: true,
          });
        }
        const patch = this.buildPatch();
        const res = await api.saveTimbre(patch, st.mode === "edit");
        if (st.tempSample && st.tempSample !== st.id) {
          this._deleteSample(st.tempSample);
        }
        st.tempSample = null;
        st.mode = "edit";
        this._status("Saved '" + res.timbre.name + "'.", "ok");
        if (this.deps.onSaved) {
          await this.deps.onSaved(res.timbre);
        }
        this._render();
        return res.timbre;
      } catch (err) {
        this._status("Save failed: " + err.message, "error");
        return null;
      }
    }

    async remove() {
      const st = this.state;
      if (st.mode !== "edit") {
        this.close();
        return false;
      }
      if (global.confirm && !global.confirm("Delete the sound '" + st.name + "'? Tracks must not be using it.")) {
        return false;
      }
      try {
        await this.deps.api.deleteTimbre(st.id);
        this._deleteSample(st.id);
        if (this.deps.onDeleted) {
          await this.deps.onDeleted(st.id);
        }
        this.close();
        return true;
      } catch (err) {
        this._status("Delete failed: " + err.message, "error");
        return false;
      }
    }

    _deleteSample(id) {
      this.deps.api.request("DELETE", "/api/samples/" + encodeURIComponent(id)).catch(() => null);
    }

    /** JSON bundle: the patch plus its sample (base64 WAV) so the sound travels in one file. */
    exportJson() {
      const st = this.state;
      const bundle = { format: BUNDLE_FORMAT, patch: this.buildPatch() };
      if (st.engine === "sample" && st.mono) {
        const meta = this.sampleMeta(st.id);
        bundle.sample = {
          name: meta.name,
          root_pitch: meta.root_pitch,
          loop_start: meta.loop_start,
          loop_end: meta.loop_end,
          wav_base64: arrayBufferToBase64(encodeMonoWav(st.mono, st.sampleRate)),
        };
      }
      const text = JSON.stringify(bundle, null, 2);
      if (RSDaw.StudioExporter && RSDaw.StudioExporter.downloadBlob && global.document) {
        RSDaw.StudioExporter.downloadBlob(text, (st.id || "sound") + ".timbre.json", "application/json");
      }
      return bundle;
    }

    async importJson(file) {
      try {
        const text = typeof file === "string" ? file : await file.text();
        await this.applyJson(JSON.parse(text));
        this._status("Imported " + (file.name || "sound") + " — review and save.");
        return true;
      } catch (err) {
        this._status("Could not import the JSON: " + err.message, "error");
        return false;
      }
    }

    /** Apply a bundle ({format, patch, sample}) or a bare patch object to the editor. */
    async applyJson(data) {
      const patch = data && data.format === BUNDLE_FORMAT ? data.patch : data;
      if (!patch || typeof patch !== "object" || !patch.engine) {
        throw new Error("not a sound patch");
      }
      if (["sample", "waveform"].indexOf(patch.engine) < 0) {
        throw new Error("only sample and waveform sounds can be imported (got '" + patch.engine + "')");
      }
      if (patch.engine === "sample" && !(data.sample && data.sample.wav_base64)) {
        throw new Error("this JSON has no embedded sample — import the audio file as well");
      }
      const prev = this.state;
      const st = defaultState();
      st.mode = prev.mode;
      st.id = prev.mode === "edit" ? prev.id : slugify(patch.id || patch.name);
      st.idTouched = true;
      this._applyPatchFields(st, patch);
      this.state = st;
      if (!this.root) {
        this._show();
      }
      if (patch.engine === "sample") {
        const bin = global.atob(data.sample.wav_base64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i += 1) {
          bytes[i] = bin.charCodeAt(i);
        }
        this._setBuffer(await this._decode(bytes.buffer), data.sample.name || patch.id);
        st.root = data.sample.root_pitch === undefined ? 60 : data.sample.root_pitch;
        st.loopOn = data.sample.loop_start !== null && data.sample.loop_start !== undefined;
        if (st.loopOn) {
          st.loop = [data.sample.loop_start, data.sample.loop_end];
        }
      }
      this._registerPreview();
      this._render();
    }

    // -- events -----------------------------------------------------------------------------
    _click(ev) {
      const btn = ev.target.closest("[data-te-act]");
      if (!btn) {
        if (ev.target === this.root) {
          this.close();
        }
        return;
      }
      const act = btn.getAttribute("data-te-act");
      if (act === "close") {
        this.close();
      } else if (act === "save") {
        this.save();
      } else if (act === "delete") {
        this.remove();
      } else if (act === "detect") {
        const found = this.detect();
        this._status(found ? "Detected " + midiName(found.midi) + " (" + found.freq.toFixed(1) + " Hz, " + (found.cents >= 0 ? "+" : "") + found.cents + " cents)." : "No clear pitch found — set the root note by hand.", found ? "" : "warn");
        this._render();
      } else if (act === "auto-loop") {
        this.autoLoop();
        this._render();
      } else if (act === "export-json") {
        this.exportJson();
      } else if (act === "import-json") {
        this.refs.json.click();
      }
    }

    _readSlider(key, x) {
      const st = this.state;
      if (key === "attack" || key === "decay") {
        st[key] = Math.round(4 * Math.pow(x / 1000, 2) * 1000) / 1000;
      } else if (key === "release") {
        st.release = Math.round(8 * Math.pow(x / 1000, 2) * 1000) / 1000;
      } else if (key === "sustain" || key === "resonance" || key === "drive" || key === "velocity") {
        st[key] = x / 100;
      } else if (key === "gain") {
        st.gain = x / 100;
      } else if (key === "cutoff") {
        st.cutoff = Math.round(40 * Math.pow(20000 / 40, x / 1000));
      }
    }

    _input(ev) {
      const el = ev.target;
      const key = el.getAttribute("data-te");
      if (!key) {
        return;
      }
      const st = this.state;
      if (el.type === "range") {
        this._readSlider(key, Number(el.value));
        this._renderOutputs();
        return;
      }
      if (key === "name") {
        st.name = el.value;
        if (!st.idTouched && st.mode === "new") {
          st.id = slugify(el.value);
          this.refs.id.value = st.id;
        }
      } else if (key === "id") {
        st.id = el.value.trim();
        st.idTouched = true;
      }
    }

    _change(ev) {
      const el = ev.target;
      const key = el.getAttribute("data-te");
      const st = this.state;
      if (!key || key === "file" || key === "json" || key === "name" || key === "id") {
        return;
      }
      if (el.type === "checkbox") {
        st[key] = el.checked;
        if (key === "oneShot" && el.checked) {
          st.loopOn = false;
        }
        if (key === "loopOn" && el.checked) {
          st.oneShot = false;
        }
      } else if (key === "engine" || key === "waveform" || key === "family") {
        st[key] = el.value;
      } else if (key === "root") {
        st.root = Number(el.value);
      } else if (key === "loopStart" || key === "loopEnd") {
        const frames = Math.round(Number(el.value) * st.sampleRate);
        const n = st.mono ? st.mono.length : 0;
        if (key === "loopStart") {
          st.loop[0] = Math.max(0, Math.min(frames, st.loop[1] - 2));
        } else {
          st.loop[1] = Math.min(n, Math.max(frames, st.loop[0] + 2));
        }
        st.loopOn = true;
        st.oneShot = false;
      } else if (el.type === "range") {
        this._readSlider(key, Number(el.value));
      }
      this._registerPreview();
      this._render();
    }

    _wavePointer(ev, phase) {
      const st = this.state;
      if (!st.mono) {
        return;
      }
      const canvas = this.refs.canvas;
      const rect = canvas.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
      const frame = Math.round(frac * st.mono.length);
      if (phase === "down") {
        const px = (f) => (f / st.mono.length) * rect.width;
        const x = ev.clientX - rect.left;
        const dStart = Math.abs(px(st.loop[0]) - x);
        const dEnd = Math.abs(px(st.loop[1]) - x);
        this._drag = dStart <= dEnd ? 0 : 1;
        if (canvas.setPointerCapture) {
          canvas.setPointerCapture(ev.pointerId);
        }
      }
      if (this._drag === null || this._drag === undefined) {
        return;
      }
      if (this._drag === 0) {
        st.loop[0] = Math.max(0, Math.min(frame, st.loop[1] - 2));
      } else {
        st.loop[1] = Math.min(st.mono.length, Math.max(frame, st.loop[0] + 2));
      }
      st.loopOn = true;
      st.oneShot = false;
      if (phase === "up") {
        this._drag = null;
        this._registerPreview();
      }
      this._render();
    }

    // -- render -----------------------------------------------------------------------------
    _renderOutputs() {
      const st = this.state;
      const ms = (v) => (v < 0.005 ? "0 ms" : v >= 1 ? v.toFixed(2) + " s" : Math.round(v * 1000) + " ms");
      const set = (key, sliderValue, text) => {
        const input = this.root.querySelector('[data-te="' + key + '"]');
        if (input && global.document.activeElement !== input) {
          input.value = String(sliderValue);
        }
        const out = this.root.querySelector('[data-out="' + key + '"]');
        if (out) {
          out.textContent = text;
        }
      };
      set("attack", Math.round(Math.sqrt(st.attack / 4) * 1000), ms(st.attack));
      set("decay", Math.round(Math.sqrt(st.decay / 4) * 1000), ms(st.decay));
      set("sustain", Math.round(st.sustain * 100), Math.round(st.sustain * 100) + "%");
      set("release", Math.round(Math.sqrt(st.release / 8) * 1000), ms(st.release));
      set("cutoff", Math.round((1000 * Math.log(st.cutoff / 40)) / Math.log(500)), st.cutoff >= 19000 ? "open" : st.cutoff >= 1000 ? (st.cutoff / 1000).toFixed(1) + " kHz" : st.cutoff + " Hz");
      set("resonance", Math.round(st.resonance * 100), Math.round(st.resonance * 100) + "%");
      set("drive", Math.round(st.drive * 100), Math.round(st.drive * 100) + "%");
      set("gain", Math.round(st.gain * 100), Math.round(st.gain * 100) + "%");
      set("velocity", Math.round(st.velocity * 100), Math.round(st.velocity * 100) + "%");
    }

    _render() {
      if (!this.root) {
        return;
      }
      const st = this.state;
      const r = this.refs;
      r.title.textContent = st.mode === "edit" ? "Edit sound “" + (st.name || st.id) + "”" : "Import sound";
      if (global.document.activeElement !== r.name) {
        r.name.value = st.name;
      }
      if (global.document.activeElement !== r.id) {
        r.id.value = st.id;
      }
      r.id.disabled = st.mode === "edit";
      r.engine.value = st.engine;
      r.waveform.value = st.waveform;
      r.family.value = st.family;
      r.root.value = String(st.root);
      r.pitchTracking.checked = st.pitchTracking;
      r.oneShot.checked = st.oneShot;
      r.loopOn.checked = st.loopOn;
      const rate = st.sampleRate || 44100;
      if (global.document.activeElement !== r.loopStart) {
        r.loopStart.value = (st.loop[0] / rate).toFixed(3);
      }
      if (global.document.activeElement !== r.loopEnd) {
        r.loopEnd.value = (st.loop[1] / rate).toFixed(3);
      }
      this.root.querySelectorAll('[data-te-row="waveform"]').forEach((el) => {
        el.hidden = st.engine !== "waveform";
      });
      this.root.querySelectorAll('[data-te-row="sample"]').forEach((el) => {
        el.hidden = st.engine !== "sample";
      });
      r.detectInfo.textContent = st.detected
        ? "Detected " + midiName(st.detected.midi) + " · " + st.detected.freq.toFixed(1) + " Hz · " + (st.detected.cents >= 0 ? "+" : "") + st.detected.cents + " ct · confidence " + Math.round(st.detected.confidence * 100) + "%"
        : st.mono
          ? "No clear pitch detected — choose the root note."
          : "";
      this.root.querySelector('[data-te-act="delete"]').hidden = st.mode !== "edit";
      this._renderOutputs();
      this._renderKeys();
      this._drawWave();
    }

    _drawWave() {
      const canvas = this.refs.canvas;
      const st = this.state;
      const w = Math.max(200, Math.round(canvas.clientWidth || 600));
      const h = 120;
      if (canvas.width !== w) {
        canvas.width = w;
      }
      canvas.height = h;
      const g = canvas.getContext && canvas.getContext("2d");
      if (!g) {
        return;
      }
      g.fillStyle = "#0b1020";
      g.fillRect(0, 0, w, h);
      if (!st.mono) {
        this.refs.waveInfo.textContent = st.engine === "waveform" ? "Synth waveform — no sample needed" : "No sample loaded";
        return;
      }
      const n = st.mono.length;
      if (st.loopOn && !st.oneShot) {
        const x0 = (st.loop[0] / n) * w;
        const x1 = (st.loop[1] / n) * w;
        g.fillStyle = "rgba(91,141,239,0.22)";
        g.fillRect(x0, 0, Math.max(1, x1 - x0), h);
      }
      const pk = peaks(st.mono, w);
      g.strokeStyle = "#7dd3fc";
      g.beginPath();
      for (let x = 0; x < w; x += 1) {
        g.moveTo(x + 0.5, h / 2 - pk[2 * x + 1] * (h / 2 - 4));
        g.lineTo(x + 0.5, h / 2 - pk[2 * x] * (h / 2 - 4) + 1);
      }
      g.stroke();
      [0, 1].forEach((k) => {
        const x = (st.loop[k] / n) * w;
        g.fillStyle = st.loopOn && !st.oneShot ? "#f5c542" : "rgba(245,197,66,0.35)";
        g.fillRect(Math.round(x) - 1, 0, 2, h);
        g.fillRect(Math.round(x) - (k ? 8 : 0), 0, 8, 8);
      });
      this.refs.waveInfo.textContent =
        (st.fileName ? st.fileName + " · " : "") + (n / st.sampleRate).toFixed(2) + " s · " + st.sampleRate + " Hz · root " + midiName(st.root) +
        (st.loopOn && !st.oneShot ? " · loop " + (st.loop[0] / st.sampleRate).toFixed(3) + "–" + (st.loop[1] / st.sampleRate).toFixed(3) + " s" : "") +
        " — drag the yellow markers to set the loop";
    }
  }

  RSDaw.TimbreEditor = TimbreEditor;
  RSDaw.TimbreDsp = {
    downmix: downmix,
    yin: yin,
    detectPitch: detectPitch,
    findLoopPoints: findLoopPoints,
    peaks: peaks,
    midiName: midiName,
    slugify: slugify,
    BUNDLE_FORMAT: BUNDLE_FORMAT,
    PREVIEW_SAMPLE: PREVIEW_SAMPLE,
  };
})(typeof window !== "undefined" ? window : globalThis);
