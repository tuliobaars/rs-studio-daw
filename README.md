# RS Studio DAW

An offline-first loop DAW: multi-track recording from the computer keyboard or a MIDI keyboard, a 149-instrument sample library with 30 riffs and loops, your own imported sounds, per-track sound controls, a mixer, a piano roll, non-destructive groove quantizing, chord progressions, and a **Jam room** where a band follows your tempo and dynamics. It is written in Python 3.11+ with only the standard library (including a pure-Python MP3 decoder), plus vanilla JS. A 3D note-highway chart preview exports parts to its sister project, RockShiny.

## Preview

| | |
|---|---|
| ![Multi-track Loop Studio & 149 instruments](docs/screenshots/01-studio-daw.jpg)<br>**Multi-track Loop Studio & Piano Roll** | ![Adaptive-tempo Jam Room](docs/screenshots/02-jam-room.jpg)<br>**Adaptive-tempo Jam Room** |
| ![3D Note Highway preview](docs/screenshots/03-highway-3d.jpg)<br>**3D Note Highway preview** | ![Song library & tunings](docs/screenshots/04-home-songs.jpg)<br>**Song library & tunings** |

## Highlights

- **Pure Python Standard Library Backend (`rs_daw/`)**:
  - `rs_daw/midi.py`: Standard MIDI File (SMF format 0 & 1) binary parser and writer, VLQ codec, running status, tempo & time-signature maps, tick/second conversion, note pairing, and synthetic MIDI builder.
  - `rs_daw/instruments.py`: Guitar, bass, keyboard, and drum profiles, 8 built-in tunings (E Standard, Drop D, Eb Standard, Open G, DADGAD, 4/5-string Bass), dynamic-programming fretboard note & chord solver, chord/scale helpers, GM catalog, and playability heuristics.
  - `rs_daw/audio.py`: Pure-Python PCM synthesis (`wave`/`struct`), ADSR envelopes, Karplus-Strong plucked strings, additive/subtractive waveforms with one-pole low-pass filtering, drum kit voices, stereo pan/gain mixer with soft-clipping limiter, RMS/peak analysis, and 16-bit WAV I/O.
  - `rs_daw/chart.py`, `rs_daw/fixtures.py`, `rs_daw/cli.py`, `rs_daw/server.py`: Song & arrangement chart compiler, deterministic synthetic `.mid`/`.wav`/`.chart.json` fixture generator, CLI tools, and offline local HTTP preview server.
  - v2: `rs_daw/quantize.py`, `rs_daw/progression.py`, `rs_daw/session.py`, and the timbre registry in `rs_daw/audio.py` (see below).
  - `rs_daw/mp3.py` + `rs_daw/codecs.py`: a pure-Python MP3 decoder (WAV/MP3 natively, M4A/OGG/FLAC through ffmpeg when installed); `rs_daw/sampler.py`: the library sampler for server renders; `rs_daw/effects.py`: filter, drive, chorus and reverb; `rs_daw/package.py`: the upload packager.
- **100% Offline Vanilla JS/HTML/CSS Studio (`web/`)**:
  - `web/studio/`: the **Studio DAW** (the main route): instrument and loop library, multi-track loop recorder, lanes and piano roll/drum editor, mixer, track sound controls, custom sound editor, chord builder, live swing/quantize, and client-side WAV mixdown.
  - `web/jam/`: the **Jam room**: a library band that follows your tempo and dynamics.
  - `web/presets/`: the RockShiny preset library (149 multi-sample instruments, 30 riffs and loops).
  - `web/home/`: Synthetic fixture library browser, arrangement launcher, and interactive tuning/instrument reference cards.
  - `web/highway/`: 3D-perspective HTML5 Canvas note highway renderer with 6 color-coded string lanes, fret numbers, sustain tails, chord brackets, beat grid, section looping, and offline Web Audio API synth preview.
  - `web/app/`: Reactive state store, offline/local-API loader, precision playback transport, Web MIDI input (`webmidi.js`), design tokens, and keyboard shortcuts.

## Quickstart

One command, no dependencies beyond Python 3.11+ and fully offline:

```bash
python3 -m rs_daw quickstart
```

