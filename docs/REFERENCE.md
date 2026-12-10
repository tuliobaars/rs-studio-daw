# RS Studio DAW — Technical Reference

Complete reference for the CLI tools, Python engines (`rs_daw/`), HTTP REST API, Studio DAW workspace, preset library, highway benchmarks, pure-Python MP3 codec, upload packager, and test suites.

---

## Quickstart & CLI Options

```bash
python3 -m rs_daw quickstart
```

| Option | Effect |
| --- | --- |
| `--open` | Also open the studio in your default browser |
| `--port 9000` | Serve on another port (`0` = any free port) |
| `--no-serve` | Verify everything, then exit (handy for CI); exit code 1 on any problem |
| `--regenerate` | Rebuild all fixtures even if they exist |
| `--data-dir DIR` | Where sessions, custom timbres, and samples are stored (default `studio_data/`) |

Optionally, `pip install -e .` (works offline with `--no-build-isolation`) installs the `rs-daw` command globally. `python3 -m rs_daw …` and `python3 -m rs_daw.cli …` are equivalent.

### Individual CLI Tools

```bash
python3 -m rs_daw generate-fixtures
python3 -m rs_daw inspect-midi fixtures/blues_shuffle_e.mid
python3 -m rs_daw build-chart fixtures/drop_d_riff.mid -o /tmp/drop_d.chart.json
python3 -m rs_daw analyze-wav fixtures/blues_shuffle_e.wav
python3 -m rs_daw serve --port 8765
python3 -m rs_daw import-presets path/to/rockshiny/presets        # refresh instrument/loop library
python3 -m rs_daw decode-audio take.mp3 -o take.wav --mono        # MP3 natively; M4A/OGG/FLAC need ffmpeg
python3 -m rs_daw export-session studio_data/sessions/ses_0001.json -o exports/ --loops 4
python3 -m rs_daw package                                         # reproducible upload zip in dist/
```

### Quantize & Chord Progression CLI

```bash
# Swing-quantize a MIDI file to a triplet-feel 1/8 grid, leaving drums untouched
python3 -m rs_daw.cli quantize-midi fixtures/blues_shuffle_e.mid -o /tmp/swung.mid \
    --grid 1/8 --swing 66 --skip-drums

# Expand a preset into MIDI + playable highway chart (guitar + bass)
python3 -m rs_daw.cli generate-progression --key Am --preset andalusian --pattern strum \
    -o /tmp/andalusian.mid --chart-out /tmp/andalusian.chart.json

# Parse custom Roman numerals or generate deterministically from a seed
python3 -m rs_daw.cli generate-progression --key Bb --progression "ii7:2 V7:2 Imaj7" --instrument keys
python3 -m rs_daw.cli generate-progression --key D --mode dorian --seed 42 --length 6 --sevenths --cadence plagal
python3 -m rs_daw.cli list-progression-presets
```

Percent options (`--swing`, `--strength`, `--window`) accept `62`, `62%`, or `62.5`. Invalid input exits with code `2` and a JSON error on stderr.

---

## Core Python Modules (`rs_daw/`)

- **`rs_daw/midi.py`**: Standard MIDI File (SMF format 0 & 1) binary parser/writer, VLQ codec, running status, tempo & time-signature maps, tick/second conversion, note pairing, synthetic MIDI builder.
- **`rs_daw/instruments.py`**: Guitar, bass, keyboard, and drum profiles, 8 built-in tunings (E Standard, Drop D, Eb Standard, Open G, DADGAD, 4/5-string Bass), dynamic-programming fretboard note & chord solver, GM catalog, playability heuristics.
- **`rs_daw/audio.py`**: Pure-Python PCM synthesis (`wave`/`struct`), ADSR envelopes, Karplus-Strong plucked strings, additive/subtractive waveforms with resonant low-pass filter, drum kit voices, stereo pan/gain mixer with soft-clipping limiter, RMS/peak analysis, 16-bit WAV I/O, and the `TimbreRegistry`.
- **`rs_daw/quantize.py`**:
  - Grids `1/1`…`1/64` + triplets (`1/8T`, `1/16T`, …) using exact `Fraction` ticks, rounded half-up at output.
  - Bar-relative grid restarting on every bar line (7/8, 5/4, and mid-song meter changes stay aligned).
  - MPC-style swing 0.5–0.75 (`pair_start + swing × 2 × step`), strength, catch window, optional end quantization, and same-pitch overlap repair.
  - `quantize_midi` rewrites only note on/off events (preserving CC, program, pitch-bend, meta, sysex verbatim); `GrooveGrid.warp` / `swing_warp_tick` provide monotonic piecewise-linear swing warping. Idempotent at full strength.
