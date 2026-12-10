/* RS Studio DAW — Track sound controls: per-track overrides of an instrument's sound
 *
 * A track's `sound` object (stored in the session, see rs_daw.effects.SOUND_FIELDS) overrides
 * attack, release, filter cutoff/resonance, drive, chorus, reverb and velocity response. Library
 * presets start from their own controls; synth/sample timbres from their patch settings. The
 * same values drive live playback, the Studio's WAV export and the server's renderer.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const logMap = (lo, hi) => ({
    to: (v) => Math.round((1000 * Math.log(Math.max(lo, Math.min(hi, v)) / lo)) / Math.log(hi / lo)),
    from: (x) => Math.round(lo * Math.pow(hi / lo, x / 1000)),
  });
  const sqMap = (hi) => ({
    to: (v) => Math.round(Math.sqrt(Math.max(0, Math.min(hi, v)) / hi) * 1000),
    from: (x) => Math.round(hi * Math.pow(x / 1000, 2) * 1000) / 1000,
  });
  const linMap = (hi) => ({
    to: (v) => Math.round((Math.max(0, Math.min(hi, v)) / hi) * 1000),
    from: (x) => Math.round((x / 1000) * hi * 100) / 100,
  });
  const ms = (v) => (v < 0.005 ? "instant" : v >= 1 ? v.toFixed(2) + " s" : Math.round(v * 1000) + " ms");
  const pct = (v) => Math.round(v * 100) + "%";

  /** key, label, min, max, slider mapping, formatter, help */
  const FIELDS = [
    { key: "attack", label: "Attack", min: 0, max: 4, map: sqMap(4), fmt: ms, help: "Fade-in time of each note" },
    { key: "release", label: "Release", min: 0, max: 8, map: sqMap(8), fmt: ms, help: "Fade-out after the note ends" },
    { key: "cutoff", label: "Cutoff", min: 40, max: 20000, map: logMap(40, 20000), fmt: (v) => (v >= 19000 ? "open" : v >= 1000 ? (v / 1000).toFixed(1) + " kHz" : Math.round(v) + " Hz"), help: "Low-pass filter: lower is darker" },
    { key: "resonance", label: "Resonance", min: 0, max: 1, map: linMap(1), fmt: pct, help: "Filter peak at the cutoff" },
    { key: "drive", label: "Drive", min: 0, max: 1, map: linMap(1), fmt: pct, help: "Saturation" },
    { key: "chorus", label: "Chorus", min: 0, max: 1, map: linMap(1), fmt: pct, help: "Modulated-delay chorus on the track" },
    { key: "reverb", label: "Reverb", min: 0, max: 1, map: linMap(1), fmt: pct, help: "Send to the room reverb" },
    { key: "velocity", label: "Velocity", min: 0, max: 1, map: linMap(1), fmt: pct, help: "How much playing harder gets louder (0 = fixed level)" },
  ];  // prettier-ignore
  const FIELD_KEYS = FIELDS.map((f) => f.key);

  /** The instrument's own values (before any track override). */
  function baseSound(patch, preset) {
    const engine = patch ? patch.engine : null;
    if (engine === "library" && preset && preset.controls) {
      const c = preset.controls;
      return {
        attack: c.attack || 0, release: c.release === undefined ? 0.2 : c.release, cutoff: c.cutoff || 20000,
        resonance: c.resonance || 0, drive: c.drive || 0, chorus: c.chorus || 0, reverb: c.reverb || 0,
        velocity: c.velocity === undefined ? 0.6 : c.velocity,
      };  // prettier-ignore
    }
    const env = (patch && patch.envelope) || null;
    const ownEnvelope = engine === "waveform" || engine === "sample";
    return {
      attack: ownEnvelope && env ? env.attack_sec : 0,
      release: ownEnvelope && env ? env.release_sec : patch && patch.tail_sec ? patch.tail_sec : 0.1,
      cutoff: ownEnvelope && patch.cutoff_hz ? patch.cutoff_hz : 20000,
      resonance: ownEnvelope ? patch.resonance || 0 : 0,
      drive: ownEnvelope ? patch.drive || 0 : 0,
      chorus: 0,
      reverb: 0,
      velocity: patch && patch.velocity_sensitivity !== undefined ? patch.velocity_sensitivity : 1,
    };
  }

  /** Which controls do something for this timbre (release needs an envelope or sampler). */
  function appliesTo(patch) {
    const engine = patch ? patch.engine : null;
    const all = engine === "library" || engine === "waveform" || engine === "sample";
    return FIELD_KEYS.filter((k) => all || k !== "release");
  }

  function overrides(track) {
    const out = {};
    const s = (track && track.sound) || {};
    FIELD_KEYS.forEach((k) => {
      if (typeof s[k] === "number") {
        out[k] = s[k];
      }
    });
    return out;
  }

  /** Effective values = instrument values with the track's overrides on top. */
  function effective(track, patch, preset) {
    return Object.assign(baseSound(patch, preset), overrides(track));
  }

  /** Per-voice overrides passed to WebSynth.playPatch (chorus/reverb are bus effects). */
  function voiceSound(track) {
    const o = overrides(track);
    delete o.chorus;
    delete o.reverb;
    return Object.keys(o).length ? o : null;
  }

  /** Bus effect levels for a track: chorus + reverb send (library presets bring their own). */
  function busFx(track, patch, preset) {
    const e = effective(track, patch, preset);
    return { chorus: e.chorus, reverb: e.reverb };
  }

  function clampField(key, value) {
    const f = FIELDS.find((x) => x.key === key);
    if (!f || typeof value !== "number" || !isFinite(value)) {
      return null;
    }
    return Math.max(f.min, Math.min(f.max, value));
  }

  RSDaw.TrackSound = {
    FIELDS: FIELDS,
    FIELD_KEYS: FIELD_KEYS,
    baseSound: baseSound,
    appliesTo: appliesTo,
    overrides: overrides,
    effective: effective,
    voiceSound: voiceSound,
    busFx: busFx,
    clampField: clampField,
  };
})(typeof window !== "undefined" ? window : globalThis);