It checks the bundled fixtures and regenerates any that are missing. It then inspects every MIDI file, validates every highway chart, analyzes every WAV, starts the studio server, confirms it with a health check, and serves the studio at `http://127.0.0.1:8765/` until you press Ctrl+C.

| Option | Effect |
| --- | --- |
| `--open` | Also open the studio in your default browser |
| `--port 9000` | Serve on another port (`0` = any free port) |
| `--no-serve` | Verify everything, then exit (handy for CI); exit code 1 on any problem |
| `--regenerate` | Rebuild all fixtures even if they exist |
| `--data-dir DIR` | Where sessions, custom timbres, and samples are stored (default `studio_data/`) |

Optionally, `pip install -e .` (works offline with `--no-build-isolation`) adds an `rs-daw` command, so `rs-daw quickstart` works from any directory.

### Individual tools

The steps that quickstart automates are still available on their own:

```bash
python3 -m rs_daw generate-fixtures
python3 -m rs_daw inspect-midi fixtures/blues_shuffle_e.mid
python3 -m rs_daw build-chart fixtures/drop_d_riff.mid -o /tmp/drop_d.chart.json
python3 -m rs_daw analyze-wav fixtures/blues_shuffle_e.wav
python3 -m rs_daw serve --port 8765
python3 -m rs_daw import-presets path/to/rockshiny/presets   # refresh the instrument/loop library
python3 -m rs_daw decode-audio take.mp3 -o take.wav --mono     # MP3 natively; M4A/OGG/FLAC need ffmpeg
python3 -m rs_daw package                                       # clean upload zip in dist/ (size-checked)
```

`python3 -m rs_daw …` and `python3 -m rs_daw.cli …` are equivalent.

## v2 Creator Engines (Python core)

Two deterministic, standard-library-only engines power the upcoming Creator/Studio mode.

### Swing / grid quantizer — `rs_daw/quantize.py`

- Grids `1/1`…`1/64` plus triplets (`1/8T`, `1/16T`, …); all math uses exact `Fraction` ticks, rounded half-up only at output.
- **Bar-relative grid**: lines restart at every bar derived from the tempo map's time signatures, so swing pairs never straddle a bar line (7/8, 5/4, and mid-song meter changes stay aligned).
- **Swing** 0.5–0.75 (MPC-style 50–75%): the odd step of each complete pair moves to `pair_start + swing × 2 × step`.
- **Strength** (fraction moved), **window** (catch range as a fraction of a step), optional **end quantization**, and same-pitch **overlap repair** (merge notes collapsed onto one tick, truncate overlaps).
- `quantize_midi` rewrites only note on/off events (CC, program, pitch-bend, meta, and sysex are preserved verbatim) and returns a `QuantizeReport`. `quantize_notes` works on in-memory `MidiNote`s.
- `GrooveGrid.warp` / `swing_warp_tick`: a monotonic piecewise-linear swing time-warp used by generators; `grid_lines` returns swung grid ticks for piano-roll drawing.
- Idempotent: re-quantizing already-quantized material at full strength is a no-op.

### Chord-progression engine — `rs_daw/progression.py`

- **Notation**: Roman numerals (`I-V-vi-IV`, `ii7-V7-Imaj7`, `viiø7`, `vii°7`, `III+`), applied chords (`V7/V`), chord symbols (`Am F C G/B`, `Bbmaj7`, `F#m7b5`), per-chord durations (`ii7:2 V7:2 Imaj7:4`). Separators: space, `-`, `,`, `|`, `>`.
- Roman degrees are measured against the **major scale of the tonic** (chromatic convention), so accidentals are explicit in every mode: A minor's `i-bVI-bIII-bVII` → `Am F C G`.
- **Letter-based spelling** (Eb major's ♭VII is `Db`, F# major's vii° is `E#dim`) and harmonic **function labels** (tonic / predominant / dominant / applied / borrowed / chromatic).
- **Generator**: seeded first-order functional-harmony Markov chain over 8 diatonic modes with exact start and cadence constraints (`authentic`, `plagal`, `half`, `deceptive`, `none`), via integer backward message passing plus `random.Random(seed).randrange`.
- **Voice leading**: Viterbi search with integer costs (keyboard: minimal semitone motion; guitar: fret-playable shapes verified by `solve_chord_voicing`, root/slash bass on the lowest string, minimal fretting-hand shift). By default it yields idiomatic 4-voice open shapes, e.g. `x3201x` (C), `3200xx` (G), `x0221x` (Am), and the A7/D7/E7 blues shapes (`--voices` changes the count).
- `progression_to_midi`: block / strum / arpeggio patterns, optional bass track, swing, and chord symbols as `META_TEXT` events. The output compiles straight into highway charts.
- 12 presets (`pop`, `canon`, `jazz_ii_v_i`, `blues_12bar`, `andalusian`, `applied_dominants`, …).

