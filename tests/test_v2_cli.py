"""End-to-end tests for the v2 CLI subcommands: quantize-midi, generate-progression, list-progression-presets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rs_daw.chart import load_chart_json, validate_chart_dict
from rs_daw.cli import main as cli_main
from rs_daw.fixtures import build_blues_shuffle_midi
from rs_daw.midi import read_midi_file
from rs_daw.progression import PROGRESSION_PRESETS


@pytest.fixture
def blues_path(tmp_path: Path) -> Path:
    return build_blues_shuffle_midi().save(tmp_path / "blues.mid")


def test_cli_quantize_midi_swing_and_skip_drums(blues_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "swung.mid"
    argv = ["quantize-midi", str(blues_path), "-o", str(out), "--grid", "1/8", "--swing", "66.67%", "--skip-drums"]
    assert cli_main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    report = payload["report"]
    assert report["settings"]["swing"] == pytest.approx(0.6667)
    assert report["step_ticks"] == 240
    assert report["notes_moved"] > 0

    original, quantized = read_midi_file(blues_path), read_midi_file(out)
    drum_idx = next(i for i, t in enumerate(original.tracks) if 9 in t.channels_used())
    assert [n.start_tick for n in quantized.extract_notes(track_index=drum_idx)] == [
        n.start_tick for n in original.extract_notes(track_index=drum_idx)
    ]
    drum_notes = len(original.extract_notes(track_index=drum_idx))
    assert report["notes_total"] == len(original.extract_notes()) - drum_notes

    # Deterministic: identical invocation yields identical bytes.
    out2 = tmp_path / "swung2.mid"
    assert cli_main([*argv[:3], str(out2), *argv[4:]]) == 0
    capsys.readouterr()
    assert out.read_bytes() == out2.read_bytes()


def test_cli_quantize_midi_track_selection(blues_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "q.mid"
    assert cli_main(["quantize-midi", str(blues_path), "-o", str(out), "--tracks", "2", "--strength", "50"]) == 0
    report = json.loads(capsys.readouterr().out)["report"]
    assert report["notes_total"] == len(build_blues_shuffle_midi().extract_notes(track_index=2))
    assert report["settings"]["strength"] == 0.5


@pytest.mark.parametrize(
    "extra",
    [["--swing", "90"], ["--grid", "1/5"], ["--tracks", "99"], ["--window", "150"]],
)
def test_cli_quantize_midi_reports_errors(
    blues_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    assert cli_main(["quantize-midi", str(blues_path), "-o", str(tmp_path / "x.mid"), *extra]) == 2
    err = json.loads(capsys.readouterr().err)
    assert err["status"] == "error" and err["error"]
    assert not (tmp_path / "x.mid").exists()


def test_cli_quantize_rejects_malformed_percent(blues_path: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["quantize-midi", str(blues_path), "-o", str(tmp_path / "x.mid"), "--swing", "lots"])
    assert exc.value.code == 2


def test_cli_generate_progression_preset_with_midi_and_chart(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mid = tmp_path / "andalusian.mid"
    chart_path = tmp_path / "andalusian.chart.json"
    argv = [
        "generate-progression", "--key", "A", "--preset", "andalusian", "--repeat", "2",
        "--pattern", "strum", "--bpm", "84", "-o", str(mid), "--chart-out", str(chart_path),
    ]  # fmt: skip
    assert cli_main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    prog = payload["progression"]
    assert prog["symbols"] == ["Am", "G", "F", "E"] * 2
    assert prog["key"]["mode"] == "natural_minor"
    assert prog["source"] == "preset:andalusian"
    assert payload["fret_voicings"]["tuning_id"] == "e_standard"
    assert len(payload["fret_voicings"]["shapes"]) == 8

    midi = read_midi_file(mid)
    assert midi.tempo_map().initial_bpm() == pytest.approx(84.0, rel=1e-4)
    chart = load_chart_json(chart_path)
    assert validate_chart_dict(chart) == []
    assert chart["id"] == "andalusian"
    assert chart["midi_filename"] == "andalusian.mid"
    fams = [a["instrument_family"] for a in chart["arrangements"]]
    assert fams == ["guitar", "bass"]
    assert chart["arrangements"][0]["chord_symbols"] == ["Am", "G", "F", "E"]


def test_cli_generate_progression_seeded_generation_is_deterministic(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["generate-progression", "--key", "D", "--mode", "dorian", "--seed", "42", "--length", "6", "--sevenths", "--cadence", "plagal"]
    assert cli_main(argv) == 0
    first = capsys.readouterr().out
    assert cli_main(argv) == 0
    assert capsys.readouterr().out == first
    prog = json.loads(first)["progression"]
    assert prog["source"] == "generated" and prog["seed"] == 42
    assert len(prog["chords"]) == 6
    assert prog["romans"][-2:] == ["IV7", "i7"]  # Dorian IV is a dominant seventh


def test_cli_generate_progression_keys_without_files(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["generate-progression", "--progression", "ii7:2 V7:2 Imaj7", "--key", "Bb", "--instrument", "keys"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "fret_voicings" not in payload and "output" not in payload
    assert payload["progression"]["symbols"] == ["Cm7", "F7", "Bbmaj7"]
    assert [c["duration_beats"] for c in payload["progression"]["chords"]] == [2.0, 2.0, 4.0]


@pytest.mark.parametrize(
    "extra",
    [
        ["--progression", "I-Q-V"],
        ["--preset", "nope"],
        ["--tuning", "banjo", "--progression", "I V"],
        ["--key", "H"],
        ["--length", "1"],
        ["--progression", "I V", "--swing", "80", "-o", "unused.mid"],
    ],
)
def test_cli_generate_progression_reports_errors(capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    assert cli_main(["generate-progression", *extra]) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"


def test_cli_generate_progression_rejects_conflicting_sources() -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["generate-progression", "--progression", "I V", "--preset", "pop"])
    assert exc.value.code == 2


def test_cli_list_progression_presets(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["list-progression-presets"]) == 0
    presets = json.loads(capsys.readouterr().out)["presets"]
    assert [p["id"] for p in presets] == list(PROGRESSION_PRESETS)
    assert all({"id", "progression", "mode", "description"} <= set(p) for p in presets)
