/* RS Studio DAW — 100% Offline Web Audio API Synthesizer for Highway Preview */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  function midiToFreq(pitch) {
    return 440.0 * Math.pow(2.0, (pitch - 69.0) / 12.0);
  }

  const OSC_TYPES = { sine: "sine", triangle: "triangle", saw: "sawtooth", square: "square", epiano: "sine", bass_finger: "triangle" };
  // Shared with rs_daw.effects (Python renderer): filter, drive and chorus definitions.
  const FILTER_OPEN_HZ = 19000;
  const CHORUS = { baseDelay: 0.018, depth: 0.004, rate: 0.9 };
  const REFERENCE_VELOCITY = 100;
  const HOLD_SEC = 30; // a held (live MIDI) voice sustains until released, at most this long

  /**
   * decodeAudioData as one promise. Browsers that also return a promise from the callback form
   * would otherwise report its rejection (e.g. an unsupported codec) as an unhandled error.
   */
  function decodeAudio(ctx, arrayBuffer) {
    return new Promise((resolve, reject) => {
      const ret = ctx.decodeAudioData(arrayBuffer, resolve, reject);
      if (ret && typeof ret.catch === "function") {
        ret.catch(() => null);
      }
    });
  }

  /** Resonance 0..1 -> BiquadFilter low-pass Q (dB), as in the sampler. */
  function filterQ(resonance) {
    return 0.7 + Math.max(0, Math.min(1, resonance || 0)) * 12;
  }

  const _driveCurves = new Map();
  /** tanh(k·x)/tanh(k), k = 1 + 8·drive (Float32Array curve for a WaveShaperNode). */
  function driveCurve(drive) {
    const key = Math.round(drive * 100);
    if (!_driveCurves.has(key)) {
      const curve = new Float32Array(1024);
      const k = 1 + drive * 8;
      for (let i = 0; i < curve.length; i += 1) {
        const x = (i / (curve.length - 1)) * 2 - 1;
        curve[i] = Math.tanh(k * x) / Math.tanh(k);
      }
      _driveCurves.set(key, curve);
    }
    return _driveCurves.get(key);
  }

  /** Velocity sensitivity s (0..1): blend a fixed velocity (100) with the played one. */
  function applySensitivity(velocity, s) {
    if (s === undefined || s === null || s >= 1) {
      return velocity;
    }
    return (1 - s) * REFERENCE_VELOCITY + s * (velocity || REFERENCE_VELOCITY);
  }

  class WebSynth {
    /**
     * options.context: render into a given (e.g. Offline) AudioContext instead of a live one.
     * options.sampler: RSDaw.LibrarySampler for "library" timbres (RockShiny presets).
     */
    constructor(options) {
      const opts = options || {};
      this._ctx = null;
      this._external = opts.context || null;
      this.sampler = opts.sampler || null;
      this._master = null;
      this._reverb = null;
      this._buses = new Map(); // track key -> {dry, wet, fader, panner, analyser}
      this._noiseBuffer = null;
      this._samples = new Map(); // sample id -> {meta, buffer | null, loading: Promise}
    }

    get context() {
      return this._ctx;
    }

    /**
     * Output node for one voice: a track bus, or optional per-voice stereo pan into the master.
     * options.post ({attack, cutoff, resonance, drive}) inserts a per-voice chain in front of it:
     * the track "sound" controls for voices that have no envelope/filter of their own.
     */
    _voiceOut(options) {
      const ctx = this._ctx;
      let dest = null;
      if (options && options.bus) {
        const bus = this.bus(options.bus);
        if (bus) {
          dest = bus.dry;
        }
      }
      if (!dest) {
        const pan = options && typeof options.pan === "number" ? options.pan : 0;
        if (pan !== 0 && typeof ctx.createStereoPanner === "function") {
          const panner = ctx.createStereoPanner();
          panner.pan.value = Math.max(-1, Math.min(1, pan));
          panner.connect(this._master);
          dest = panner;
        } else {
          dest = this._master;
        }
      }
      const post = options && options.post;
      return post ? this._postChain(post, dest, this._when(options)) : dest;
    }

    /** attack ramp -> low-pass (cutoff/resonance) -> drive, feeding `dest`; returns the chain input. */
    _postChain(post, dest, when) {
      const ctx = this._ctx;
      let input = dest;
      if ((post.drive || 0) > 0) {
        const shaper = ctx.createWaveShaper();
        shaper.curve = driveCurve(post.drive);
        shaper.connect(input);
        input = shaper;
      }
      if (post.cutoff !== undefined && post.cutoff < FILTER_OPEN_HZ) {
        const filter = ctx.createBiquadFilter();
        filter.type = "lowpass";
        filter.frequency.setValueAtTime(post.cutoff, when);
        filter.Q.setValueAtTime(filterQ(post.resonance || 0), when);
        filter.connect(input);
        input = filter;
      }
      if ((post.attack || 0) > 0) {
        const g = ctx.createGain();
        g.gain.setValueAtTime(0, when);
        g.gain.linearRampToValueAtTime(1, when + post.attack);
        g.connect(input);
        input = g;
      }
      return input;
    }

    _when(options) {
      const when = options && typeof options.when === "number" ? options.when : 0;
      return Math.max(this._ctx.currentTime, when);
    }

    _gain(options) {
      return options && typeof options.gain === "number" ? Math.max(0, options.gain) : 1;
    }

    ensureContext() {
      if (this._ctx) {
        if (!this._external && this._ctx.state === "suspended" && typeof this._ctx.resume === "function") {
          this._ctx.resume();
        }
        return this._ctx;
      }
      const AudioCtx = global.AudioContext || global.webkitAudioContext;
      if (!this._external && !AudioCtx) {
        return null;
      }
      this._ctx = this._external || new AudioCtx();
      this._master = this._ctx.createGain();
      this._master.gain.value = 0.52;
      // Transparent safety limiter so a full mix never clips the output.
      if (typeof this._ctx.createDynamicsCompressor === "function") {
        const limiter = this._ctx.createDynamicsCompressor();
        limiter.threshold.value = -3;
        limiter.knee.value = 2;
        limiter.ratio.value = 20;
        limiter.attack.value = 0.002;
        limiter.release.value = 0.12;
        this._master.connect(limiter);
        limiter.connect(this._ctx.destination);
      } else {
        this._master.connect(this._ctx.destination);
      }
      this._noiseBuffer = this._createNoiseBuffer(this._ctx);
      return this._ctx;
    }

    get masterGain() {
      return this._master ? this._master.gain.value : 0.52;
    }

    setMasterGain(value) {
      if (this.ensureContext()) {
        this._master.gain.setTargetAtTime(Math.max(0, Math.min(1.5, value)), this._ctx.currentTime, 0.02);
      }
    }

    /** Shared room reverb (deterministic generated impulse), fed by per-track post-fader sends. */
    _reverbInput() {
      const ctx = this._ctx;
      if (!this._reverb && typeof ctx.createConvolver === "function") {
        const seconds = 1.9;
        const len = Math.floor(ctx.sampleRate * seconds);
        const ir = ctx.createBuffer(2, len, ctx.sampleRate);
        let seed = 20240611;
        for (let ch = 0; ch < 2; ch += 1) {
          const data = ir.getChannelData(ch);
          for (let i = 0; i < len; i += 1) {
            seed = (seed * 1103515245 + 12345) % 2147483648;
            const noise = seed / 1073741824 - 1;
            data[i] = noise * Math.pow(1 - i / len, 2.6) * 0.6;
          }
        }
        const conv = ctx.createConvolver();
        conv.buffer = ir;
        const ret = ctx.createGain();
        ret.gain.value = 0.55;
        conv.connect(ret);
        ret.connect(this._master);
        this._reverb = conv;
      }
      return this._reverb;
    }

    /** A mixer channel: voices -> fader -> pan -> master (+ meter tap and reverb send). */
    bus(key, settings) {
      const ctx = this.ensureContext();
      if (!ctx) {
        return null;
      }
      let bus = this._buses.get(key);
      if (!bus) {
        // voices -> input -> (dry + chorus) -> fader -> pan -> master; fader -> reverb send
        const input = ctx.createGain();
        const dryGain = ctx.createGain();
        const fader = ctx.createGain();
        const panner = typeof ctx.createStereoPanner === "function" ? ctx.createStereoPanner() : null;
        const send = ctx.createGain();
        send.gain.value = 0;
        const analyser = typeof ctx.createAnalyser === "function" ? ctx.createAnalyser() : null;
        input.connect(dryGain);
        dryGain.connect(fader);
        if (panner) {
          fader.connect(panner);
          panner.connect(this._master);
          if (analyser) {
            panner.connect(analyser);
          }
        } else {
          fader.connect(this._master);
        }
        if (analyser) {
          analyser.fftSize = 512;
        }
        const reverb = this._reverbInput();
        if (reverb) {
          fader.connect(send);
          send.connect(reverb);
        }
        // `wet: null`: library voices on a bus use the bus-level send instead of per-voice sends.
        bus = {
          key: key, dry: input, wet: null, input: input, dryGain: dryGain, fader: fader, panner: panner,
          analyser: analyser, send: send, chorus: null, fx: { chorus: 0, reverb: 0 }, _buf: null,
        };  // prettier-ignore
        this._buses.set(key, bus);
      }
      if (settings) {
        this.setBus(key, settings);
      }
      return bus;
    }

    setBus(key, settings) {
      const bus = this._buses.get(key);
      if (!bus) {
        return;
      }
      const now = this._ctx.currentTime;
      const offline = Boolean(this._external);
      const set = (param, value) => {
        if (offline) {
          param.setValueAtTime(value, 0); // offline renders start at t = 0: no smoothing ramp
        } else {
          param.setTargetAtTime(value, now, 0.015);
        }
      };
      if (typeof settings.gain === "number") {
        set(bus.fader.gain, Math.max(0, Math.min(2, settings.gain)));
      }
      if (typeof settings.pan === "number" && bus.panner) {
        set(bus.panner.pan, Math.max(-1, Math.min(1, settings.pan)));
      }
      if (typeof settings.reverb === "number") {
        bus.fx.reverb = Math.max(0, Math.min(1, settings.reverb));
        set(bus.send.gain, bus.fx.reverb);
      }
      if (typeof settings.chorus === "number") {
        const amount = Math.max(0, Math.min(1, settings.chorus));
        bus.fx.chorus = amount;
        if (amount > 0 && !bus.chorus) {
          bus.chorus = this._makeChorus(bus);
        }
        set(bus.dryGain.gain, 1 - 0.3 * amount);
        if (bus.chorus) {
          set(bus.chorus.wet.gain, 0.7 * amount);
        }
      }
    }

    /** One modulated delay line (18 ms ± 4 ms at 0.9 Hz) between the bus input and its fader. */
    _makeChorus(bus) {
      const ctx = this._ctx;
      const delay = ctx.createDelay(0.05);
      delay.delayTime.value = CHORUS.baseDelay;
      const lfo = ctx.createOscillator();
      lfo.type = "sine";
      lfo.frequency.value = CHORUS.rate;
      const depth = ctx.createGain();
      depth.gain.value = CHORUS.depth;
      lfo.connect(depth);
      depth.connect(delay.delayTime);
      const wet = ctx.createGain();
      wet.gain.value = 0;
      bus.input.connect(delay);
      delay.connect(wet);
      wet.connect(bus.fader);
      lfo.start(0);
      return { delay: delay, lfo: lfo, wet: wet };
    }

    /** Peak level (0..1+) of a channel right now — for mixer meters. */
    meter(key) {
      const bus = this._buses.get(key);
      if (!bus || !bus.analyser) {
        return 0;
      }
      if (!bus._buf) {
        bus._buf = new Float32Array(bus.analyser.fftSize);
      }
      bus.analyser.getFloatTimeDomainData(bus._buf);
      let peak = 0;
      for (let i = 0; i < bus._buf.length; i += 1) {
        const v = Math.abs(bus._buf[i]);
        if (v > peak) {
          peak = v;
        }
      }
      return peak;
    }

    _createNoiseBuffer(ctx) {
      const len = Math.floor(ctx.sampleRate * 0.4);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const data = buf.getChannelData(0);
      let seed = 1337;
      for (let i = 0; i < len; i += 1) {
        seed = (seed * 16807) % 2147483647;
        data[i] = (seed / 1073741823.5) - 1.0;
      }
      return buf;
    }

    triggerMetronome(isDownbeat, when) {
      const ctx = this.ensureContext();
      if (!ctx || !this._master) {
        return;
      }
      const now = this._when({ when: when });
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.setValueAtTime(isDownbeat ? 1180 : 790, now);
      gain.gain.setValueAtTime(isDownbeat ? 0.24 : 0.14, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.055);
      osc.connect(gain);
      gain.connect(this._master);
      osc.start(now);
      osc.stop(now + 0.06);
    }

    /** options (all optional): {when: AudioContext time, gain: 0..2, pan: -1..1}. */
    triggerNote(pitch, durationSec, velocity, preset, options) {
      const ctx = this.ensureContext();
      if (!ctx || !this._master) {
        return;
      }
      if (preset === "drum_kit") {
        this.triggerDrum(pitch, velocity, options);
        return;
      }

      const now = this._when(options);
      const freq = midiToFreq(pitch);
      const dur = Math.max(0.08, Math.min(2.2, durationSec || 0.3));
      const amp = Math.max(0.04, Math.min(0.45, ((velocity || 90) / 127.0) * 0.32)) * this._gain(options);

      const osc = ctx.createOscillator();
      const filter = ctx.createBiquadFilter();
      const gain = ctx.createGain();

      filter.type = "lowpass";
      if (preset === "bass_finger") {
        osc.type = "triangle";
        filter.frequency.setValueAtTime(620, now);
        filter.frequency.exponentialRampToValueAtTime(240, now + dur);
      } else if (preset === "plucked_drive") {
        osc.type = "sawtooth";
        filter.frequency.setValueAtTime(2800, now);
        filter.frequency.exponentialRampToValueAtTime(850, now + dur);
      } else if (preset === "epiano") {
        osc.type = "sine";
        filter.frequency.setValueAtTime(3200, now);
      } else {
        osc.type = "sawtooth";
        filter.frequency.setValueAtTime(2200, now);
        filter.frequency.exponentialRampToValueAtTime(520, now + dur);
      }

      osc.frequency.setValueAtTime(freq, now);
      gain.gain.setValueAtTime(0.001, now);
      gain.gain.linearRampToValueAtTime(amp, now + 0.008);
      gain.gain.exponentialRampToValueAtTime(Math.max(0.002, amp * 0.35), now + Math.min(0.18, dur));
      gain.gain.exponentialRampToValueAtTime(0.0008, now + dur + 0.08);

      osc.connect(filter);
      filter.connect(gain);
      gain.connect(this._voiceOut(options));
      osc.start(now);
      osc.stop(now + dur + 0.1);
    }

    triggerDrum(pitch, velocity, options) {
      const ctx = this.ensureContext();
      if (!ctx || !this._master) {
        return;
      }
      const now = this._when(options);
      const out = this._voiceOut(options);
      const amp = Math.max(0.05, Math.min(0.5, ((velocity || 96) / 127.0) * 0.36)) * this._gain(options);

      if (pitch === 35 || pitch === 36) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(145, now);
        osc.frequency.exponentialRampToValueAtTime(44, now + 0.11);
        gain.gain.setValueAtTime(amp * 1.25, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.22);
        osc.connect(gain);
        gain.connect(out);
        osc.start(now);
        osc.stop(now + 0.24);
        return;
      }

      if (pitch === 38 || pitch === 40 || pitch === 37 || pitch === 39) {
        const noise = ctx.createBufferSource();
        noise.buffer = this._noiseBuffer;
        const filter = ctx.createBiquadFilter();
        filter.type = "highpass";
        filter.frequency.value = 1100;
        const gain = ctx.createGain();
        gain.gain.setValueAtTime(amp * 0.9, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.14);
        noise.connect(filter);
        filter.connect(gain);
        gain.connect(out);
        noise.start(now);
        noise.stop(now + 0.16);
        return;
      }

      // Hi-hat / crash / ride
      const noise = ctx.createBufferSource();
      noise.buffer = this._noiseBuffer;
      const filter = ctx.createBiquadFilter();
      filter.type = "highpass";
      filter.frequency.value = 4800;
      const gain = ctx.createGain();
      const dur = pitch === 42 || pitch === 44 ? 0.06 : 0.28;
      gain.gain.setValueAtTime(amp * 0.45, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + dur);
      noise.connect(filter);
      filter.connect(gain);
      gain.connect(out);
      noise.start(now);
      noise.stop(now + dur + 0.02);
    }

    // -- custom timbres (rs_daw.audio SynthPatch JSON) ---------------------------------------
    /** Register sample metadata ({id, root_pitch, loop_start, loop_end, sample_rate}) and its WAV URL. */
    registerSample(meta, url) {
      const existing = this._samples.get(meta.id);
      if (existing && (existing.url === url || existing.url === null) && sameSampleMeta(existing.meta, meta)) {
        existing.url = url;
        return existing.loading;
      }
      const entry = { meta: meta, url: url, buffer: null, loading: null };
      this._samples.set(meta.id, entry);
      const ctx = this.ensureContext();
      if (!ctx || typeof global.fetch !== "function") {
        entry.loading = Promise.resolve(null);
        return entry.loading;
      }
      entry.loading = global
        .fetch(url, { cache: "no-store" })
        .then((resp) => (resp.ok ? resp.arrayBuffer() : Promise.reject(new Error("HTTP " + resp.status))))
        .then((data) => decodeAudio(ctx, data))
        .then((buffer) => {
          entry.buffer = buffer;
          return buffer;
        })
        .catch(() => null);
      return entry.loading;
    }

    /** Register an already-decoded AudioBuffer as a sample (the timbre editor's live preview). */
    registerLocalSample(meta, buffer, url) {
      const entry = { meta: meta, url: url || null, buffer: buffer, loading: Promise.resolve(buffer) };
      this._samples.set(meta.id, entry);
      return entry.loading;
    }

    /** Share decoded custom samples with another synth (e.g. an offline export renderer). */
    shareSamplesFrom(other) {
      if (other && other._samples) {
        other._samples.forEach((entry, id) => {
          if (entry.buffer) {
            this._samples.set(id, { meta: entry.meta, url: entry.url, buffer: entry.buffer, loading: Promise.resolve(entry.buffer) });
          }
        });
      }
    }

    whenSampleReady(sampleId) {
      const entry = this._samples.get(sampleId);
      return entry ? entry.loading : Promise.resolve(null);
    }

    sampleReady(sampleId) {
      const entry = this._samples.get(sampleId);
      return Boolean(entry && entry.buffer);
    }

    /**
     * Play one note with a timbre patch. Built-in patches use the preset voices above.
     * options: {when, bus, gain, pan, sound, hold}. `sound` = track sound overrides
     * ({attack, release, cutoff, resonance, drive, velocity}; chorus/reverb live on the bus).
     * With `hold: true` the note sustains until the returned voice's release(when) is called
     * (live MIDI); the return value is a voice handle or null.
     */
    playPatch(patch, pitch, durationSec, velocity, options) {
      const ctx = this.ensureContext();
      if (!ctx || !this._master) {
        return null;
      }
      const sound = (options && options.sound) || null;
      const hold = Boolean(options && options.hold);
      const dur = hold ? HOLD_SEC : durationSec;
      if (patch && patch.engine === "library") {
        const id = patch.library_id || patch.id;
        if (this.sampler && this.sampler.has(id)) {
          const out = options && options.bus ? this.bus(options.bus) : { dry: this._voiceOut(options), wet: this._reverbInput(), key: "audition" };
          const voice = this.sampler.play(ctx, out, id, pitch, this._when(options), dur, velocity, sound);
          if (!voice) {
            this.sampler.load(ctx, id).catch(() => null); // first use: start decoding (note skipped)
            return null;
          }
          return typeof voice === "object" ? voice : null;
        }
        return null;
      }
      const vel0 = applySensitivity(velocity || 96, sound && sound.velocity !== undefined ? sound.velocity : patch ? patch.velocity_sensitivity : undefined);
      if (!patch || patch.builtin) {
        const post = sound ? pickPost(sound) : null;
        this.triggerNote(pitch, durationSec, vel0, patch ? patch.id : "plucked_clean", post ? Object.assign({}, options, { post: post }) : options);
        return null;
      }
      const opts = Object.assign({}, options || {});
      opts.gain = this._gain(options) * (patch.gain === undefined ? 1 : patch.gain);
      const vel = Math.min(127, vel0 * (patch.velocity_scale === undefined ? 1 : patch.velocity_scale));
      if (patch.engine === "drum_kit") {
        if (sound) {
          opts.post = pickPost(sound);
        }
        this.triggerDrum(pitch, vel, opts);
        return null;
      }
      const now = this._when(opts);
      let noteDur = Math.max(0.06, Math.min(hold ? HOLD_SEC : 4, dur || 0.3));
      const baseEnv = patch.envelope || { attack_sec: 0.008, decay_sec: 0.12, sustain_level: 0.65, release_sec: 0.1 };
      const env = Object.assign({}, baseEnv);
      if (sound && patch.engine !== "karplus") {
        if (sound.attack !== undefined) {
          env.attack_sec = sound.attack;
        }
        if (sound.release !== undefined) {
          env.release_sec = sound.release;
        }
      }
      const amp = Math.max(0.02, Math.min(0.5, (vel / 127) * 0.32)) * opts.gain;
      const gain = ctx.createGain();
      let source;

      if (patch.engine === "sample") {
        const entry = this._samples.get(patch.sample_id);
        if (!entry || !entry.buffer) {
          return null; // still decoding — silently skip rather than play a wrong sound
        }
        source = ctx.createBufferSource();
        source.buffer = entry.buffer;
        const root = entry.meta.root_pitch === undefined ? 60 : entry.meta.root_pitch;
        source.playbackRate.value = patch.pitch_tracking === false ? 1 : Math.pow(2, (pitch - root) / 12);
        if (patch.one_shot) {
          noteDur = Math.max(0.01, entry.buffer.duration / source.playbackRate.value); // the whole hit
        }
        if (entry.meta.loop_start !== null && entry.meta.loop_start !== undefined) {
          const rate = entry.buffer.sampleRate;
          source.loop = true;
          source.loopStart = entry.meta.loop_start / rate;
          source.loopEnd = entry.meta.loop_end / rate;
        }
      } else {
        source = ctx.createOscillator();
        source.type = patch.engine === "karplus" ? "sawtooth" : OSC_TYPES[patch.waveform] || "sine";
        source.frequency.setValueAtTime(midiToFreq(pitch), now);
      }

      let node = source;
      let cutoff = patch.engine === "karplus" ? 700 + (patch.brightness || 0.6) * 4200 : patch.cutoff_hz;
      let resonance = patch.resonance || 0;
      if (sound && patch.engine !== "karplus") {
        if (sound.cutoff !== undefined) {
          cutoff = sound.cutoff < FILTER_OPEN_HZ ? sound.cutoff : null;
        }
        if (sound.resonance !== undefined) {
          resonance = sound.resonance;
        }
      }
      if (cutoff) {
        const filter = ctx.createBiquadFilter();
        filter.type = "lowpass";
        filter.frequency.setValueAtTime(cutoff, now);
        if (resonance > 0 || patch.engine !== "karplus") {
          filter.Q.setValueAtTime(filterQ(resonance), now);
        }
        if (patch.engine === "karplus") {
          filter.frequency.exponentialRampToValueAtTime(Math.max(200, cutoff * 0.25), now + noteDur);
        }
        node.connect(filter);
        node = filter;
      }
      const drive = sound && sound.drive !== undefined && patch.engine !== "karplus" ? sound.drive : patch.engine === "karplus" ? 0 : patch.drive || 0;
      if (drive > 0) {
        const shaper = ctx.createWaveShaper();
        shaper.curve = driveCurve(drive);
        node.connect(shaper);
        node = shaper;
      }

      const attack = Math.max(0.002, env.attack_sec);
      const release = Math.max(0.02, env.release_sec);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.linearRampToValueAtTime(amp, now + attack);
      let sustain = amp;
      if (patch.engine === "karplus") {
        const ring = Math.max(0.15, Math.min(4, -1 / Math.log(patch.decay || 0.996) / 90));
        gain.gain.exponentialRampToValueAtTime(0.0008, now + Math.min(noteDur + (patch.tail_sec || 0.18), ring + attack));
      } else {
        sustain = Math.max(0.0001, amp * (env.sustain_level === undefined ? 0.65 : env.sustain_level));
        gain.gain.linearRampToValueAtTime(sustain, now + attack + Math.max(0.001, env.decay_sec || 0));
        gain.gain.setValueAtTime(sustain, now + Math.max(noteDur, attack));
        gain.gain.exponentialRampToValueAtTime(0.0008, now + Math.max(noteDur, attack) + release);
      }
      const out = this._voiceOut(sound && patch.engine === "karplus" ? Object.assign({}, opts, { post: pickPost(sound) }) : opts);
      node.connect(gain);
      gain.connect(out);
      source.start(now);
      const stopAt = now + noteDur + release + (patch.tail_sec || 0) + 0.05;
      source.stop(stopAt);
      if (!hold) {
        return null;
      }
      return {
        release: (when) => {
          const t = Math.max(ctx.currentTime, when || 0);
          try {
            gain.gain.cancelScheduledValues(t);
            gain.gain.setValueAtTime(Math.max(0.0001, gain.gain.value || sustain), t);
            gain.gain.exponentialRampToValueAtTime(0.0008, t + release);
            source.stop(t + release + 0.05);
          } catch (err) {
            /* already stopped */
          }
        },
      };
    }

    dispatchWindow(prevTime, nextTime, state) {
      const chart = state.activeChart;
      if (!chart) {
        return;
      }
      const speed = state.speed || 1.0;

      if (state.metronomeEnabled && Array.isArray(chart.beats)) {
        for (let i = 0; i < chart.beats.length; i += 1) {
          const b = chart.beats[i];
          if (b.time_sec > prevTime && b.time_sec <= nextTime) {
            this.triggerMetronome(Boolean(b.is_downbeat));
          }
        }
      }

      if (!state.audioEnabled) {
        return;
      }

      const events = Array.isArray(chart.backing_events) && chart.backing_events.length > 0
        ? chart.backing_events
        : [];
      for (let i = 0; i < events.length; i += 1) {
        const ev = events[i];
        if (ev.time_sec > prevTime && ev.time_sec <= nextTime) {
          this.triggerNote(ev.pitch, ev.duration_sec / speed, ev.velocity, ev.preset);
        }
      }
    }
  }

  function sameSampleMeta(a, b) {
    const keys = ["id", "frame_count", "sample_rate", "root_pitch", "loop_start", "loop_end"];
    return Boolean(a && b) && keys.every((k) => (a[k] === undefined ? null : a[k]) === (b[k] === undefined ? null : b[k]));
  }

  /** The per-voice post chain fields of a sound override (for voices without their own filter). */
  function pickPost(sound) {
    const post = {};
    ["attack", "cutoff", "resonance", "drive"].forEach((k) => {
      if (sound[k] !== undefined) {
        post[k] = sound[k];
      }
    });
    return Object.keys(post).length ? post : null;
  }

  RSDaw.WebSynth = WebSynth;
  RSDaw.decodeAudio = decodeAudio;
  RSDaw.SynthFx = { FILTER_OPEN_HZ: FILTER_OPEN_HZ, CHORUS: CHORUS, filterQ: filterQ, driveCurve: driveCurve, applySensitivity: applySensitivity, pickPost: pickPost };
  RSDaw.midiToFreq = midiToFreq;
})(typeof window !== "undefined" ? window : globalThis);