### v2 CLI

```bash
# Swing-quantize a MIDI file to a triplet-feel 1/8 grid, leaving drums untouched
python3 -m rs_daw.cli quantize-midi fixtures/blues_shuffle_e.mid -o /tmp/swung.mid --grid 1/8 --swing 66 --skip-drums

# Expand a preset into MIDI + a playable highway chart (guitar + bass arrangements)
python3 -m rs_daw.cli generate-progression --key Am --preset andalusian --pattern strum \
    -o /tmp/andalusian.mid --chart-out /tmp/andalusian.chart.json

# Parse your own progression, or generate one deterministically from a seed
python3 -m rs_daw.cli generate-progression --key Bb --progression "ii7:2 V7:2 Imaj7" --instrument keys
python3 -m rs_daw.cli generate-progression --key D --mode dorian --seed 42 --length 6 --sevenths --cadence plagal

python3 -m rs_daw.cli list-progression-presets
```

Percent options (`--swing`, `--strength`, `--window`) accept `62`, `62%`, or `62.5`. Invalid input exits with code 2 and a JSON error on stderr.

## Loop Recorder & Custom Timbres (v2 backend)

### Loop sessions: `rs_daw/session.py`

A `LoopSession` is a fixed-length loop (tempo, meter, 1–64 bars) with up to 16 tracks. Each track has a timbre, gain/pan, mute/solo, an optional tuning (used for highway charts), and notes tagged with the **take** that recorded them.

- **Record modes**
  - `overdub`: merge notes into the track; a new note at the same pitch and tick replaces the old one.
  - `replace`: clear the track first.
  - `punch`: erase notes that start inside a punch range, then record.
- **Time units and looping**: input can be `ticks`, `beats`, or `seconds`. Notes played on later passes wrap around the loop, and note tails are clipped at the loop end.
- **Quantize-on-record** (v2 swing/grid quantizer), **per-track quantize**, **delete take**, **clear track**.
- **Non-destructive quantize**: every note keeps its *raw* (as-played) timing (`raw_start_tick`, `raw_duration_ticks`) next to the timing that plays. Quantizing always starts again from the raw timing, so changing the groove never compounds, and `restore_timing` puts the performance back. Notes you draw or drag in the editor take their new position as their raw timing; untouched notes keep theirs. Older session files load with raw = played timing.
- **Track sound**: a `sound` object per track overrides the instrument's attack, release, cutoff, resonance, drive, chorus, reverb and velocity response (see *Track sound* below). It is saved with the session and used by both the Studio and server renders.
- **Mute/solo**: a muted track stays silent even when soloed.
- **Undo/redo**: every edit is atomic (rolled back on error) and forms one labelled undo step, with history capped at 100 steps. Rollbacks and undo keep track objects in place.
- **Import**: `import_midi` turns any MIDI file into tracks and extends the loop to fit; the server uses it to put generated progressions straight into a session.
- **Export**
  - `.mid`: one marker per loop pass, so passes show up as highway sections.
  - `.wav`: each track's timbre/gain/pan; by default the WAV is exactly loop-length, with the release tail folded back to the start so it loops without a click.
  - `.chart.json`: guitar and bass arrangements use each track's tuning.
- Sessions save to JSON with atomic writes. Undo history is kept in memory only.

### Timbre engine: `rs_daw/audio.py`

