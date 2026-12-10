"""One-command setup: ensure fixtures, verify MIDI/charts/audio, and launch the local studio.

``python3 -m rs_daw quickstart`` replaces the manual generate -> inspect -> build-chart ->
analyze-wav -> serve sequence. Fixtures are only regenerated when missing (or on request).
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from rs_daw.audio import analyze_audio, read_wav
from rs_daw.chart import validate_chart_dict
from rs_daw.fixtures import FIXTURE_SPECS, generate_all_fixtures
from rs_daw.midi import read_midi_file
from rs_daw.server import create_server, default_project_root, local_url

FIXTURE_SAMPLE_RATE = 16000  # matches the committed fixtures / `generate-fixtures` default


def _missing_fixture_files(fixtures_dir: Path) -> list[str]:
    expected = ["catalog.json"]
    for spec in FIXTURE_SPECS:
        expected += [f"{spec.id}.mid", f"{spec.id}.chart.json", f"{spec.id}.wav"]
    return [name for name in expected if not (fixtures_dir / name).is_file()]


def run_quickstart(
    fixtures_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    serve: bool = True,
    regenerate: bool = False,
    open_browser: bool = False,
    data_dir: Path | None = None,
    sample_rate: int = FIXTURE_SAMPLE_RATE,
    out: Callable[[str], None] = print,
) -> int:
    """Run the quickstart pipeline; returns a process exit code (0 = everything healthy)."""
    fixtures = Path(fixtures_dir) if fixtures_dir is not None else default_project_root() / "fixtures"
    problems: list[str] = []

    # 1. Fixtures --------------------------------------------------------------------------
    missing = _missing_fixture_files(fixtures)
    if regenerate or missing:
        reason = "regenerating on request" if regenerate else f"{len(missing)} file(s) missing"
        out(f"[1/4] Generating synthetic fixtures in {fixtures} ({reason}; this takes ~20 s) ...")
        generate_all_fixtures(fixtures, render_audio=True, sample_rate=sample_rate)
    else:
        out(f"[1/4] Fixtures present in {fixtures} ({len(FIXTURE_SPECS)} songs)")

    # 2 + 3. Inspect MIDI, validate charts, analyze audio -------------------------------------
    out("[2/4] Inspecting MIDI and validating highway charts")
    out("[3/4] Analyzing rendered audio")
    for spec in FIXTURE_SPECS:
        midi = read_midi_file(fixtures / f"{spec.id}.mid")
        tmap = midi.tempo_map()
        ts = tmap.time_signature_at_tick(0)
        chart = json.loads((fixtures / f"{spec.id}.chart.json").read_text(encoding="utf-8"))
        errors = validate_chart_dict(chart)
        problems += [f"{spec.id}.chart.json: {err}" for err in errors]
        stats = analyze_audio(read_wav(fixtures / f"{spec.id}.wav"))
        if stats.peak <= 0.01:
            problems.append(f"{spec.id}.wav: audio is silent")
        tiers = ", ".join(a["difficulty"]["tier"] for a in chart.get("arrangements", []))
        out(
            f"      {spec.id:<18} {tmap.initial_bpm():5.0f} BPM  {ts.numerator}/{ts.denominator}  "
            f"{midi.duration_seconds():5.1f} s  {len(midi.tracks)} tracks  "
            f"{len(chart.get('arrangements', []))} arrangement(s) [{tiers}]  "
            f"peak {stats.peak_dbfs:5.1f} dBFS  chart {'ok' if not errors else 'INVALID'}"
        )
    if problems:
        out("Fixture problems found (try --regenerate):")
        for problem in problems:
            out(f"      - {problem}")
        return 1

    # 4. Server ----------------------------------------------------------------------------
    try:
        server = create_server(host=host, port=port, fixtures_dir=fixtures, data_dir=data_dir)
    except OSError as exc:
        out(f"[4/4] Could not start the server on {host}:{port} ({exc}). Try --port <other>.")
        return 1
    actual_port = server.server_address[1]
    url = local_url(host, actual_port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        try:
            with urlopen(local_url(host, actual_port, "/api/health"), timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
        except (URLError, OSError, ValueError) as exc:
            out(f"[4/4] Server health check failed: {exc}")
            return 1
        out(f"[4/4] Studio server healthy (API: {', '.join(health.get('capabilities', []))})")
        if not serve:
            out("Ready. Run `python3 -m rs_daw quickstart` (without --no-serve) to launch the studio.")
            return 0
        out(f"\n  RS Studio DAW is running at {url}   (Ctrl+C to stop)\n")
        if open_browser:
            webbrowser.open(url)
        while thread.is_alive():
            time.sleep(0.5)
        return 0
    except KeyboardInterrupt:
        out("\nStopping studio server.")
        return 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