- **`rs_daw/progression.py`**:
  - Roman numerals (`I-V-vi-IV`, `ii7-V7-Imaj7`, `viiø7`, `vii°7`, `III+`, `V7/V`), chord symbols (`Am F C G/B`, `Bbmaj7`, `F#m7b5`), per-chord durations (`ii7:2 V7:2 Imaj7:4`).
  - Chromatic Roman convention against the major scale of the tonic, letter-based enharmonic spelling, harmonic function labels (`tonic`, `predominant`, `dominant`, `applied`, `borrowed`, `chromatic`).
  - Seeded first-order functional-harmony Markov chain over 8 diatonic modes with exact start and cadence constraints (`authentic`, `plagal`, `half`, `deceptive`, `none`).
  - Viterbi voice-leading (minimal semitone motion for keys; idiomatic fret-playable shapes via `solve_chord_voicing` for guitar). 12 presets (`pop`, `canon`, `jazz_ii_v_i`, `blues_12bar`, `andalusian`, `applied_dominants`, …).
- **`rs_daw/session.py`**:
  - `LoopSession`: 1–64 bars, up to 16 tracks, per-track timbre, gain/pan, mute/solo, tuning, take-tagged notes, and `sound` overrides.
  - Record modes (`overdub`, `replace`, `punch`), input in `ticks`/`beats`/`seconds`, wrap-around looping, non-destructive quantize keeping `raw_start_tick` / `raw_duration_ticks` with `restore_timing`, 100-step atomic undo/redo, MIDI import, and `.mid`/`.wav`/`.chart.json` exports (loop-length WAV folds release tails back to the start for click-free loops).
- **`rs_daw/sampler.py`, `rs_daw/effects.py`, `rs_daw/mp3.py`, `rs_daw/codecs.py`**:
  - `SynthPatch` validated JSON patches (`karplus`, `waveform`, `sample`, `drum_kit`, `library`) with `resonance`, `drive`, and `velocity_sensitivity`.
  - Example patch:
    ```json
    {"id": "glass-bell", "name": "Glass Bell", "engine": "waveform", "waveform": "sine",
     "family": "keyboard", "envelope": {"attack_sec": 0.002, "release_sec": 0.4}, "cutoff_hz": 4000}
    ```
  - Pure-Python `mp3.py` (minimp3 port): mono, stereo, joint stereo, CRC, bit reservoir, LAME/Xing gapless trimming — matches FFmpeg within `1e-5` across all 1,276 library samples at ~3× real time.
  - Browser-to-server sampler parity: correlation `> 0.995` in headless Chromium vs. Python. M4A/AAC, OGG, and FLAC decode via `ffmpeg` (or `afconvert` on macOS) when available.

---

## HTTP REST API (`python3 -m rs_daw serve`)