- **`SynthPatch`**: a validated JSON patch. Unknown keys are rejected so typos are caught. Four engines:
  - `karplus`: plucked string;
  - `waveform`: sine/triangle/saw/square/epiano/bass_finger with ADSR + low-pass;
  - `sample`: a recorded sample with ADSR, optional low-pass, optional pitch tracking, and `one_shot` (always play the whole sample, e.g. drum hits);
  - `drum_kit`: the GM drum map.
- Every custom patch can also set `resonance` (0–1; turns the low-pass into the same resonant biquad as Web Audio), `drive` (0–1 tanh saturation for `waveform`/`sample`) and `velocity_sensitivity` (0 = fixed level, 1 = full velocity response).
- **Library presets** (`engine: "library"`) render their **real samples** on the server too: `rs_daw/sampler.py` is a port of the browser sampler (zones, velocity layers, tuning, sustain loops, kit pads with choke groups, envelope, filter, drive, chorus and reverb sends). It decodes the MP3 sample packs with the built-in decoder and caches them (in memory, and as WAVs under `studio_data/cache/`). A test renders the same notes in headless Chromium and in Python: correlation > 0.995. If a pack cannot be decoded, the renderer falls back to a stand-in synth voice.
- **Built-ins**: the 7 v1 presets are read-only built-in patches and render bit-for-bit the same as v1. The committed fixture WAVs are the regression test.
- **Samples**: local WAVs in any integer PCM format (8/16/24/32-bit, mono or stereo) are downmixed to mono and stored at 16-bit. They play at any pitch through one linear-interpolation pass that handles both pitch shift and sample-rate conversion, with optional sustain loop points. Interpolation is linear, with no band-limiting filter.
- **`TimbreRegistry`**: built-ins plus custom patches and samples, optionally persisted under `studio_data/timbres/` and `studio_data/samples/`.

Example patch:

```json
{"id": "glass-bell", "name": "Glass Bell", "engine": "waveform", "waveform": "sine",
 "family": "keyboard", "envelope": {"attack_sec": 0.002, "release_sec": 0.4}, "cutoff_hz": 4000}
```

### HTTP API (`python3 -m rs_daw serve` or `quickstart`)

| Method & path | Purpose |
| --- | --- |
| `GET /api/sessions` · `POST /api/sessions` | List / create (`title`, `bpm`, `time_signature`, `loop_bars`) |
| `GET` · `DELETE /api/sessions/{sid}` | Full session JSON / delete |
| `POST /api/sessions/{sid}/settings` | Change title, tempo, meter, loop length |
| `POST /api/sessions/{sid}/tracks` | Add a track (`timbre`, `name`, `tuning_id`, `gain`, `pan`, `program`) |
| `POST` · `DELETE /api/sessions/{sid}/tracks/{tid}` | Update (`mute`, `solo`, `gain`, `pan`, `timbre`, `sound`, …) / remove |
| `POST /api/sessions/{sid}/tracks/{tid}/record` | Record a take (`notes`, `mode`, `units`, `quantize`, `take_name`, `punch_range`) |
| `POST /api/sessions/{sid}/tracks/{tid}/quantize` · `/restore-timing` · `/clear` | Quantize (from the raw timing) / put the played timing back / clear a track |
| `DELETE /api/sessions/{sid}/tracks/{tid}/takes/{take}` | Remove one take |
| `POST /api/sessions/{sid}/undo` · `/redo` | History |
| `POST /api/sessions/{sid}/progression` | Generate a chord progression into new chord + bass tracks |
| `GET /api/sessions/{sid}/export.mid` · `export.wav` · `export.chart.json` | Downloads (`?loops=`, `include_muted=`, `sample_rate=`). WAV responses carry `X-RSDaw-Render: exact` (synth voices only), `sampled` (library presets from their samples) or a stand-in note |
| `GET` · `POST /api/timbres` | List / register a patch (`?overwrite=1`) |
| `GET` · `DELETE /api/timbres/{id}` | Get / delete (409 while a session uses it) |
| `GET /api/timbres/{id}/preview.wav` | Audition (`?pitch=C4&duration=1&velocity=100`) |
| `GET` · `POST /api/samples` | List / upload a raw WAV, MP3 or M4A body (`?id=&root=A3&loop_start=&loop_end=`; M4A needs ffmpeg, else `415` with advice) |
| `GET /api/samples/{id}` · `/wav` · `DELETE` | Metadata / audio / delete |

