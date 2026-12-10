/* RS Studio DAW — Multi-zone sampler for the RockShiny preset library (web/presets/)
 *
 * A preset maps keys to recorded samples ("zones": root, key range, velocity layer, tuning,
 * optional sustain loop) or, for drum kits, GM keys to one-shot pads with choke groups (an open
 * hi-hat is cut by the closed one). Sample packs are small scripts holding MP3 data URIs; they are
 * loaded on demand (works from file:// too) and decoded once per session. Decoded AudioBuffers are
 * context-independent, so the same buffers serve live playback and offline WAV rendering.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  /** The zone that plays `pitch` at normalized velocity `vel01` (nearest root if none covers it). */
  function pickZone(sampler, pitch, vel01) {
    const zones = (sampler && sampler.zones) || [];
    if (zones.length === 0) {
      return null;
    }
    const v = Math.max(0, Math.min(1, vel01));
    let fallback = null;
    let fallbackDist = Infinity;
    for (let i = 0; i < zones.length; i += 1) {
      const z = zones[i];
      const inKeys = pitch >= z.lo && pitch <= z.hi;
      const layer = z.vel || [0, 1];
      const inVel = v >= layer[0] && (v < layer[1] || (layer[1] >= 1 && v <= 1));
      if (inKeys && inVel) {
        return z;
      }
      const dist = Math.abs(z.root - pitch) + (inVel ? 0 : 0.5);
      if (dist < fallbackDist) {
        fallbackDist = dist;
        fallback = z;
      }
    }
    return fallback;
  }

  /** Drum-kit pad for a GM key, or null. */
  function kitPad(sampler, pitch) {
    const kit = sampler && sampler.kit;
    return kit ? kit[String(pitch)] || null : null;
  }

  /** Playback rate for a zone (semitone offset + zone/preset tuning in cents + octave shift). */
  function zoneRate(zone, pitch, controls) {
    const c = controls || {};
    const semis = pitch - zone.root + 12 * (c.octave || 0) + ((zone.tune || 0) + 100 * (c.tune || 0)) / 100;
    return Math.pow(2, semis / 12);
  }

  /** Linear amplitude: velocity sensitivity blends between constant level and full velocity. */
  function velocityGain(vel01, controls, zoneGainDb) {
    const c = controls || {};
    const sens = c.velocity === undefined ? 0.6 : c.velocity;
    const curve = 1 - sens + sens * Math.max(0, Math.min(1, vel01));
    return curve * Math.pow(10, ((zoneGainDb || 0) + (c.volume || 0)) / 20);
  }

  function decodeAudio(ctx, arrayBuffer) {
    if (RSDaw.decodeAudio) {
      return RSDaw.decodeAudio(ctx, arrayBuffer);
    }
    return new Promise((resolve, reject) => {
      const ret = ctx.decodeAudioData(arrayBuffer, resolve, reject);
      if (ret && typeof ret.catch === "function") {
        ret.catch(() => null);
      }
    });
  }

  function base64ToArrayBuffer(dataUri) {
    const b64 = String(dataUri).slice(String(dataUri).indexOf(",") + 1);
    const bin = global.atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes.buffer;
  }

  class LibrarySampler {
    constructor(options) {
      const opts = options || {};
      const library = opts.library || global.RSDawLibrary || { presets: [] };
      this.library = library;
      this.base = opts.base === undefined ? "" : opts.base;
      this._byId = new Map(library.presets.map((p) => [p.id, p]));
      this._packs = new Map(); // pack name -> Promise<AudioBuffer[]>
      this._buffers = new Map(); // pack name -> AudioBuffer[] (ready)
      this._chokes = new WeakMap(); // bus object -> Map(group -> [voices])
    }

    preset(id) {
      return this._byId.get(id) || null;
    }

    has(id) {
      const p = this._byId.get(id);
      return Boolean(p && p.engine === "sampler");
    }

    _packName(preset) {
      const path = preset.sampler.samples || "";
      return path.replace(/^.*\//, "").replace(/\.js$/, "");
    }

    isReady(id) {
      const p = this.preset(id);
      return Boolean(p && p.sampler && this._buffers.has(this._packName(p)));
    }

    _loadScript(src) {
      return new Promise((resolve, reject) => {
        const doc = global.document;
        if (!doc) {
          reject(new Error("no document"));
          return;
        }
        const el = doc.createElement("script");
        el.src = src;
        el.async = true;
        el.onload = () => resolve();
        el.onerror = () => reject(new Error("Could not load " + src));
        doc.head.appendChild(el);
      });
    }

    /** Load + decode a preset's sample pack (cached; shared packs load once). */
    load(ctx, id) {
      const preset = this.preset(id);
      if (!preset || preset.engine !== "sampler") {
        return Promise.reject(new Error("Unknown instrument preset " + id));
      }
      const pack = this._packName(preset);
      if (this._packs.has(pack)) {
        return this._packs.get(pack);
      }
      const promise = this._loadScript(this.base + "presets/samples/" + pack + ".js")
        .then(() => {
          const entries = global.RSStudioSamples || [];
          const entry = entries.find((e) => e[0] === pack);
          if (!entry) {
            throw new Error("Sample pack " + pack + " did not register");
          }
          return Promise.all(
            entry[1].map(
              (uri) =>
                new Promise((resolve, reject) => {
                  decodeAudio(ctx, base64ToArrayBuffer(uri)).then(resolve, reject);
                })
            )
          );
        })
        .then((buffers) => {
          this._buffers.set(pack, buffers);
          // Free the base64 text once decoded.
          const entries = global.RSStudioSamples || [];
          const idx = entries.findIndex((e) => e[0] === pack);
          if (idx >= 0) {
            entries.splice(idx, 1);
          }
          return buffers;
        })
        .catch((err) => {
          this._packs.delete(pack);
          throw err;
        });
      this._packs.set(pack, promise);
      return promise;
    }

    /**
     * Schedule one note. `out` = {dry: AudioNode, wet: AudioNode|null, key: any} (a track bus).
     * `overrides` replace preset controls (a track's sound: attack, release, cutoff, resonance,
     * drive, velocity). Returns false when the pack is not decoded yet (callers load presets
     * before playing), true for a silent key, else a voice handle {release(when)}.
     */
    play(ctx, out, id, pitch, when, durationSec, velocity, overrides) {
      const preset = this.preset(id);
      if (!preset || !preset.sampler) {
        return false;
      }
      const buffers = this._buffers.get(this._packName(preset));
      if (!buffers) {
        return false;
      }
      const s = preset.sampler;
      const c = overrides ? Object.assign({}, preset.controls || {}, overrides) : preset.controls || {};
      const vel01 = Math.max(0, Math.min(1, (velocity || 100) / 127));
      const t0 = Math.max(ctx.currentTime, when || 0);
      let buffer;
      let rate = 1;
      let loop = null;
      let oneShot = Boolean(s.oneShot);
      let gainDb = 0;
      let group = null;
      if (s.kit) {
        const pad = kitPad(s, pitch);
        if (!pad) {
          return true; // no pad on this key: silent, like a real kit
        }
        buffer = buffers[pad.sample];
        gainDb = pad.gain || 0;
        group = pad.group || null;
        oneShot = true;
      } else {
        const zone = pickZone(s, pitch, vel01);
        if (!zone) {
          return true;
        }
        buffer = buffers[zone.sample];
        rate = zoneRate(zone, pitch, c);
        loop = zone.loop;
        gainDb = zone.gain || 0;
      }
      if (!buffer) {
        return true;
      }

      const src = ctx.createBufferSource();
      src.buffer = buffer;
      src.playbackRate.setValueAtTime(rate, t0);
      if (loop && loop[1] > loop[0] && !oneShot) {
        src.loop = true;
        src.loopStart = loop[0];
        src.loopEnd = loop[1];
      }
      let node = src;
      if ((c.cutoff || 20000) < 19000) {
        const filter = ctx.createBiquadFilter();
        filter.type = "lowpass";
        filter.frequency.setValueAtTime(c.cutoff, t0);
        filter.Q.setValueAtTime(0.7 + (c.resonance || 0) * 12, t0);
        node.connect(filter);
        node = filter;
      }
      if ((c.drive || 0) > 0) {
        const shaper = this._shaper(ctx, c.drive);
        node.connect(shaper);
        node = shaper;
      }
      const env = ctx.createGain();
      const amp = 0.5 * velocityGain(vel01, c, gainDb);
      const attack = Math.max(0.002, c.attack || 0);
      const release = Math.max(0.02, c.release === undefined ? 0.2 : c.release);
      const natural = buffer.duration / rate;
      const noteEnd = oneShot ? t0 + natural : t0 + Math.max(0.03, durationSec || 0.3);
      env.gain.setValueAtTime(0, t0);
      env.gain.linearRampToValueAtTime(amp, t0 + attack);
      let stopAt;
      if (oneShot) {
        stopAt = t0 + natural + 0.01;
      } else {
        const relStart = Math.max(t0 + attack, noteEnd);
        env.gain.setValueAtTime(amp, relStart);
        env.gain.linearRampToValueAtTime(0, relStart + release);
        stopAt = Math.min(relStart + release + 0.02, loop ? Infinity : t0 + natural + 0.02);
      }
      node.connect(env);
      env.connect(out.dry);
      if (out.wet && (c.reverb || 0) > 0) {
        const send = ctx.createGain();
        send.gain.value = c.reverb;
        env.connect(send);
        send.connect(out.wet);
      }
      src.start(t0);
      src.stop(stopAt);
      const voice = {
        src: src,
        env: env,
        /** Note-off for held (live) notes: release from now instead of the scheduled end. */
        release: (at) => {
          if (oneShot) {
            return;
          }
          const t = Math.max(ctx.currentTime, at || 0);
          try {
            env.gain.cancelScheduledValues(t);
            env.gain.setValueAtTime(Math.min(amp, Math.max(0, env.gain.value)), t);
            env.gain.linearRampToValueAtTime(0, t + release);
            src.stop(t + release + 0.02);
          } catch (err) {
            /* already stopped */
          }
        },
      };
      if (group) {
        this._choke(out, group, t0, voice);
      }
      return voice;
    }

    _shaper(ctx, drive) {
      if (!this._shapers) {
        this._shapers = new WeakMap();
      }
      let byDrive = this._shapers.get(ctx);
      if (!byDrive) {
        byDrive = new Map();
        this._shapers.set(ctx, byDrive);
      }
      const key = Math.round(drive * 100);
      if (!byDrive.has(key)) {
        const curve = new Float32Array(1024);
        const k = 1 + drive * 8;
        for (let i = 0; i < curve.length; i += 1) {
          const x = (i / (curve.length - 1)) * 2 - 1;
          curve[i] = Math.tanh(k * x) / Math.tanh(k);
        }
        byDrive.set(key, curve);
      }
      const shaper = ctx.createWaveShaper();
      shaper.curve = byDrive.get(key);
      return shaper;
    }

    /** Choke groups: a new hi-hat hit cuts the previous one on the same bus. */
    _choke(out, group, t0, voice) {
      let groups = this._chokes.get(out);
      if (!groups) {
        groups = new Map();
        this._chokes.set(out, groups);
      }
      const prev = groups.get(group);
      if (prev) {
        try {
          prev.env.gain.cancelScheduledValues(t0);
          prev.env.gain.setTargetAtTime(0, t0, 0.008);
          prev.src.stop(t0 + 0.05);
        } catch (err) {
          /* already stopped */
        }
      }
      groups.set(group, voice);
    }
  }

  RSDaw.LibrarySampler = LibrarySampler;
  RSDaw.SamplerMath = { pickZone: pickZone, kitPad: kitPad, zoneRate: zoneRate, velocityGain: velocityGain, base64ToArrayBuffer: base64ToArrayBuffer };
})(typeof window !== "undefined" ? window : globalThis);