| Method & path | Purpose |
| --- | --- |
| `GET /api/sessions` · `POST /api/sessions` | List / create (`title`, `bpm`, `time_signature`, `loop_bars`, or `demo`) |
| `GET` · `DELETE /api/sessions/{sid}` | Full session JSON / delete |
| `POST /api/sessions/{sid}/settings` | Change title, tempo, meter, loop length |
| `POST /api/sessions/{sid}/tracks` | Add a track (`timbre`, `name`, `tuning_id`, `gain`, `pan`, `program`) |
| `POST` · `DELETE /api/sessions/{sid}/tracks/{tid}` | Update (`mute`, `solo`, `gain`, `pan`, `timbre`, `sound`, …) / remove |
| `POST /api/sessions/{sid}/tracks/{tid}/record` | Record a take (`notes`, `mode`, `units`, `quantize`, `take_name`, `punch_range`) |
| `POST /api/sessions/{sid}/tracks/{tid}/quantize` · `/restore-timing` · `/clear` | Quantize from raw / restore played timing / clear track |
| `DELETE /api/sessions/{sid}/tracks/{tid}/takes/{take}` | Remove one take |
| `POST /api/sessions/{sid}/undo` · `/redo` | Undo / redo history |
| `POST /api/sessions/{sid}/progression` | Generate a chord progression into new chord + bass tracks |
| `GET /api/demos` · `POST /api/sessions/{sid}/loops` | List 8 demo songs / add a library loop (`loop_id`, `transpose`) |
| `GET /api/sessions/{sid}/export.mid` · `export.wav` · `export.chart.json` | Downloads (`?loops=`, `include_muted=`, `sample_rate=`); WAV includes `X-RSDaw-Render: exact\|sampled` |
| `GET` · `POST /api/timbres` | List / register a patch (`?overwrite=1`) |
| `GET` · `DELETE /api/timbres/{id}` | Get / delete (`409` while a session uses it) |
| `GET /api/timbres/{id}/preview.wav` | Audition (`?pitch=C4&duration=1&velocity=100`) |
| `GET` · `POST /api/samples` | List / upload WAV, MP3, or M4A (`?id=&root=A3&loop_start=&loop_end=`) |
| `GET /api/samples/{id}` · `/wav` · `DELETE` | Metadata / audio / delete |

**Concurrency, Errors & Local CSRF Security:**
- Every session edit returns `{"session": …}`; pass `expected_revision` to receive `409` on concurrent edits.
- Errors return JSON `{"error": …}` (`400`, `403`, `404`, `405`, `409`, `413`, `415`).
- JSON endpoints require `Content-Type: application/json`, and any `POST`/`DELETE` with a foreign `Origin` header is rejected with `403`.

```bash
JSON='Content-Type: application/json'
curl -s -H "$JSON" localhost:8765/api/sessions -d '{"title": "Jam", "bpm": 96, "loop_bars": 2}'
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks -d '{"timbre": "plucked_clean"}'
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks/trk_1/record \
     -d '{"notes": [["E2", 0, 1], ["G2", 1, 1]], "quantize": {"grid": "1/8"}}'
curl -s -H 'Content-Type: audio/wav' 'localhost:8765/api/samples?id=my-cello&root=A2' --data-binary @cello.wav
curl -s -H "$JSON" localhost:8765/api/sessions/ses_0001/tracks/trk_1 -d '{"sound": {"cutoff": 900, "reverb": 0.3}}'
curl -s -o loop.wav 'localhost:8765/api/sessions/ses_0001/export.wav?loops=4'
```

---

## Studio Workspace, Demo Songs & Preset Library