**Session edits**
- Every edit returns `{"session": …}` with the full updated state.
- Pass `expected_revision` to get a `409` if another client changed the session first.

**Errors**
- Errors come back as JSON `{"error": …}`.
- `400` for invalid input, `404` for an unknown resource, `405` for the wrong method.
- `403` for a cross-site write, `409` for a revision or usage conflict, `413`/`415` for body size or type problems.

```bash
JSON='Content-Type: application/json'
curl -s -H "$JSON" localhost:8765/api/sessions -d '{"title": "Jam", "bpm": 96, "loop_bars": 2}'
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks -d '{"timbre": "plucked_clean"}'
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks/trk_1/record \
     -d '{"notes": [["E2", 0, 1], ["G2", 1, 1]], "quantize": {"grid": "1/8"}}'
curl -s -H 'Content-Type: audio/wav' 'localhost:8765/api/samples?id=my-cello&root=A2' --data-binary @cello.wav
curl -s -H 'Content-Type: audio/mpeg' 'localhost:8765/api/samples?id=my-horn&root=F3' --data-binary @horn.mp3
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks/trk_1 -d '{"sound": {"cutoff": 900, "reverb": 0.3}}'
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks/trk_1/restore-timing -d '{}'
curl -s -o loop.wav 'localhost:8765/api/sessions/ses_0001/export.wav?loops=4'
```

**Local security**
- JSON bodies must use `Content-Type: application/json`.
- Any POST/DELETE carrying a foreign `Origin` header is rejected with `403`.
- Together these stop other websites open in your browser from changing your local sessions (localhost CSRF).
- curl, scripts, and the studio's own pages are unaffected.

Saved sessions can also be exported without the server:

```bash
python3 -m rs_daw export-session studio_data/sessions/ses_0001.json -o exports/ --loops 4
```

## Studio DAW (web route)

The Studio is the app's home page whenever the local server runs (`python3 -m rs_daw quickstart`). On first use it opens the *Funk Night* demo song.

**Layout**

The Studio is a full-window workspace with three resizable areas:
- the **library** on the left;
- the **arrangement** on top;
- the **notes** editor and **dock** below.

Drag the dividers, or focus one and use the arrow keys (Shift for bigger steps, Home/End for min/max, double-click to reset). Sizes are remembered. Scrollbars follow the dark theme everywhere.

| Area | What it does |
| --- | --- |
| **Library: Instruments** | 149 sampled instruments in 12 families (keyboards, mallets, guitars, bass, strings, brass, woodwinds, synths, voices, world, drum kits, and "from songs"), plus your own sounds under **Custom**. Search, filter by family, ▶ audition, **+** add as a new track, **⇄** put it on the selected track, ✎ edit a custom sound. **Import sound…** opens the sound editor. |
| **Library: Loops** | 30 riffs and loops (drum beats, bass riffs, guitar licks, piano patterns, synth arps, melodic loops). ▶ previews a loop at the session tempo; **+** adds it as a track on its own instrument, tiled across the loop and optionally transposed (drum loops never transpose). |
| **Library: Chords** | The chord-progression builder: key, mode, preset / numerals / symbols / seeded generator, chords colour-coded by harmonic function with guitar shapes. Pick the chord and bass **sounds** from the library. |
| **Arrangement** | Session picker, **New ▾** (empty, starter, or any of the 8 demo songs), **Export ▾**. Below that: transport, loop length, BPM, meter, metronome, undo/redo, and the **Groove** strip (grid, swing, strength with a live preview, Apply, and **Restore timing**). Track lanes have M/S/× buttons, the instrument, volume and rename. |
| **Notes** | Piano roll for the selected track; snaps to the swung grid; click, drag, resize, delete. Drum kits switch to a **drum editor** with one named row per pad (Kick C2, Snare D2, Closed Hat F#2…). Play and record from the computer keyboard (`A W S E D F T G Y H U J K O L P ; '`, Z/X octave) or a **MIDI keyboard** (held notes sustain until released; sustain pedal; devices can be plugged in any time). Each loop pass becomes a take (overdub / replace / punch-in). **Capture** keeps what you just played over the running loop as a take, without having pressed record. |
| **Dock: Track** | The instrument card, the track's volume/pan, its editable **Sound** (attack, release, cutoff, resonance, drive, chorus, reverb, velocity — edited values are marked, **Reset** returns to the instrument's own sound), the kit pad map, and its takes (delete any one). |
| **Dock: Mixer** | A channel strip per track: level meter, fader, pan, M/S, plus a master fader. Mute, solo and fader moves act immediately, even on notes that are already sounding. |
| **Dock: Chart** | On-demand fretboard chart of a guitar/bass part. **Open in 3D Highway** or download the **chart for RockShiny**. It only renders while the tab is open. |

