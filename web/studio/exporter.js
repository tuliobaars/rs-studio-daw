/* RS Studio DAW — Client-side mixdown: render a session to WAV exactly as the Studio plays it
 *
 * Uses an OfflineAudioContext with the same WebSynth + LibrarySampler as live playback, so the
 * export contains the real RockShiny samples, track faders/pans and the reverb. The release tail
 * past the loop end is folded onto the start (seamless loop), matching the server's exporter.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const TAIL_SEC = 3.0;

  /** Fold everything after `loopFrames` back onto the start (soft-limited). */
  function foldTail(channels, loopFrames) {
    return channels.map((data) => {
      const out = new Float32Array(loopFrames);
      out.set(data.subarray(0, Math.min(loopFrames, data.length)));
      for (let i = loopFrames; i < data.length; i += 1) {
        const j = (i - loopFrames) % loopFrames;
        out[j] += data[i];
      }
      for (let i = 0; i < out.length; i += 1) {
        const v = out[i];
        out[i] = Math.abs(v) <= 0.95 ? v : Math.sign(v) * (0.95 + 0.05 * Math.tanh((Math.abs(v) - 0.95) / 0.05));
      }
      return out;
    });
  }

  /** 16-bit PCM WAV (interleaved) from Float32 channel arrays. */
  function encodeWav(channels, sampleRate) {
    const numCh = channels.length;
    const frames = numCh ? channels[0].length : 0;
    const bytes = 44 + frames * numCh * 2;
    const buf = new ArrayBuffer(bytes);
    const view = new DataView(buf);
    const text = (offset, s) => {
      for (let i = 0; i < s.length; i += 1) {
        view.setUint8(offset + i, s.charCodeAt(i));
      }
    };
    text(0, "RIFF");
    view.setUint32(4, bytes - 8, true);
    text(8, "WAVE");
    text(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, numCh, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * numCh * 2, true);
    view.setUint16(32, numCh * 2, true);
    view.setUint16(34, 16, true);
    text(36, "data");
    view.setUint32(40, frames * numCh * 2, true);
    let offset = 44;
    for (let i = 0; i < frames; i += 1) {
      for (let ch = 0; ch < numCh; ch += 1) {
        const v = Math.max(-1, Math.min(1, channels[ch][i]));
        view.setInt16(offset, Math.round(v * 32767), true);
        offset += 2;
      }
    }
    return buf;
  }

  function audibleTracks(session, includeMuted) {
    const soloed = session.tracks.some((t) => t.solo);
    return session.tracks.filter((t) => includeMuted || (!t.mute && (t.solo || !soloed)));
  }

  /**
   * Render a session mixdown. options: {patches: Map(id -> patch), sampler, samplesFrom (a live
   * WebSynth whose decoded custom samples are reused), loops = 1, sampleRate = 44100,
   * includeMuted = false}. Resolves to {wav: ArrayBuffer, seconds, peak}.
   */
  async function renderSessionWav(session, options) {
    const opts = Object.assign({ loops: 1, sampleRate: 44100, includeMuted: false }, options);
    const Offline = global.OfflineAudioContext || global.webkitOfflineAudioContext;
    if (!Offline) {
      throw new Error("This browser cannot render audio offline");
    }
    const loops = Math.max(1, Math.min(16, Math.round(opts.loops)));
    const loopSec = session.loop_seconds;
    const loopFrames = Math.round(loopSec * loops * opts.sampleRate);
    const ctx = new Offline(2, loopFrames + Math.round(TAIL_SEC * opts.sampleRate), opts.sampleRate);
    const synth = new RSDaw.WebSynth({ context: ctx, sampler: opts.sampler });
    synth.ensureContext();
    if (opts.samplesFrom) {
      synth.shareSamplesFrom(opts.samplesFrom); // custom (imported) samples, already decoded
    }
    const tracks = audibleTracks(session, opts.includeMuted);
    const libraryIds = tracks
      .map((t) => opts.patches.get(t.timbre))
      .filter((p) => p && p.engine === "library")
      .map((p) => p.library_id || p.id);
    await Promise.all(Array.from(new Set(libraryIds)).map((id) => opts.sampler.load(ctx, id)));

    const secPerTick = 60 / session.bpm / session.ticks_per_beat;
    const TS = RSDaw.TrackSound;
    tracks.forEach((track) => {
      const patch = opts.patches.get(track.timbre);
      const preset = opts.sampler && patch ? opts.sampler.preset(patch.library_id || patch.id) : null;
      const fx = TS ? TS.busFx(track, patch, preset) : { chorus: 0, reverb: 0 };
      synth.bus(track.id, { gain: track.gain, pan: track.pan, chorus: fx.chorus, reverb: fx.reverb });
      const sound = TS ? TS.voiceSound(track) : null;
      for (let k = 0; k < loops; k += 1) {
        const offset = k * loopSec;
        track.notes.forEach((n) => {
          synth.playPatch(patch, n.pitch, n.duration_ticks * secPerTick, n.velocity, {
            when: offset + n.start_tick * secPerTick,
            bus: track.id,
            sound: sound,
          });
        });
      }
    });
    const rendered = await ctx.startRendering();
    const channels = foldTail([rendered.getChannelData(0), rendered.getChannelData(1)], loopFrames);
    let peak = 0;
    channels.forEach((data) => {
      for (let i = 0; i < data.length; i += 1) {
        peak = Math.max(peak, Math.abs(data[i]));
      }
    });
    return { wav: encodeWav(channels, opts.sampleRate), seconds: loopSec * loops, peak: peak };
  }

  function downloadBlob(data, filename, type) {
    const doc = global.document;
    const url = global.URL.createObjectURL(new global.Blob([data], { type: type }));
    const a = doc.createElement("a");
    a.href = url;
    a.download = filename;
    doc.body.appendChild(a);
    a.click();
    a.remove();
    global.setTimeout(() => global.URL.revokeObjectURL(url), 4000);
  }

  RSDaw.StudioExporter = { renderSessionWav: renderSessionWav, encodeWav: encodeWav, foldTail: foldTail, downloadBlob: downloadBlob };
})(typeof window !== "undefined" ? window : globalThis);
