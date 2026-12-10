"""Tests for the one-step quickstart, `python -m rs_daw`, and the export-session CLI command."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from rs_daw import quickstart as qs
from rs_daw.audio import TimbreRegistry, load_wav_sample, read_wav
from rs_daw.chart import load_chart_json, validate_chart_dict
from rs_daw.cli import main as cli_main
from rs_daw.midi import read_midi_file
from rs_daw.session import LoopSession

from tests.test_timbres import make_wav


@pytest.fixture
def fixture_copy(tmp_path: Path, project_root: Path) -> Path:
    target = tmp_path / "fixtures"
    shutil.copytree(project_root / "fixtures", target)
    return target


def test_quickstart_verifies_existing_fixtures_without_regenerating(
    fixture_copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_a, **_k):
        raise AssertionError("fixtures must not be regenerated when complete")

    monkeypatch.setattr(qs, "generate_all_fixtures", fail)
    lines: list[str] = []
    code = qs.run_quickstart(fixtures_dir=fixture_copy, port=0, serve=False, data_dir=tmp_path / "data", out=lines.append)
    assert code == 0
    text = "\n".join(lines)
    assert "[1/4] Fixtures present" in text and "[4/4] Studio server healthy" in text
    for song in ("blues_shuffle_e", "drop_d_riff", "open_g_arpeggio", "bass_groove_funk"):
        assert any(line.strip().startswith(song) and line.rstrip().endswith("chart ok") for line in lines), song


def test_quickstart_regenerates_missing_fixtures(
    fixture_copy: Path, tmp_path: Path, project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fixture_copy / "drop_d_riff.wav").unlink()
    calls: list[tuple[Path, int]] = []

    def fake_generate(out_dir, render_audio=True, sample_rate=0):  # copy instead of ~20 s of synthesis
        calls.append((Path(out_dir), sample_rate))
        shutil.copytree(project_root / "fixtures", out_dir, dirs_exist_ok=True)
        return []

    monkeypatch.setattr(qs, "generate_all_fixtures", fake_generate)
    lines: list[str] = []
    assert qs.run_quickstart(fixtures_dir=fixture_copy, port=0, serve=False, data_dir=tmp_path / "d", out=lines.append) == 0
    assert calls == [(fixture_copy, 16000)]
    assert "1 file(s) missing" in lines[0]

    calls.clear()
    assert qs.run_quickstart(fixtures_dir=fixture_copy, port=0, serve=False, regenerate=True, data_dir=tmp_path / "d", out=lines.append) == 0
    assert len(calls) == 1


def test_quickstart_reports_invalid_charts(fixture_copy: Path, tmp_path: Path) -> None:
    chart_path = fixture_copy / "open_g_arpeggio.chart.json"
    chart = json.loads(chart_path.read_text())
    chart["bpm"] = -5
    chart_path.write_text(json.dumps(chart))
    lines: list[str] = []
    assert qs.run_quickstart(fixtures_dir=fixture_copy, port=0, serve=False, data_dir=tmp_path / "d", out=lines.append) == 1
    assert any("open_g_arpeggio.chart.json" in line for line in lines)
    assert any("INVALID" in line for line in lines)


def test_quickstart_reports_busy_port(fixture_copy: Path, tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        lines: list[str] = []
        assert qs.run_quickstart(fixtures_dir=fixture_copy, port=port, serve=False, data_dir=tmp_path / "d", out=lines.append) == 1
    assert "--port" in lines[-1]


def test_cli_quickstart_subcommand(fixture_copy: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["quickstart", "--no-serve", "--port", "0", "--fixtures-dir", str(fixture_copy), "--data-dir", str(tmp_path / "d")]
    assert cli_main(argv) == 0
    assert "Studio server healthy" in capsys.readouterr().out


def test_python_dash_m_rs_daw_entrypoint(project_root: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "rs_daw", "--help"], cwd=project_root, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0
    assert "quickstart" in result.stdout and "export-session" in result.stdout


def test_cli_export_session_with_custom_timbre(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "studio_data"
    registry = TimbreRegistry(storage_dir=data)
    registry.add_sample(load_wav_sample(make_wav(196.0, 0.4, 16000), "tone-g3", 55))
    registry.register_patch({"id": "tone", "engine": "sample", "sample_id": "tone-g3", "family": "guitar"})
    session = LoopSession("ses_0007", title="CLI Loop", bpm=100, loop_bars=1, registry=registry)
    track = session.add_track(timbre="tone")
    session.record(track.id, [[55, 0, 1], [59, 1, 1], [62, 2, 2]])
    muted = session.add_track(timbre="drum_kit")
    session.record(muted.id, [[36, 0, 0.5]])
    session.update_track(muted.id, mute=True)
    session_path = session.save(data / "sessions" / "ses_0007.json")

    out_dir = tmp_path / "exports"
    argv = ["export-session", str(session_path), "-o", str(out_dir), "--loops", "2", "--sample-rate", "8000"]
    assert cli_main(argv) == 0  # data dir (custom timbre) is inferred from .../studio_data/sessions/
    payload = json.loads(capsys.readouterr().out)
    assert payload["session"]["id"] == "ses_0007" and sorted(payload["outputs"]) == ["chart", "mid", "wav"]
    midi = read_midi_file(out_dir / "ses_0007.mid")
    assert len(midi.tracks) == 2 and midi.duration_ticks() == 2 * 1920
    assert read_wav(out_dir / "ses_0007.wav").frame_count == 2 * int(2.4 * 8000)
    assert validate_chart_dict(load_chart_json(out_dir / "ses_0007.chart.json")) == []

    assert cli_main([*argv, "--include-muted", "--formats", "mid", "-o", str(tmp_path / "all")]) == 0
    capsys.readouterr()
    assert len(read_midi_file(tmp_path / "all" / "ses_0007.mid").tracks) == 3


def test_cli_export_session_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["export-session", str(tmp_path / "missing.json"), "-o", str(tmp_path)]) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"

    session = LoopSession("ses_0001")
    track = session.add_track()
    session.record(track.id, [[60, 0, 1]])
    path = session.save(tmp_path / "loose.json")
    assert cli_main(["export-session", str(path), "-o", str(tmp_path / "o"), "--formats", "mp3"]) == 2
    assert "formats" in json.loads(capsys.readouterr().err)["error"]

    raw = json.loads(path.read_text())
    raw["tracks"][0]["timbre"] = "ghost-timbre"  # e.g. a custom timbre that was deleted
    path.write_text(json.dumps(raw))
    assert cli_main(["export-session", str(path), "-o", str(tmp_path / "o"), "--formats", "wav"]) == 2
    assert "ghost-timbre" in json.loads(capsys.readouterr().err)["error"]