**Export**
- **WAV mixdown**: rendered in the browser with the real samples, your imported sounds and your mix (faders, pans, track sound, chorus, reverb). It is exactly the loop length, with the release tail folded to the start for seamless looping. The server's `export.wav` renders the same session in pure Python.
- **MIDI**: General MIDI programs match the instruments.
- **RockShiny chart**: the guitar/bass parts as a `.chart.json`.

**Why keep a highway at all?** RockShiny already is the practice player (real songs, bends, karaoke, speed trainer). Here the chart is only a **DAW tool**: it checks that a part you wrote is playable on guitar/bass, and exports it to RockShiny to practise. It is tucked in the dock and costs nothing while hidden. The 3D Note Highway route remains for previewing charts full-screen.

### Preset library (RockShiny)

`web/presets/` holds RockShiny's export:
- the preset JSON, verbatim, in `source/<family>/`;
- the sample packs (MP3 data URIs) in `samples/`;
- a generated catalog (`library.json` / `library.js`).

To update it from a newer RockShiny export:

```bash
python3 -m rs_daw import-presets path/to/rockshiny/presets
```

The importer validates every preset before writing anything. It checks the format, ids, families, key ranges, sample references, and that sample-pack paths can't escape the folder. It also checks that every riff names an instrument that exists. Re-running it is byte-identical.

- **Fidelity:** the browser and the server both play the real multi-zone samples: velocity layers, sustain loops, kit choke groups, envelope, filter, drive, chorus and reverb. Server-side WAV exports (API/CLI) decode the MP3 packs with the built-in decoder and report `X-RSDaw-Render: sampled`.
- **Provenance:** the 16 *From songs* presets (folder `source/from-songs/`) are cut from the copyright-free recordings "Edyn", "Hyper Techno 2", "Happy Epic" and "City BGM"; the inspector shows which recording a preset comes from.

### Demo songs

Eight multi-track songs are built from key- and tempo-compatible loops:

| Song | Genre | Tempo | Key |
| --- | --- | --- | --- |
| Funk Night | funk | 104 | E |
| House Party | house | 124 | C |
| Rock Drive | rock | 128 | E |
| Jazz Club | jazz | 132 | G |
| Lo-fi Study | lo-fi | 78 | C |
| Trance Lift | trance | 136 | A |
| Island Breeze | calypso | 112 | C |
| Chip Trap | trap | 140 | C |

They appear at the top of the **Song Library** and under **New ▾** in the Studio, and open as editable sessions. API: `GET /api/demos`, `POST /api/sessions {"demo": "funk-night"}`, and `POST /api/sessions/<sid>/loops {"loop_id": "walking-bass", "transpose": 0}` for single loops.

### Custom sounds (import your own recordings)

**Import sound…** (Instruments tab) opens the sound editor. Everything happens on your machine:

