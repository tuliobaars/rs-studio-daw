"""Tests for rs_daw.chart, rs_daw.fixtures, rs_daw.cli, and rs_daw.server."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from urllib.request import urlopen

import pytest

from rs_daw.chart import compile_song_chart, load_chart_json, validate_chart_dict
from rs_daw.cli import main as cli_main
from rs_daw.fixtures import FIXTURE_SPECS, compile_fixture_chart, generate_all_fixtures
from rs_daw.midi import MidiFile
from rs_daw.server import create_server


def test_compile_song_chart_sections_beats_and_arrangements(blues_midi: MidiFile, tmp_path: Path) -> None:
    chart = compile_song_chart(
        blues_midi,
        song_id="test_blues",
        title="Test Blues",
        artist="Studio Session Band",
        tuning_overrides={1: "e_standard", 2: "bass_4_standard"},
    )
    assert chart.bpm == pytest.approx(108.0)
    assert chart.time_signature == (4, 4)
    assert len(chart.beats) >= 32
    assert len(chart.sections) == 3
    assert [s.name for s in chart.sections] == ["Intro Riff", "IV-V Turnaround", "Pentatonic Lead"]
    assert len(chart.arrangements) == 2

    guitar_arr = chart.arrangements[0]
    bass_arr = chart.arrangements[1]
    assert guitar_arr.tuning.id == "e_standard"
    assert bass_arr.tuning.id == "bass_4_standard"
    assert len(guitar_arr.notes) > 40
    assert len(bass_arr.notes) > 40
    assert any(n.chord_id is not None for n in guitar_arr.notes)

    out_path = chart.save_json(tmp_path / "test_blues.chart.json")
    reloaded = load_chart_json(out_path)
    assert reloaded["id"] == "test_blues"
    assert validate_chart_dict(reloaded) == []


def test_validate_chart_dict_catches_bad_notes() -> None:
    bad = {
        "id": "broken",
        "title": "Broken",
        "bpm": -10,
        "duration_sec": 0,
        "beats": [],
        "sections": [],
        "arrangements": [
            {
                "tuning": {"string_count": 6, "max_fret": 22},
                "notes": [{"string_index": 8, "fret": 25}],
            }
        ],
    }
    errors = validate_chart_dict(bad)
    assert len(errors) >= 4


def test_generate_all_fixtures_is_deterministic(tmp_path: Path) -> None:
    dir_a = tmp_path / "run_a"
    dir_b = tmp_path / "run_b"

    cat_a = generate_all_fixtures(dir_a, render_audio=True, sample_rate=8000)
    cat_b = generate_all_fixtures(dir_b, render_audio=True, sample_rate=8000)

    assert len(cat_a) == len(FIXTURE_SPECS)
    assert cat_a == cat_b

    for spec in FIXTURE_SPECS:
        assert (dir_a / f"{spec.id}.mid").read_bytes() == (dir_b / f"{spec.id}.mid").read_bytes()
        assert (dir_a / f"{spec.id}.wav").read_bytes() == (dir_b / f"{spec.id}.wav").read_bytes()
        assert (dir_a / f"{spec.id}.chart.json").read_text(encoding="utf-8") == (
            dir_b / f"{spec.id}.chart.json"
        ).read_text(encoding="utf-8")


def test_cli_subcommands_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fix_dir = tmp_path / "fixtures"
    assert cli_main(["generate-fixtures", "-o", str(fix_dir), "--sample-rate", "8000"]) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["fixture_count"] == len(FIXTURE_SPECS)

    mid_path = fix_dir / "drop_d_riff.mid"
    assert cli_main(["inspect-midi", str(mid_path)]) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["initial_bpm"] == pytest.approx(124.0)
    assert inspected["track_count"] == 4

    chart_out = tmp_path / "custom.chart.json"
    assert cli_main(["build-chart", str(mid_path), "-o", str(chart_out), "--tuning", "drop_d"]) == 0
    built = json.loads(capsys.readouterr().out)
    assert built["status"] == "ok"
    assert load_chart_json(chart_out)["arrangements"][0]["tuning"]["id"] == "drop_d"

    wav_out = tmp_path / "rendered.wav"
    assert cli_main(["render-audio", str(mid_path), "-o", str(wav_out), "--sample-rate", "8000"]) == 0
    rendered = json.loads(capsys.readouterr().out)
    assert rendered["stats"]["peak"] > 0.1

    assert cli_main(["analyze-wav", str(wav_out)]) == 0
    analyzed = json.loads(capsys.readouterr().out)
    assert analyzed["stats"]["channels"] == 2

    assert cli_main(["list-tunings"]) == 0
    tunings = json.loads(capsys.readouterr().out)["tunings"]
    assert any(t["id"] == "open_g" for t in tunings)

    assert cli_main(["list-instruments"]) == 0
    instruments = json.loads(capsys.readouterr().out)["instruments"]
    assert any(i["id"] == "studio_drum_kit" for i in instruments)


def test_local_preview_server_api_and_static(project_root: Path, tmp_path: Path) -> None:
    fix_dir = tmp_path / "srv_fixtures"
    generate_all_fixtures(fix_dir, render_audio=False)

    server = create_server(
        host="127.0.0.1",
        port=0,
        web_dir=project_root / "web",
        fixtures_dir=fix_dir,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base = f"http://127.0.0.1:{port}"
        with urlopen(f"{base}/api/health", timeout=3) as resp:
            assert resp.status == 200
            health = json.loads(resp.read().decode("utf-8"))
            assert health["offline"] is True

        with urlopen(f"{base}/api/catalog", timeout=3) as resp:
            catalog = json.loads(resp.read().decode("utf-8"))
            assert len(catalog["songs"]) == len(FIXTURE_SPECS)

        with urlopen(f"{base}/api/tunings", timeout=3) as resp:
            tunings = json.loads(resp.read().decode("utf-8"))["tunings"]
            assert len(tunings) >= 5

        with urlopen(f"{base}/api/songs/blues_shuffle_e/chart", timeout=3) as resp:
            chart = json.loads(resp.read().decode("utf-8"))
            assert chart["id"] == "blues_shuffle_e"
            assert validate_chart_dict(chart) == []

        with urlopen(f"{base}/api/songs/blues_shuffle_e/midi", timeout=3) as resp:
            raw_mid = resp.read()
            assert raw_mid[:4] == b"MThd"

        with urlopen(f"{base}/", timeout=3) as resp:
            html = resp.read().decode("utf-8")
            assert "RS Studio DAW" in html
            assert "highway/highway.js" in html
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_compile_all_fixture_specs_produce_valid_charts() -> None:
    for spec in FIXTURE_SPECS:
        midi, chart = compile_fixture_chart(spec)
        assert midi.duration_seconds() > 5.0
        assert validate_chart_dict(chart.to_dict()) == []
        assert len(chart.arrangements) >= 1
