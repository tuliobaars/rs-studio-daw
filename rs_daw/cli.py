"""Command-line interface for RS Studio DAW (MIDI inspection, charts, audio, fixtures, server)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from rs_daw.audio import (
    DEFAULT_SAMPLE_RATE,
    TimbreRegistry,
    analyze_audio,
    read_wav,
    render_midi_to_audio,
    write_wav,
)
from rs_daw.chart import compile_song_chart, list_supported_tunings
from rs_daw.codecs import CodecError, decode_audio_bytes
from rs_daw.fixtures import generate_all_fixtures
from rs_daw.instruments import INSTRUMENT_PROFILES
from rs_daw.library import import_rockshiny_presets
from rs_daw.midi import read_midi_file
from rs_daw.package import PackageError, build_package
from rs_daw.progression import (
    CADENCES,
    DIATONIC_MODES,
    INSTRUMENTS,
    PATTERNS,
    build_progression,
    list_progression_presets,
    progression_chart_tuning_overrides,
    progression_fret_voicings,
    progression_to_midi,
)
from rs_daw.quantize import SUPPORTED_GRIDS, QuantizeSettings, quantize_midi
from rs_daw.quickstart import run_quickstart
from rs_daw.server import default_project_root, serve_forever
from rs_daw.session import LoopSession


def _percent(text: str) -> float:
    """argparse type: '62', '62%', or '62.5' -> 0.62 / 0.625."""
    try:
        value = float(text.strip().rstrip("%"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a percentage, got {text!r}") from exc
    return value / 100.0


def _int_list(text: str) -> list[int]:
    try:
        return [int(part) for part in text.split(",") if part.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected comma-separated integers, got {text!r}") from exc


def _time_signature(text: str) -> tuple[int, int]:
    try:
        num, den = (int(part) for part in text.split("/"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a time signature like 4/4, got {text!r}") from exc
    return num, den


def _fail(message: str) -> int:
    print(json.dumps({"status": "error", "error": message}, indent=2), file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rs-daw",
        description="Offline MIDI, fretboard chart, audio synthesis, and 3D note highway CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect-midi", help="Inspect tracks, tempo, and note stats of a .mid file.")
    p_inspect.add_argument("midi_path", type=Path, help="Path to input .mid file.")

    p_chart = sub.add_parser("build-chart", help="Compile a .mid file into a highway SongChart JSON.")
    p_chart.add_argument("midi_path", type=Path, help="Path to input .mid file.")
    p_chart.add_argument("-o", "--output", type=Path, required=True, help="Output .chart.json path.")
    p_chart.add_argument("--song-id", default="", help="Optional song ID (defaults to filename stem).")
    p_chart.add_argument("--title", default="", help="Song title.")
    p_chart.add_argument("--artist", default="Studio Session Band", help="Artist label.")
    p_chart.add_argument("--tuning", default="", help="Optional tuning override ID applied to primary guitar track.")

    p_render = sub.add_parser("render-audio", help="Synthesize a .mid file into an offline 16-bit stereo .wav.")
    p_render.add_argument("midi_path", type=Path, help="Path to input .mid file.")
    p_render.add_argument("-o", "--output", type=Path, required=True, help="Output .wav path.")
    p_render.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE, help="Output WAV sample rate.")

    p_wav = sub.add_parser("analyze-wav", help="Analyze peak, RMS, dBFS, and clipping stats of a .wav file.")
    p_wav.add_argument("wav_path", type=Path, help="Path to input .wav file.")

    p_fix = sub.add_parser("generate-fixtures", help="Generate deterministic synthetic .mid/.wav/.chart.json fixtures.")
    p_fix.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=default_project_root() / "fixtures",
        help="Destination directory for fixtures.",
    )
    p_fix.add_argument("--no-audio", action="store_true", help="Skip WAV synthesis and only write MIDI + charts.")
    p_fix.add_argument("--sample-rate", type=int, default=16000, help="Fixture WAV sample rate.")

    p_quant = sub.add_parser("quantize-midi", help="Swing/grid-quantize the notes of a .mid file.")
    p_quant.add_argument("midi_path", type=Path, help="Path to input .mid file.")
    p_quant.add_argument("-o", "--output", type=Path, required=True, help="Output .mid path.")
    p_quant.add_argument("--grid", default="1/16", help=f"Grid note value ({', '.join(SUPPORTED_GRIDS)}).")
    p_quant.add_argument("--swing", type=_percent, default=0.5, help="Swing percent 50..75 (50 = straight, 66 = triplet).")
    p_quant.add_argument("--strength", type=_percent, default=1.0, help="Percent of distance moved toward the grid (0..100).")
    p_quant.add_argument("--window", type=_percent, default=1.0, help="Catch range as percent of one grid step (0..100).")
    p_quant.add_argument("--quantize-ends", action="store_true", help="Snap note ends too (default keeps durations).")
    p_quant.add_argument("--keep-overlaps", action="store_true", help="Do not merge/truncate same-pitch overlaps.")
    p_quant.add_argument("--tracks", type=_int_list, default=None, help="Comma-separated track indices (default: all).")
    p_quant.add_argument("--skip-drums", action="store_true", help="Leave GM percussion (channel 10) untouched.")

    p_prog = sub.add_parser("generate-progression", help="Parse, expand, or generate a voiced chord progression.")
    src = p_prog.add_mutually_exclusive_group()
    src.add_argument("--progression", default=None, help="Roman numerals or chord symbols, e.g. 'I-V-vi-IV' or 'Am F C G'.")
    src.add_argument("--preset", default=None, help="Named preset (see list-progression-presets).")
    p_prog.add_argument("--key", default="C", help="Tonic, e.g. C, F#, Bb, or Am for A minor.")
    p_prog.add_argument("--mode", default=None, help=f"Mode: {', '.join(DIATONIC_MODES)}.")
    p_prog.add_argument("--length", type=int, default=8, help="Chord count when generating.")
    p_prog.add_argument("--seed", type=int, default=0, help="Deterministic generator seed.")
    p_prog.add_argument("--cadence", choices=sorted(CADENCES), default="authentic", help="Ending cadence when generating.")
    p_prog.add_argument("--sevenths", action="store_true", help="Generate diatonic seventh chords.")
    p_prog.add_argument("--beats-per-chord", type=float, default=4.0, help="Default chord duration in beats.")
    p_prog.add_argument("--time-signature", type=_time_signature, default=(4, 4), help="Meter, e.g. 4/4 or 6/8.")
    p_prog.add_argument("--repeat", type=int, default=1, help="Loop the progression N times.")
    p_prog.add_argument("--voices", type=int, default=4, help="Voices per chord voicing.")
    p_prog.add_argument("--instrument", choices=INSTRUMENTS, default="guitar", help="Chord track instrument.")
    p_prog.add_argument("--tuning", default="e_standard", help="Guitar tuning ID for fret voicings.")
    p_prog.add_argument("--pattern", choices=PATTERNS, default="strum", help="Chord rhythm pattern for MIDI export.")
    p_prog.add_argument("--bpm", type=float, default=100.0, help="Tempo for MIDI export.")
    p_prog.add_argument("--swing", type=_percent, default=0.5, help="Swing percent 50..75 applied to eighth notes.")
    p_prog.add_argument("--no-bass", action="store_true", help="Omit the bass track.")
    p_prog.add_argument("-o", "--output", type=Path, default=None, help="Optional output .mid path.")
    p_prog.add_argument("--chart-out", type=Path, default=None, help="Optional output .chart.json highway chart.")

    sub.add_parser("list-progression-presets", help="Print built-in chord-progression presets as JSON.")

    sub.add_parser("list-tunings", help="Print supported guitar and bass tunings as JSON.")
    sub.add_parser("list-instruments", help="Print built-in instrument profiles as JSON.")

    p_serve = sub.add_parser("serve", help="Run the local offline preview HTTP server.")
    p_serve.add_argument("--host", default="127.0.0.1", help="Local bind host (default 127.0.0.1).")
    p_serve.add_argument("--port", type=int, default=8765, help="Local bind port (default 8765).")
    p_serve.add_argument("--fixtures-dir", type=Path, default=None, help="Override fixtures directory.")
    p_serve.add_argument(
        "--data-dir", type=Path, default=None, help="Sessions/timbres/samples directory (default: studio_data/)."
    )

    p_quick = sub.add_parser(
        "quickstart",
        help="One-step setup: ensure fixtures, verify MIDI/charts/audio, and launch the studio server.",
    )
    p_quick.add_argument("--host", default="127.0.0.1", help="Local bind host (default 127.0.0.1).")
    p_quick.add_argument("--port", type=int, default=8765, help="Local bind port (default 8765; 0 = any free port).")
    p_quick.add_argument("--fixtures-dir", type=Path, default=None, help="Override fixtures directory.")
    p_quick.add_argument("--data-dir", type=Path, default=None, help="Sessions/timbres/samples directory.")
    p_quick.add_argument("--regenerate", action="store_true", help="Regenerate fixtures even if they exist.")
    p_quick.add_argument("--no-serve", action="store_true", help="Verify everything, then exit instead of serving.")
    p_quick.add_argument("--open", action="store_true", help="Open the studio in the default web browser.")

    p_imp = sub.add_parser("import-presets", help="Import a RockShiny preset export into web/presets/.")
    p_imp.add_argument("source_dir", type=Path, help="Folder with <family>/*.json and samples/*.js (a RockShiny export).")
    p_imp.add_argument(
        "--dest", type=Path, default=default_project_root() / "web" / "presets", help="Destination (default: web/presets)."
    )

    p_export = sub.add_parser("export-session", help="Export a saved loop session JSON to .mid/.wav/.chart.json.")
    p_export.add_argument("session_path", type=Path, help="Path to a saved session (e.g. studio_data/sessions/ses_0001.json).")
    p_export.add_argument("-o", "--output-dir", type=Path, required=True, help="Destination directory.")
    p_export.add_argument("--formats", default="mid,wav,chart", help="Comma-separated subset of mid,wav,chart.")
    p_export.add_argument("--loops", type=int, default=1, help="Number of loop passes to export.")
    p_export.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE, help="WAV sample rate.")
    p_export.add_argument("--include-muted", action="store_true", help="Also export muted / non-soloed tracks.")
    p_export.add_argument(
        "--data-dir", type=Path, default=None, help="Timbre/sample directory (default: the session's studio_data/)."
    )

    p_pkg = sub.add_parser("package", help="Build a clean, reproducible upload .zip of the project (checks size limits).")
    p_pkg.add_argument("-o", "--output", type=Path, default=None, help="Archive path (default: dist/<project>.zip).")
    p_pkg.add_argument("--max-file-mb", type=float, default=10.0, help="Largest allowed file (default 10 MB).")
    p_pkg.add_argument("--max-total-mb", type=float, default=50.0, help="Largest allowed archive (default 50 MB).")
    p_pkg.add_argument("--root", type=Path, default=default_project_root(), help=argparse.SUPPRESS)

    p_dec = sub.add_parser("decode-audio", help="Decode WAV/MP3 (M4A/OGG/FLAC with ffmpeg) to a 16-bit .wav.")
    p_dec.add_argument("input_path", type=Path, help="Audio file to decode.")
    p_dec.add_argument("-o", "--output", type=Path, required=True, help="Destination .wav path.")
    p_dec.add_argument("--mono", action="store_true", help="Downmix to mono.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "inspect-midi":
        midi = read_midi_file(args.midi_path)
        tmap = midi.tempo_map()
        payload = {
            "path": str(args.midi_path),
            "format": midi.format,
            "ticks_per_beat": midi.ticks_per_beat,
            "track_count": len(midi.tracks),
            "initial_bpm": round(tmap.initial_bpm(), 2),
            "duration_sec": round(midi.duration_seconds(), 4),
            "markers": [{"tick": t, "time_sec": round(s, 4), "label": lbl} for t, s, lbl in midi.markers()],
            "tracks": midi.track_summaries(),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "build-chart":
        midi = read_midi_file(args.midi_path)
        song_id = args.song_id or args.midi_path.stem
        title = args.title or args.midi_path.stem.replace("_", " ").title()
        overrides: dict[int, str] | None = None
        if args.tuning:
            # Apply tuning override to first non-percussion note track
            for idx, track in enumerate(midi.tracks):
                if 9 not in track.channels_used() and midi.extract_notes(track_index=idx):
                    overrides = {idx: args.tuning}
                    break
        chart = compile_song_chart(
            midi=midi,
            song_id=song_id,
            title=title,
            artist=args.artist,
            tuning_overrides=overrides,
            midi_filename=args.midi_path.name,
        )
        chart.save_json(args.output)
        print(
            json.dumps(
                {
                    "status": "ok",
                    "output": str(args.output),
                    "song_id": chart.id,
                    "arrangements": len(chart.arrangements),
                    "sections": len(chart.sections),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "render-audio":
        midi = read_midi_file(args.midi_path)
        buf = render_midi_to_audio(midi, sample_rate=args.sample_rate)
        write_wav(buf, args.output)
        stats = analyze_audio(buf)
        print(json.dumps({"status": "ok", "output": str(args.output), "stats": stats.to_dict()}, indent=2))
        return 0

    if args.command == "analyze-wav":
        buf = read_wav(args.wav_path)
        stats = analyze_audio(buf)
        print(json.dumps({"path": str(args.wav_path), "stats": stats.to_dict()}, indent=2))
        return 0

    if args.command == "generate-fixtures":
        catalog = generate_all_fixtures(
            args.output_dir,
            render_audio=not args.no_audio,
            sample_rate=args.sample_rate,
        )
        print(
            json.dumps(
                {
                    "status": "ok",
                    "output_dir": str(args.output_dir),
                    "fixture_count": len(catalog),
                    "songs": [entry["id"] for entry in catalog],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "quantize-midi":
        try:
            settings = QuantizeSettings(
                grid=args.grid,
                swing=args.swing,
                strength=args.strength,
                window=args.window,
                quantize_ends=args.quantize_ends,
                resolve_overlaps=not args.keep_overlaps,
            )
            midi = read_midi_file(args.midi_path)
            quantized, report = quantize_midi(
                midi,
                settings,
                track_indices=args.tracks,
                exclude_channels=(9,) if args.skip_drums else (),
            )
        except (ValueError, IndexError) as exc:
            return _fail(str(exc))
        quantized.save(args.output)
        print(json.dumps({"status": "ok", "output": str(args.output), "report": report.to_dict()}, indent=2))
        return 0

    if args.command == "generate-progression":
        try:
            prog = build_progression(
                key=args.key,
                mode=args.mode,
                progression=args.progression,
                preset=args.preset,
                length=args.length,
                seed=args.seed,
                cadence=args.cadence,
                sevenths=args.sevenths,
                beats_per_chord=args.beats_per_chord,
                time_signature=args.time_signature,
                repeat=args.repeat,
                voices=args.voices,
            )
            payload: dict[str, object] = {"status": "ok", "progression": prog.to_dict()}
            if args.instrument == "guitar":
                shapes = progression_fret_voicings(prog, args.tuning)
                payload["fret_voicings"] = {
                    "tuning_id": args.tuning,
                    "shapes": [
                        [{"string_index": p.string_index, "fret": p.fret, "pitch": p.pitch} for p in shape]
                        for shape in shapes
                    ],
                }
            midi = None
            if args.output is not None or args.chart_out is not None:
                midi = progression_to_midi(
                    prog,
                    bpm=args.bpm,
                    pattern=args.pattern,
                    instrument=args.instrument,
                    tuning=args.tuning,
                    swing=args.swing,
                    include_bass=not args.no_bass,
                )
        except (KeyError, ValueError) as exc:
            return _fail(str(exc.args[0]) if isinstance(exc, KeyError) else str(exc))
        if midi is not None and args.output is not None:
            midi.save(args.output)
            payload["output"] = str(args.output)
        if midi is not None and args.chart_out is not None:
            stem = args.chart_out.name.removesuffix(".json").removesuffix(".chart")
            chart = compile_song_chart(
                midi,
                song_id=stem,
                title=f"{prog.key.name.title()} Progression",
                artist="RS Studio Creator",
                description=" - ".join(prog.symbols()),
                tuning_overrides=progression_chart_tuning_overrides(
                    args.instrument, args.tuning, include_bass=not args.no_bass
                ),
                midi_filename=args.output.name if args.output is not None else "",
            )
            chart.save_json(args.chart_out)
            payload["chart_output"] = str(args.chart_out)
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "list-progression-presets":
        print(json.dumps({"presets": list_progression_presets()}, indent=2))
        return 0

    if args.command == "list-tunings":
        print(json.dumps({"tunings": list_supported_tunings()}, indent=2))
        return 0

    if args.command == "list-instruments":
        print(
            json.dumps(
                {"instruments": [prof.to_dict() for prof in INSTRUMENT_PROFILES.values()]},
                indent=2,
            )
        )
        return 0

    if args.command == "serve":
        serve_forever(host=args.host, port=args.port, fixtures_dir=args.fixtures_dir, data_dir=args.data_dir)
        return 0

    if args.command == "quickstart":
        return run_quickstart(
            fixtures_dir=args.fixtures_dir,
            host=args.host,
            port=args.port,
            serve=not args.no_serve,
            regenerate=args.regenerate,
            open_browser=args.open,
            data_dir=args.data_dir,
        )

    if args.command == "import-presets":
        try:
            summary = import_rockshiny_presets(args.source_dir, args.dest)
        except (OSError, ValueError) as exc:
            return _fail(str(exc))
        print(json.dumps({"status": "ok", **summary}, indent=2))
        return 0

    if args.command == "package":
        try:
            report = build_package(args.root, args.output, max_file_mb=args.max_file_mb, max_total_mb=args.max_total_mb)
        except (OSError, PackageError) as exc:
            return _fail(str(exc))
        print(json.dumps({"status": "ok", **report}, indent=2))
        return 0

    if args.command == "decode-audio":
        try:
            buf = decode_audio_bytes(args.input_path.read_bytes())
        except (OSError, CodecError) as exc:
            return _fail(str(exc))
        if args.mono:
            buf = buf.to_mono()
        write_wav(buf, args.output)
        print(json.dumps({"status": "ok", "output": str(args.output), "sample_rate": buf.sample_rate, "channels": buf.channels, "frames": buf.frame_count, "duration_sec": round(buf.duration_sec, 4)}, indent=2))
        return 0

    if args.command == "export-session":
        data_dir = args.data_dir
        if data_dir is None and args.session_path.parent.name == "sessions":
            data_dir = args.session_path.parent.parent
        try:
            registry = TimbreRegistry(storage_dir=data_dir) if data_dir is not None else None
            session = LoopSession.load(args.session_path, registry=registry)
            written = session.export(
                args.output_dir,
                formats=[f.strip() for f in args.formats.split(",") if f.strip()],
                loops=args.loops,
                sample_rate=args.sample_rate,
                include_muted=args.include_muted,
            )
        except (OSError, KeyError, ValueError) as exc:
            return _fail(exc.args[0] if isinstance(exc, KeyError) else str(exc))
        print(json.dumps({"status": "ok", "session": session.summary(), "outputs": {k: str(v) for k, v in written.items()}}, indent=2))
        return 0

    parser.error(f"Unhandled command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