- **Load** a WAV, MP3, M4A/AAC, OGG or FLAC file (drop it or pick it). The browser decodes it; if it can't (for example AAC in some Chromium builds), the local server decodes it (ffmpeg, when installed).
- **See** the waveform. The **root note** is detected automatically (YIN pitch detection: note, Hz, cents, confidence); change it in the note menu if needed.
- **Loop**: tick *Sustain loop* and drag the yellow markers, type the times, or press **Auto** (rising zero crossings inside the sustain, with the seam matched for a smooth loop). *One-shot* plays the whole sample on every note (drums, effects).
- **Shape**: engine (the sample, or a synth waveform), ADSR, low-pass cutoff + resonance, drive, gain, velocity sensitivity, pitch tracking, and the track type (keys/other, guitar, bass, drums).
- **Hear it** on the preview keyboard, the computer keyboard or a MIDI keyboard — every change is live, through the same synth as playback.
- **Save**: the sample is uploaded as a mono 16-bit WAV (`POST /api/samples`) and the patch registered (`POST /api/timbres`). It appears under **Custom**; ⇄ puts it on a track. **Edit** re-opens it (saving overwrites); **Delete** refuses while a session still uses it.
- **Export JSON / Import JSON**: one file with the patch and its sample (base64 WAV), to move sounds between machines.

Imported sounds play in live playback, the Studio's WAV mixdown and the server's `export.wav`.

### Track sound

Each track's **Sound** section (Dock → Track) edits attack, release, cutoff, resonance, drive, chorus, reverb and velocity. Library presets start from their own settings; synth and custom sounds from their patch. Changes are audible while you drag, and are saved with the session as overrides (`"sound": {"cutoff": 900, "reverb": 0.3}`). Chorus is a modulated delay (18 ms ± 4 ms at 0.9 Hz) and reverb a send to the shared room, both per track; the same definitions are used by the browser and by `rs_daw/effects.py` on the server.

### MIDI keyboards

`web/app/webmidi.js` wraps Web MIDI for the whole app: one connection, shared by the Studio and the Jam room (whichever is open listens). Devices plugged in later connect automatically. Note-on with velocity 0 counts as note-off, and a **sustain pedal** (CC 64) holds notes until it is released. Notes sustain for as long as you hold them. Browsers without Web MIDI show "unsupported" and the computer keyboard keeps working.

### Jam room

A band made of library riffs (drums, bass, comping, sometimes a lead) plays with you. Pick a **style** (funk, rock, jazz swing, house, lo-fi, trance, latin, trap), a **key** (melodic parts transpose, folded to ±6 semitones; drums never do) and a **tempo**, press ▶, and play along on a MIDI keyboard or the computer keys.

- **Tempo following** (`web/jam/follower.js`): each note you play is compared with the band's (straight or swung) eighth-note grid; the early/late error nudges the band's phase toward you. The intervals between your notes (to the previous 1–3 notes, so swing and mixed rhythms work) give **your tempo**; the band moves toward it. **Follow strength** (0 = metronome, 100 % = follow fully), **tempo range** (±3–20 % around the chosen tempo) and **response** (slow/medium/fast) set how.
- **Dynamics**: how hard and how much you play sets the band's **energy**: levels rise, and when you play softly the band thins out (drums keep kick and hats, comping plays on the beat).
- **Meters**: band tempo, your tempo (with confidence), early/late timing in ms, energy, the beat, and a level per band part.
- **Save jam to Studio** turns the band (at the current tempo and key) and what you played in the last loop into a new Studio session.

### Highway performance: 30 or 60 fps, chosen per machine

- **Frame governor** (`web/app/framegov.js`): **Auto** starts at 60 fps on capable machines (≥ 4 cores, ≥ 4 GB, no Save-Data or reduced-motion preference) and at 30 fps otherwise. It then adapts: it drops to 30 when frames get expensive or the browser can't deliver 60 Hz, and returns to 60 only after sustained headroom. Its pacing keeps the *average* rate exact on 60/120/144 Hz displays. You can force **60** or **30** on the highway toolbar or by clicking the Studio's fps badge; the choice is remembered.
- **Lightweight renderer** (`web/highway/renderer.js`, shared by both highways):
  - static scenery is drawn once to an offscreen layer;
  - visible notes are found by binary search;
  - gems are batched into one path per string;
  - no per-frame allocations;
  - the canvas is sized to its CSS box times a device-pixel-ratio cap, so it's sharp on HiDPI screens and cheap on constrained ones;
  - at 30 fps it also drops glows, gradients and far-away labels.
