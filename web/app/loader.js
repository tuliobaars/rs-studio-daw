/* RS Studio DAW — Offline Chart, Catalog & Tuning Loader with Embedded Fallback */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const FALLBACK_TUNINGS = [
    {
      id: "e_standard",
      name: "E Standard",
      instrument_type: "guitar",
      string_count: 6,
      open_pitches: [40, 45, 50, 55, 59, 64],
      open_notes: ["E2", "A2", "D3", "G3", "B3", "E4"],
      max_fret: 22,
      lane_colors: ["#e5484d", "#f5c542", "#3b82f6", "#f97316", "#22c55e", "#a855f7"],
      description: "Standard 6-string guitar tuning (E2-A2-D3-G3-B3-E4).",
    },
    {
      id: "drop_d",
      name: "Drop D",
      instrument_type: "guitar",
      string_count: 6,
      open_pitches: [38, 45, 50, 55, 59, 64],
      open_notes: ["D2", "A2", "D3", "G3", "B3", "E4"],
      max_fret: 22,
      lane_colors: ["#e5484d", "#f5c542", "#3b82f6", "#f97316", "#22c55e", "#a855f7"],
      description: "Low 6th string dropped to D2 for one-finger power chords.",
    },
    {
      id: "eb_standard",
      name: "Eb Standard",
      instrument_type: "guitar",
      string_count: 6,
      open_pitches: [39, 44, 49, 54, 58, 63],
      open_notes: ["D#2", "G#2", "C#3", "F#3", "A#3", "D#4"],
      max_fret: 22,
      lane_colors: ["#e5484d", "#f5c542", "#3b82f6", "#f97316", "#22c55e", "#a855f7"],
      description: "Half-step down 6-string tuning.",
    },
    {
      id: "open_g",
      name: "Open G",
      instrument_type: "guitar",
      string_count: 6,
      open_pitches: [38, 43, 50, 55, 59, 62],
      open_notes: ["D2", "G2", "D3", "G3", "B3", "D4"],
      max_fret: 22,
      lane_colors: ["#e5484d", "#f5c542", "#3b82f6", "#f97316", "#22c55e", "#a855f7"],
      description: "Open G triad tuning suited for roots and slide riffs.",
    },
    {
      id: "bass_4_standard",
      name: "4-String Bass Standard",
      instrument_type: "bass",
      string_count: 4,
      open_pitches: [28, 33, 38, 43],
      open_notes: ["E1", "A1", "D2", "G2"],
      max_fret: 20,
      lane_colors: ["#e5484d", "#f5c542", "#3b82f6", "#f97316"],
      description: "Standard 4-string electric bass tuning (E1-A1-D2-G2).",
    },
  ];

  const FALLBACK_INSTRUMENTS = [
    {
      id: "electric_guitar_clean",
      name: "Electric Guitar (Clean)",
      family: "guitar",
      gm_program: 27,
      default_tuning_id: "e_standard",
      synth_preset: "plucked_clean",
      description: "Clean plucked string voice.",
    },
    {
      id: "electric_guitar_overdrive",
      name: "Electric Guitar (Overdrive)",
      family: "guitar",
      gm_program: 29,
      default_tuning_id: "drop_d",
      synth_preset: "plucked_drive",
      description: "Overdriven rock guitar voice.",
    },
    {
      id: "electric_bass_finger",
      name: "Electric Bass (Finger)",
      family: "bass",
      gm_program: 33,
      default_tuning_id: "bass_4_standard",
      synth_preset: "bass_finger",
      description: "Warm fingerstyle bass tone.",
    },
    {
      id: "studio_drum_kit",
      name: "Studio Drum Kit",
      family: "drums",
      gm_program: 0,
      default_tuning_id: null,
      synth_preset: "drum_kit",
      description: "Synthesized GM channel 10 percussion kit.",
    },
  ];

  function buildEmbeddedDemoChart() {
    const bpm = 108;
    const beatSec = 60 / bpm;
    const beats = [];
    for (let i = 0; i < 16; i += 1) {
      beats.push({
        index: i,
        measure: Math.floor(i / 4) + 1,
        beat_in_measure: (i % 4) + 1,
        tick: i * 480,
        time_sec: Number((i * beatSec).toFixed(4)),
        is_downbeat: i % 4 === 0,
      });
    }

    const riff = [
      [0, 0, 40, 0.0, 0.45, "E5", "ch_1"],
      [1, 2, 47, 0.0, 0.45, "E5", "ch_1"],
      [0, 0, 40, 0.5, 0.35, null, null],
      [1, 4, 49, 1.0, 0.45, null, null],
      [0, 0, 40, 1.5, 0.35, null, null],
      [1, 2, 47, 2.0, 0.45, null, null],
      [2, 2, 52, 2.5, 0.4, null, null],
      [3, 0, 55, 3.0, 0.45, null, null],
      [2, 2, 52, 3.5, 0.4, null, null],
    ];

    const notes = [];
    const backing = [];
    let counter = 0;
    for (let bar = 0; bar < 4; bar += 1) {
      const barBeat = bar * 4;
      for (let i = 0; i < riff.length; i += 1) {
        const item = riff[i];
        counter += 1;
        const tSec = Number(((barBeat + item[3]) * beatSec).toFixed(4));
        const durSec = Number((item[4] * beatSec).toFixed(4));
        notes.push({
          id: "demo_n_" + counter,
          time_sec: tSec,
          duration_sec: durSec,
          tick: Math.round((barBeat + item[3]) * 480),
          string_index: item[0],
          fret: item[1],
          pitch: item[2],
          velocity: 100,
          chord_id: item[6] ? item[6] + "_b" + bar : null,
          chord_name: item[5],
          technique: item[5] ? "power_chord" : item[1] === 0 ? "open" : "standard",
        });
        backing.push({
          time_sec: tSec,
          duration_sec: durSec,
          pitch: item[2],
          velocity: 96,
          channel: 0,
          preset: "plucked_clean",
        });
      }
      for (let b = 0; b < 4; b += 1) {
        const t = Number(((barBeat + b) * beatSec).toFixed(4));
        backing.push({
          time_sec: t,
          duration_sec: 0.12,
          pitch: b % 2 === 0 ? 36 : 38,
          velocity: 100,
          channel: 9,
          preset: "drum_kit",
        });
      }
    }

    const durationSec = Number((16 * beatSec).toFixed(4));
    return {
      schema_version: "1.0",
      id: "embedded_demo_blues",
      title: "Offline Demo Shuffle",
      artist: "Studio Session Band",
      description: "Embedded fallback E Standard shuffle available even without the local HTTP server.",
      bpm: bpm,
      time_signature: [4, 4],
      duration_sec: durationSec,
      ticks_per_beat: 480,
      beats: beats,
      sections: [
        { id: "sec_1", name: "Riff A", start_sec: 0, end_sec: Number((8 * beatSec).toFixed(4)), start_measure: 1, end_measure: 2 },
        { id: "sec_2", name: "Riff B", start_sec: Number((8 * beatSec).toFixed(4)), end_sec: durationSec, start_measure: 3, end_measure: 4 },
      ],
      arrangements: [
        {
          id: "arr_demo_guitar",
          name: "Lead Guitar (E Standard)",
          instrument_family: "guitar",
          synth_preset: "plucked_clean",
          tuning: FALLBACK_TUNINGS[0],
          track_index: 1,
          note_count: notes.length,
          notes: notes,
          difficulty: {
            score: 32.5,
            tier: "Intermediate",
            event_count: notes.length,
            notes_per_second: Number((notes.length / durationSec).toFixed(2)),
            avg_fret_shift: 1.4,
            max_fret: 4,
            chord_ratio: 0.11,
            open_note_ratio: 0.35,
            string_crossings: 4,
          },
          chord_symbols: ["E5"],
        },
      ],
      backing_events: backing,
    };
  }

  async function fetchJsonSafe(url) {
    if (typeof global.fetch !== "function" || (global.location && global.location.protocol === "file:")) {
      return null;
    }
    try {
      const response = await global.fetch(url, { cache: "no-store" });
      if (!response.ok) {
        return null;
      }
      return await response.json();
    } catch (_err) {
      return null;
    }
  }

  class StudioLoader {
    constructor() {
      this._chartCache = new Map();
      this._embeddedDemo = buildEmbeddedDemoChart();
    }

    async loadInitialBundle() {
      const [catalogRes, tuningsRes, instrumentsRes] = await Promise.all([
        fetchJsonSafe("/api/catalog"),
        fetchJsonSafe("/api/tunings"),
        fetchJsonSafe("/api/instruments"),
      ]);

      if (catalogRes && Array.isArray(catalogRes.songs) && catalogRes.songs.length > 0) {
        return {
          source: "local-server",
          catalog: catalogRes.songs,
          tunings: (tuningsRes && tuningsRes.tunings) || FALLBACK_TUNINGS,
          instruments: (instrumentsRes && instrumentsRes.instruments) || FALLBACK_INSTRUMENTS,
        };
      }

      const demo = this._embeddedDemo;
      return {
        source: "embedded-offline",
        catalog: [
          {
            id: demo.id,
            title: demo.title,
            artist: demo.artist,
            description: demo.description,
            bpm: demo.bpm,
            time_signature: demo.time_signature,
            duration_sec: demo.duration_sec,
            primary_tuning_id: "e_standard",
            difficulty_tier: "Intermediate",
            arrangements: demo.arrangements.map((arr) => ({
              id: arr.id,
              name: arr.name,
              family: arr.instrument_family,
              tuning_id: arr.tuning.id,
              tuning_name: arr.tuning.name,
              note_count: arr.note_count,
              difficulty: arr.difficulty,
            })),
          },
        ],
        tunings: FALLBACK_TUNINGS,
        instruments: FALLBACK_INSTRUMENTS,
      };
    }

    async loadSongChart(songId) {
      if (this._chartCache.has(songId)) {
        return this._chartCache.get(songId);
      }
      if (songId === this._embeddedDemo.id) {
        this._chartCache.set(songId, this._embeddedDemo);
        return this._embeddedDemo;
      }
      const remote = await fetchJsonSafe("/api/songs/" + encodeURIComponent(songId) + "/chart");
      if (remote && Array.isArray(remote.arrangements)) {
        this._chartCache.set(songId, remote);
        return remote;
      }
      return this._embeddedDemo;
    }

    parseLocalChartJson(text) {
      const parsed = JSON.parse(text);
      if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.arrangements)) {
        throw new Error("File is not a valid RS Studio DAW SongChart JSON.");
      }
      this._chartCache.set(parsed.id || "local_chart", parsed);
      return parsed;
    }
  }

  RSDaw.StudioLoader = StudioLoader;
  RSDaw.buildEmbeddedDemoChart = buildEmbeddedDemoChart;
  RSDaw.FALLBACK_TUNINGS = FALLBACK_TUNINGS;
})(typeof window !== "undefined" ? window : globalThis);
