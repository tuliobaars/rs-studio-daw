"""Studio DAW frontend: route wiring, JS unit suites (node), and exact JS<->Python quantizer parity."""

from __future__ import annotations

import json
from pathlib import Path
import random
import re
import shutil
import subprocess

import pytest

from rs_daw.quantize import QuantizeSettings
from rs_daw.session import LoopSession

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node binary not available for JS tests")

STUDIO_SCRIPTS = [
    "app/store.js",
    "app/loader.js",
    "app/framegov.js",
    "app/transport.js",
    "app/webmidi.js",
    "highway/synth.js",
    "highway/renderer.js",
    "highway/highway.js",
    "home/home.js",
    "presets/library.js",
    "studio/groove.js",
    "studio/clock.js",
    "studio/recorder.js",
    "studio/api.js",
    "studio/lanes.js",
    "studio/sampler.js",
    "studio/splitter.js",
    "studio/browser.js",
    "studio/sound.js",
    "studio/mixer.js",
    "studio/exporter.js",
    "studio/timbre.js",
    "studio/builder.js",
    "studio/studio.js",
    "jam/follower.js",
    "jam/styles.js",
    "jam/jam.js",
    "app/main.js",
]


def test_studio_route_is_wired_into_index_and_store(project_root: Path) -> None:
    web = project_root / "web"
    html = (web / "index.html").read_text(encoding="utf-8")
    assert 'data-route="studio"' in html and 'id="view-studio"' in html
    assert 'href="studio/studio.css"' in html
    scripts = re.findall(r'<script src="([^"]+)"></script>', html)
    assert scripts == STUDIO_SCRIPTS, "scripts must load dependencies first and main.js last"
    store = (web / "app" / "store.js").read_text(encoding="utf-8")
    assert '"studio"' in store and "updateStudio" in store and "frameRateMode" in store