- **No DOM work per frame:** the transport draws at the governor's rate, dispatches audio on every animation frame, and syncs the UI at 10 Hz. In the Studio the playheads are GPU-composited elements, so only the highway canvas repaints while playing.
- **Measured in headless Chromium** on the blues fixture:

  | | Before | Now |
  | --- | --- | --- |
  | DOM queries per second during playback | ~550 | 0 |
  | Canvas calls per frame | 160 | 63 |
  | Frame work | | ~0.5 ms |

  With 6× CPU throttling, Auto settles at 30 fps.

## Audio decoding

- `rs_daw/mp3.py` is a pure-Python MPEG-1/2/2.5 Layer III decoder, a port of minimp3 (public domain / MIT-0) as shipped in miniaudio: mono, stereo, joint stereo (mid-side and intensity), free-format, CRC, bit reservoir, and LAME/Xing gapless trimming. On every one of the library's 1,276 samples it matches FFmpeg within 1e-5 and to the exact sample count; it decodes about 3× faster than real time.
- `rs_daw/codecs.py` sniffs the format and decodes WAV and MP3 natively. M4A/AAC, OGG and FLAC go through `ffmpeg` (or `afconvert` on macOS) when one is installed; otherwise the error explains that the Studio's sound editor can import them (the browser decodes them).

## Packaging for upload

```bash
python3 -m rs_daw package            # -> dist/rs-studio-daw.zip
```

The archive contains the project under one folder and leaves out VCS metadata, caches, build output, `studio_data/` and `dist/`. It refuses (exit code 2, JSON error, nothing written) if any file exceeds 10 MB, the archive exceeds 50 MB, or a hygiene rule is broken (loose `.mp3`/`.m4a` files, agent/editor artifacts). Builds are byte-reproducible. `--max-file-mb` / `--max-total-mb` change the limits. Today's archive is about 18 MB; the largest file (the grand piano's sample pack) is 1.6 MB.

## Running Tests

```bash
python3 -m pytest -q
```

- The JS unit suites in `tests/js/` run under Node when `node` is installed (groove/quantizer parity, clock and recorder, renderer and transport, library UI, Web MIDI, Jam following, sound controls and the sound editor's pitch/loop detection).
- `tests/test_playwright_ui.py` is the offline browser suite. It boots `create_server("127.0.0.1", 0)`, blocks every request that would leave the machine, and mocks a Web MIDI keyboard. It covers recording and overdubs (computer keyboard and MIDI, sustain pedal, hot-plug, Capture), chord writing and generation, swing quantize with the raw timing kept and restored, track sound, custom sound import (WAV/MP3/M4A) changing playback and both WAV exports, server-vs-browser sampler parity, the 3D highway, the Jam room and standalone mode. It needs Playwright and Chromium (`pip install playwright && python3 -m playwright install chromium`); Firefox and WebKit run too when installed, otherwise they are skipped.

## Scope Note (v1 vs v2)

The v1 baseline covers core MIDI I/O, fretboard solving, offline synthesis, deterministic synthetic fixtures, and the 3D note highway preview. v2 adds, on the Python side:
- swing/grid quantization and chord-progression generation;
- the multi-track loop recorder;
- the custom timbre/sample engine;
- their HTTP API.

v2 also includes:
- the **Studio DAW**: library, recorder, lanes, piano roll and drum editor, mixer, chord builder, live groove, client mixdown;
- the RockShiny preset library and demo songs;
- the adaptive 30/60 fps chart preview.

v2 Creator/Studio additions in this release:
- custom sound import and editing, track sound controls with chorus and reverb;
- Web MIDI input (held notes, sustain pedal, hot-plug, Capture) and the Jam room;
- non-destructive quantize with restore;
- server-side rendering of the real library samples (pure-Python MP3 decoder);
- the upload packager.

Known limits:
- MIDI is tested with a mocked Web MIDI device, not real hardware;
- Firefox and WebKit runs of the browser suite need those Playwright browsers installed (this environment only has Chromium);
- the server renders tracks in mono before panning, so stereo samples are folded to mono there (the browser keeps them stereo);
- the server's reverb is a Schroeder reverb, the browser's a convolution with a generated impulse: similar decay, not identical.
