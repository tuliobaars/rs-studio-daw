# RS Studio DAW

**An offline-first multi-track loop DAW written in pure Python 3.11+ standard library and vanilla JS — zero external dependencies, 149 multi-sample instruments, an adaptive-tempo Jam Room, pure-Python MP3 decoding, and 3D note-highway export to RockShiny.**

## Why RS Studio DAW?

- **Zero dependencies, 100% offline:** Runs straight on Python 3.11+ stdlib + vanilla HTML/JS/CSS — including a built-in pure-Python MP3 decoder (`rs_daw/mp3.py`) that matches FFmpeg within `1e-5`.
- **149 multi-sample instruments + 30 loops & 8 demo songs:** Play, record, and arrange immediately from your computer keyboard or a **Web MIDI keyboard** (sustain pedal, hot-plug, and Capture), or import your own recordings with automatic YIN root-pitch detection and zero-crossing auto-looping.
- **Non-destructive groove & smart harmony:** Experiment freely with bar-relative swing quantization (restore original played timing anytime) and a Markov + Viterbi chord progression generator with idiomatic guitar voicings.
- **Adaptive-tempo Jam Room:** Jam live with a band that tracks your tempo, phase, and dynamics in real time — then save the jam straight into a multi-track Studio session.
- **Browser-to-server render parity (>0.995):** Seamless loop `.wav` mixdowns, Standard MIDI (`.mid`), and `.chart.json` files for **RockShiny** render identically in the browser and headless Python.

## Quick Start

One command verifies bundled fixtures, starts the local server, and launches the Studio at `http://127.0.0.1:8765/` (opens the *Funk Night* demo on first run):

```bash
python3 -m rs_daw quickstart --open
```

- Add `--no-serve` for CI validation, `--port 9000` to change ports, or `pip install -e . --no-build-isolation` for a global `rs-daw` command.
- Full CLI tools, HTTP REST API, `curl` examples, and internals live in **[docs/REFERENCE.md](docs/REFERENCE.md)**.

---

## Multi-Track Loop Studio, Custom Sounds & Groove

The Studio workspace combines a resizable **library** (149 sampled instruments, 30 loops, chord builder), **arrangement lanes**, a **swung-grid piano roll / named-pad drum editor**, and a live **mixer & sound dock**:

- **Live recording & Capture:** Overdub, replace, or punch-in per loop pass from your computer keys or Web MIDI; **Capture** saves what you just played even when Record wasn't armed.
- **Non-destructive groove:** Live-preview grid, swing, and strength without compounding drift — raw timing is always preserved for one-click *Restore timing*.
- **Custom sounds & track FX:** Drop in WAV, MP3, M4A, OGG, or FLAC to auto-detect pitch, set sustain loops, and dial in per-track ADSR, resonant filter, drive, chorus, and reverb.

![Multi-track Loop Studio & 149 instruments](docs/screenshots/01-studio-daw.jpg)
*Multi-track Loop Studio: 149-instrument library, arrangement lanes, swung piano roll, and live track controls.*

---

## Adaptive-Tempo Jam Room

Pick a style (funk, rock, jazz swing, house, lo-fi, trance, latin, trap), a key, and a tempo — then play along. `web/jam/follower.js` compares your notes to the grid and nudges the band's tempo, phase, and rhythmic density to match your feel and dynamics, with live meters and one-click **Save jam to Studio**.

![Adaptive-tempo Jam Room](docs/screenshots/02-jam-room.jpg)
*Adaptive-tempo Jam Room: live tempo/phase follower, dynamic band energy, and instant export to a Studio session.*

---

## How It Works

Every session, groove, chord progression, sample decode, and mixdown runs locally with zero third-party packages — sharing the same sampler and effects definitions across Python and Web Audio.

![How RS Studio DAW works](docs/images/architecture.svg)

---

## 3D Note Highway, Chord Engine & Song Library

- **Chord progression engine (`rs_daw/progression.py`):** Parse Roman numerals (`ii7:2 V7:2 Imaj7`), chord symbols (`Am F C G/B`), or generate seeded progressions across 8 modes with Viterbi guitar & keyboard voice-leading.
- **Adaptive 30/60 fps 3D Highway (`web/highway/`):** Preview guitar/bass playability right in the Studio dock or full-screen — offscreen scenery caching and batched Canvas rendering deliver **0 DOM queries/sec** and **~0.5 ms** frame work — then export `.chart.json` straight to RockShiny.

| | |
|---|---|
| ![3D Note Highway preview](docs/screenshots/03-highway-3d.jpg)<br>**3D Note Highway Preview**: 6 color-coded string lanes, chord brackets, beat grid, and adaptive 30/60 fps governor. | ![Song library & tunings](docs/screenshots/04-home-songs.jpg)<br>**Song Library & Tunings**: 8 bundled multi-track demo songs, synthetic fixtures, and 8 built-in guitar/bass tunings. |

---

## Zero-Dependency Audio, Exports & Packaging

- **Pure-Python MP3 decoder (`rs_daw/mp3.py`):** Port of `minimp3` decoding WAV and MP3 natively at ~3× real time (matching FFmpeg within `1e-5` across all 1,276 library samples).
- **Seamless exports:** Export loop-length `.wav` (release tails folded to loop start for click-free playback), `.mid`, or `.chart.json` from the browser, REST API, or CLI (`python3 -m rs_daw export-session …`).
- **Reproducible upload bundles:** `python3 -m rs_daw package` builds a size- and hygiene-checked, byte-reproducible archive in `dist/rs-studio-daw.zip`.

---

## Testing & Technical Reference

```bash
python3 -m pytest -q
```

Runs the Python backend suite, Node JS unit suites (`tests/js/`), and offline Playwright Chromium UI tests (`tests/test_playwright_ui.py` with outbound network blocked and mocked Web MIDI).

For the complete CLI reference, HTTP REST API, `curl` examples, `SynthPatch` schema, highway benchmark table, and v1/v2 scope & known limits, see **[docs/REFERENCE.md](docs/REFERENCE.md)**.