| Area | What it does |
| --- | --- |
| **Library: Instruments** | 149 sampled instruments across 12 families + **Custom** sounds. Search, filter, audition, add track, swap track sound, **Import sound…** (YIN pitch detection, zero-crossing auto-loop, live synth preview, JSON export/import). |
| **Library: Loops** | 30 riffs and loops previewed at session BPM and tiled/transposed onto new tracks (drum loops never transpose). |
| **Library: Chords** | Roman-numeral / symbol / seeded progression builder with function colors and guitar voicings. |
| **Arrangement** | Session picker, **New ▾** (empty, starter, or 8 demo songs), transport, metronome, undo/redo, live **Groove** strip (grid, swing, strength, Apply, Restore timing). |
| **Notes** | Swung-grid piano roll & named-pad drum editor; computer keyboard (`A W S E D F T G Y H U J K O L P ; '`, `Z`/`X` octave) + Web MIDI (`web/app/webmidi.js` with sustain CC 64 & hot-plug) + **Capture**. |
| **Dock: Track / Mixer / Chart** | Per-track **Sound** controls (attack, release, cutoff, resonance, drive, chorus, reverb, velocity), live channel-strip mixer with meters, and on-demand fretboard chart / 3D Highway export. |

**8 Bundled Demo Songs:** *Funk Night* (104, E), *House Party* (124, C), *Rock Drive* (128, E), *Jazz Club* (132, G), *Lo-fi Study* (78, C), *Trance Lift* (136, A), *Island Breeze* (112, C), *Chip Trap* (140, C).

**Preset Library (`web/presets/`):** Imported from RockShiny (`python3 -m rs_daw import-presets <dir>`) with validation for IDs, key ranges, paths, and riff references (byte-identical on re-run). The 16 *From songs* presets come from copyright-free recordings ("Edyn", "Hyper Techno 2", "Happy Epic", "City BGM").

---

## Highway Performance Benchmarks (30 / 60 fps)

`web/app/framegov.js` auto-selects 60 fps on capable hardware (≥4 cores, ≥4 GB RAM, no reduced-motion/Save-Data) or 30 fps on constrained devices, adapting dynamically. `web/highway/renderer.js` caches static scenery offscreen, binary-searches visible notes, batches gems per string, avoids per-frame allocations, and syncs DOM UI at 10 Hz.

Measured in headless Chromium on the blues fixture:

| Metric | Before | Now |
| --- | --- | --- |
| DOM queries per second during playback | ~550 | 0 |
| Canvas calls per frame | 160 | 63 |
| Frame work | — | ~0.5 ms |

---

## Packaging & Testing

```bash
python3 -m rs_daw package    # -> dist/rs-studio-daw.zip (byte-reproducible, ~18 MB)
```

Excludes VCS metadata, caches, `studio_data/`, and `dist/`. Fails (exit code `2`) if any file > 10 MB, total > 50 MB, or hygiene rules fail (loose `.mp3`/`.m4a`, editor/agent artifacts). Customize with `--max-file-mb` / `--max-total-mb`.

```bash
python3 -m pytest -q
```

- **JS unit tests (`tests/js/`)**: run under Node when available (groove parity, clock/recorder, renderer, Web MIDI, Jam follower, sound controls, pitch/loop detection).
- **Offline Playwright UI suite (`tests/test_playwright_ui.py`)**: boots `create_server("127.0.0.1", 0)`, blocks all outbound network requests, mocks a Web MIDI keyboard, and verifies recording, Capture, chords, non-destructive quantize, custom sound import, browser-vs-server WAV parity, 3D highway, and Jam Room.

---

## Scope (v1 → v2) & Known Limits

- **v1 baseline:** MIDI I/O, fretboard solver, offline synthesis, deterministic fixtures, 3D highway preview.
- **v2 additions:** Swing/grid quantizer, Markov/Viterbi chord progression engine, multi-track loop recorder, custom sample editor & track FX (chorus/reverb), Web MIDI + Jam Room, RockShiny preset library & 8 demo songs, pure-Python MP3 decoder with server-side library sample rendering, adaptive 30/60 fps highway, and upload packager.
- **Known limits:**
  - Web MIDI is tested with a mocked MIDI device rather than physical hardware.
  - Firefox and WebKit Playwright suites require installing those browsers separately.
  - Server WAV export folds stereo samples to mono before panning (the browser preserves stereo).
  - Server reverb uses a Schroeder reverb while the browser uses convolution reverb (similar decay, not sample-identical).
