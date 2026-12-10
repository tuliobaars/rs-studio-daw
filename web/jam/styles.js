/* RS Studio DAW — Jam room band styles, built from the preset library's riffs & loops
 *
 * Each style is a band (drums, bass, comping, sometimes a lead texture) made of library riffs
 * that share a tempo and key (the same line-ups as the Studio's demo songs). `bandEvents` turns
 * a style into loop events for the LoopScheduler: drum riffs use absolute GM keys, melodic riffs
 * are transposed by the chosen key (folded into ±6 semitones), swing is applied like the
 * server's riff_notes (MPC ratio 0.5 + swing / 2), and shorter riffs are tiled to the loop.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const KEYS = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"];

  // role: drums | bass | comp | lead. transpose: fixed offset to put the riff in the style key.
  const JAM_STYLES = [
    { id: "funk", name: "Funk", bpm: 104, key: "E", parts: [
      { role: "drums", riff: "funk-groove", gain: 0.85 }, { role: "bass", riff: "funk-octaves" }, { role: "comp", riff: "funk-chops", gain: 0.7, pan: 0.3 }] },
    { id: "rock", name: "Rock", bpm: 128, key: "E", parts: [
      { role: "drums", riff: "rock-beat", gain: 0.85 }, { role: "bass", riff: "rock-eighths" }, { role: "comp", riff: "power-riff", gain: 0.7, pan: 0.25 }] },
    { id: "jazz", name: "Jazz swing", bpm: 132, key: "G", parts: [
      { role: "drums", riff: "jazz-swing", gain: 0.75 }, { role: "bass", riff: "walking-bass" }, { role: "comp", riff: "boogie-woogie", gain: 0.6, pan: 0.2 }] },
    { id: "house", name: "House", bpm: 124, key: "C", parts: [
      { role: "drums", riff: "house-beat", gain: 0.85 }, { role: "bass", riff: "house-bass" }, { role: "comp", riff: "house-piano", gain: 0.65, pan: 0.2 }] },
    { id: "lofi", name: "Lo-fi", bpm: 78, key: "C", parts: [
      { role: "drums", riff: "lofi-beat", gain: 0.8 }, { role: "comp", riff: "ballad-arpeggio", instrument: "felt-piano", gain: 0.7 },
      { role: "lead", riff: "music-box-lullaby", gain: 0.45, pan: 0.3 }] },
    { id: "trance", name: "Trance", bpm: 136, key: "A", parts: [
      { role: "drums", riff: "techno-drive", gain: 0.85 }, { role: "bass", riff: "acid-line", transpose: -3 },
      { role: "comp", riff: "trance-arp", gain: 0.55, pan: -0.25 }] },
    { id: "latin", name: "Latin / calypso", bpm: 112, key: "C", parts: [
      { role: "drums", riff: "latin-tumbao", gain: 0.8 }, { role: "comp", riff: "marimba-groove", gain: 0.7, pan: -0.2 },
      { role: "lead", riff: "steel-drum-calypso", transpose: -2, gain: 0.5, pan: 0.25 }] },
    { id: "trap", name: "Trap", bpm: 140, key: "C", parts: [
      { role: "drums", riff: "trap-beat", gain: 0.85 }, { role: "comp", riff: "string-ostinato", gain: 0.6, pan: -0.2 },
      { role: "lead", riff: "chip-arp", gain: 0.45, pan: 0.2 }] },
  ];  // prettier-ignore

  const KICK_HAT = new Set([35, 36, 42, 44, 46]);

  function keyIndex(name) {
    const alias = { Db: "C#", "D#": "Eb", Gb: "F#", "G#": "Ab", "A#": "Bb" };
    return KEYS.indexOf(alias[name] || name);
  }

  /** Semitones from the style key to `key`, folded into -6..+5 (keeps parts in register). */
  function keyShift(styleKey, key) {
    let d = keyIndex(key) - keyIndex(styleKey);
    d = ((d % 12) + 12) % 12;
    return d > 5 ? d - 12 : d;
  }

  function swingWarp(beat, swing) {
    const ratio = Math.min(0.75, 0.5 + (swing || 0) / 2);
    if (ratio <= 0.5) {
      return beat;
    }
    const pair = Math.floor(beat);
    const p = beat - pair;
    return pair + (p <= 0.5 ? p * 2 * ratio : ratio + (p - 0.5) * 2 * (1 - ratio));
  }

  /**
   * Loop events for a style: [{beat, durBeats, pitch, velocity (0..127), role, part, instrument,
   * drums}], sorted, plus the loop length in beats. `library` = RSDawLibrary.
   */
  function bandEvents(style, key, library) {
    const byId = new Map(((library && library.presets) || []).map((p) => [p.id, p]));
    const shift = keyShift(style.key, key || style.key);
    const parts = [];
    let loopBeats = 4;
    style.parts.forEach((part, index) => {
      const riff = byId.get(part.riff);
      if (!riff || !riff.pattern) {
        return;
      }
      const pat = riff.pattern;
      const len = (pat.bars || 1) * (pat.beats || 4);
      loopBeats = Math.max(loopBeats, len);
      parts.push({ part: part, index: index, riff: riff, pat: pat, len: len });
    });
    const events = [];
    parts.forEach((p) => {
      const pat = p.pat;
      const instrument = p.part.instrument || pat.preset;
      for (let offset = 0; offset < loopBeats - 1e-9; offset += p.len) {
        pat.notes.forEach((n) => {
          const pitch = pat.drums ? n.m : pat.root + n.m + (p.part.transpose || 0) + shift;
          events.push({
            beat: offset + swingWarp(n.t, pat.swing),
            durBeats: n.d,
            pitch: Math.max(0, Math.min(127, pitch)),
            velocity: Math.round(Math.max(0.05, Math.min(1, n.v || 0.8)) * 127),
            role: p.part.role,
            part: p.index,
            instrument: instrument,
            drums: Boolean(pat.drums),
            core: pat.drums ? KICK_HAT.has(n.m) : n.t % 1 === 0, // kept when the band thins out
          });
        });
      }
    });
    events.sort((a, b) => a.beat - b.beat || a.part - b.part || a.pitch - b.pitch);
    return { events: events, loopBeats: loopBeats, shift: shift };
  }

  /** Swing ratio the follower should expect from a style (its swung riffs). */
  function styleSwing(style, library) {
    const byId = new Map(((library && library.presets) || []).map((p) => [p.id, p]));
    let swing = 0;
    style.parts.forEach((part) => {
      const riff = byId.get(part.riff);
      if (riff && riff.pattern && riff.pattern.swing) {
        swing = Math.max(swing, riff.pattern.swing);
      }
    });
    return Math.min(0.75, 0.5 + swing / 2);
  }

  RSDaw.JamStyles = {
    KEYS: KEYS,
    STYLES: JAM_STYLES,
    keyShift: keyShift,
    swingWarp: swingWarp,
    bandEvents: bandEvents,
    styleSwing: styleSwing,
  };
})(typeof window !== "undefined" ? window : globalThis);