def _node(script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    assert NODE is not None
    return subprocess.run([NODE, "-e", script], capture_output=True, text=True, cwd=cwd, timeout=120)


@needs_node
def test_every_web_module_loads_without_a_dom(project_root: Path) -> None:
    """Modules must only touch the DOM when used, never at load time (keeps them unit-testable)."""
    requires = "".join(f"require('./web/{path}');\n" for path in STUDIO_SCRIPTS)
    names = [
        "StudioView", "HighwayRenderer", "FrameGovernor", "Groove", "LoopClock", "LoopScheduler", "TakeRecorder",
        "StudioApi", "ArrangementLanes", "PianoRoll", "ChordBuilder", "TransportController", "WebSynth",
        "LibrarySampler", "Splitter", "LibraryBrowser", "StudioDock", "StudioExporter",
    ]  # fmt: skip
    script = requires + (
        "const R = globalThis.RSDaw;\n"
        f"for (const name of {json.dumps(names)}) {{\n"
        "  if (!R[name]) { console.error('missing RSDaw.' + name); process.exit(2); }\n"
        "}\n"
        "if (!globalThis.RSDawLibrary || globalThis.RSDawLibrary.presets.length !== 179) process.exit(3);\n"
    )
    res = _node(script, project_root)
    assert res.returncode == 0, res.stderr


@needs_node
@pytest.mark.parametrize(
    "suite",
    [
        "framegov.test.js",
        "clock_recorder.test.js",
        "renderer_transport.test.js",
        "library_ui.test.js",
        "webmidi.test.js",
        "jam.test.js",
        "sound_timbre.test.js",
    ],
)
def test_js_unit_suite(project_root: Path, suite: str) -> None:
    assert NODE is not None
    res = subprocess.run([NODE, str(project_root / "tests" / "js" / suite)], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr + res.stdout


@needs_node
def test_store_studio_slice_and_frame_mode(project_root: Path) -> None:
    script = """
    require('./web/app/store.js');
    const assert = require('node:assert/strict');
    const R = globalThis.RSDaw;
    assert.deepEqual(R.ROUTES, ['home', 'highway', 'studio', 'jam']);
    const store = new R.StudioStore();
    const s0 = store.getState();
    assert.equal(s0.frameRateMode, 'auto');  // no localStorage in node -> safe default
    assert.equal(s0.studio.groove.grid, '1/16');
    const reasons = [];
    store.subscribe((next, prev, reason) => reasons.push(reason));
    const session = { id: 'ses_0001', tracks: [{ id: 'trk_1', name: 'A' }, { id: 'trk_2', name: 'B' }] };
    store.updateStudio({ session: session, selectedTrackId: 'trk_2' }, 'studio:session');
    store.updateStudio({ isPlaying: true });
    assert.deepEqual(reasons, ['studio:session', 'studio:update']);
    assert.equal(store.getSelectedStudioTrack().name, 'B');
    assert.equal(store.getStudioTrack('nope'), null);
    assert.equal(store.getState().studio.groove, s0.studio.groove, 'untouched keys keep identity');
    assert.notEqual(store.getState().studio, s0.studio, 'the slice itself is replaced (change detection)');
    """
    res = _node(script, project_root)
    assert res.returncode == 0, res.stderr


def _parity_cases() -> list:
    rng = random.Random(20240607)
    cases: list = []
    from fractions import Fraction

    for value in [0.5, 0.6, 0.6667, 2 / 3, 0.55, 0.7249, 0.75, 0.1, 1 / 3, 0.123456789, 0.999999, 0.61803398875]:
        q = Fraction(value).limit_denominator(10000)
        cases.append(["limit", value, [q.numerator, q.denominator]])
    for _ in range(80):
        ts = rng.choice([(4, 4), (3, 4), (7, 8), (6, 8), (5, 4), (12, 8)])
        session = LoopSession("ses_0001", bpm=120, loop_bars=rng.choice([1, 2]), time_signature=ts)
        track = session.add_track()
        notes = [
            [rng.randint(40, 70), round(rng.uniform(0, session.loop_ticks / 480 * 1.3), 3), round(rng.uniform(0.05, 1.5), 3), rng.randint(1, 127)]
            for _ in range(rng.randint(1, 25))
        ]
        session.record(track.id, notes)
        before = [n.to_dict() for n in track.notes]
        settings = {
            "grid": rng.choice(["1/4", "1/8", "1/16", "1/32", "1/8T", "1/16T", "1/4T"]),
            "swing": rng.choice([0.5, 0.55, 0.6, 0.6667, 2 / 3, 0.7, 0.75]),
            "strength": rng.choice([1.0, 0.5, 0.75, 0.333, 0.9]),
            "window": rng.choice([1.0, 0.5, 0.25, 0.1]),
            "quantize_ends": rng.random() < 0.3,
            "resolve_overlaps": rng.random() < 0.85,
        }
        session.quantize_track(track.id, QuantizeSettings(**settings))
        meta = {"ticks_per_beat": 480, "time_signature": list(ts), "loop_ticks": session.loop_ticks}
        cases.append(["track", {"before": before, "settings": settings, "session": meta, "channel": track.channel}, [n.to_dict() for n in track.notes]])
        # Re-quantize with other settings: both sides must start again from the raw timing.
        quantized = [n.to_dict() for n in track.notes]
        settings2 = dict(settings, grid=rng.choice(["1/8", "1/16", "1/8T"]), swing=rng.choice([0.5, 0.6, 0.7]))
        session.quantize_track(track.id, QuantizeSettings(**settings2))
        cases.append(["track", {"before": quantized, "settings": settings2, "session": meta, "channel": track.channel}, [n.to_dict() for n in track.notes]])
        requantized = [n.to_dict() for n in track.notes]
        session.restore_timing(track.id)
        cases.append(["restore", {"before": requantized}, [n.to_dict() for n in track.notes]])
    return cases


@needs_node
def test_groove_js_matches_python_quantizer_exactly(project_root: Path, tmp_path: Path) -> None:
    """The Studio's live preview (web/studio/groove.js) must equal what "Apply" stores on the server."""
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(json.dumps(_parity_cases()), encoding="utf-8")
    script = f"""
    require('./web/studio/groove.js');
    const G = globalThis.RSDaw.Groove;
    const cases = JSON.parse(require('fs').readFileSync({str(cases_path)!r}, 'utf8'));
    const failures = [];
    for (const [kind, input, expected] of cases) {{
      if (kind === 'limit') {{
        const q = G.limitDenominator(G.floatToQ(input), 10000);
        if (String(q.n) !== String(expected[0]) || String(q.d) !== String(expected[1])) failures.push([input, String(q.n), String(q.d)]);
      }} else if (kind === 'restore') {{
        const got = G.restoreTimingPreview(input.before);
        if (JSON.stringify(got) !== JSON.stringify(expected)) failures.push(['restore', got, expected]);
      }} else {{
        const got = G.quantizeTrackPreview(input.before, input.settings, input.session, input.channel);
        if (JSON.stringify(got) !== JSON.stringify(expected)) failures.push([input.settings, got, expected]);
      }}
    }}
    if (failures.length) {{ console.error(JSON.stringify(failures.slice(0, 3))); process.exit(1); }}
    console.log(cases.length);
    """
    res = _node(script, project_root)
    assert res.returncode == 0, res.stderr
    assert int(res.stdout.strip()) == 12 + 80 * 3


@needs_node
def test_groove_grid_lines_match_python(project_root: Path) -> None:
    from rs_daw.midi import TempoMap, TimeSignature
    from rs_daw.quantize import grid_lines

    combos = [((4, 4), "1/8", 2 / 3), ((7, 8), "1/8", 0.75), ((3, 4), "1/16T", 0.5), ((6, 8), "1/16", 0.6)]
    expected = [
        grid_lines(TempoMap(480, [(0, 500_000)], [TimeSignature(0, ts[0], ts[1])]), 0, 4000, grid=g, swing=sw) for ts, g, sw in combos
    ]
    script = "require('./web/studio/groove.js');\nconst G = globalThis.RSDaw.Groove;\nconsole.log(JSON.stringify(["
    script += ",".join(
        f"G.gridLines(480, [{{tick: 0, numerator: {ts[0]}, denominator: {ts[1]}}}], 0, 4000, {json.dumps(g)}, {sw!r})" for ts, g, sw in combos
    )
    script += "]));"
    res = _node(script, project_root)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == expected


@needs_node
def test_sound_fields_match_the_python_renderer(project_root: Path) -> None:
    """The inspector's sound sliders (web/studio/sound.js) cover exactly rs_daw.effects.SOUND_FIELDS."""
    from rs_daw.effects import SOUND_FIELDS

    res = _node(
        "global.window = globalThis; require('./web/studio/sound.js');"
        "console.log(JSON.stringify(RSDaw.TrackSound.FIELDS.map((f) => [f.key, f.min, f.max])))",
        project_root,
    )
    assert res.returncode == 0, res.stderr
    assert {k: (lo, hi) for k, lo, hi in json.loads(res.stdout)} == {k: (v[0], v[1]) for k, v in SOUND_FIELDS.items()}


@needs_node
def test_jam_styles_mirror_the_demo_song_line_ups(project_root: Path) -> None:
    """Jam bands reuse the demo songs' key- and tempo-compatible riff sets (same riffs, tempo, key)."""
    from rs_daw.library import DEMO_SONGS

    res = _node(
        "global.window = globalThis; require('./web/jam/styles.js');"
        "console.log(JSON.stringify(RSDaw.JamStyles.STYLES.map((s) => [s.bpm, s.key, s.parts.map((p) => p.riff).sort()])))",
        project_root,
    )
    assert res.returncode == 0, res.stderr
    demos = {(d.bpm, d.key, tuple(sorted(p.riff for p in d.parts))) for d in DEMO_SONGS}
    for bpm, key, riffs in json.loads(res.stdout):
        assert any(bpm == d[0] and key == d[1] and set(riffs) <= set(d[2]) for d in demos), (bpm, key, riffs)
