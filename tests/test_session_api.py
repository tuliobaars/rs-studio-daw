"""HTTP API tests for loop sessions, timbres, samples, and exports (real server on an ephemeral port)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import threading
from typing import Any, Iterator
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from rs_daw.audio import decode_wav_bytes
from rs_daw.chart import validate_chart_dict
from rs_daw.midi import parse_midi_bytes
from rs_daw.server import create_server

from tests.test_timbres import make_wav


class Api:
    def __init__(self, port: int) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        content_type: str = "application/json",
        raw: bool = False,
    ) -> tuple[int, Any]:
        data = None
        headers = {}
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type
        req = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urlopen(req, timeout=60) as resp:
                payload = resp.read()
                return resp.status, (payload if raw else json.loads(payload))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def ok(self, method: str, path: str, body: Any = None, expect: int = 200, **kw: Any) -> Any:
        status, payload = self.call(method, path, body, **kw)
        assert status == expect, (status, payload)
        return payload


def start(data_dir: Path, project_root: Path):
    server = create_server(host="127.0.0.1", port=0, web_dir=project_root / "web", fixtures_dir=project_root / "fixtures", data_dir=data_dir)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def api(tmp_path: Path, project_root: Path) -> Iterator[Api]:
    server, thread = start(tmp_path / "data", project_root)
    try:
        yield Api(server.server_address[1])
    finally:
        stop(server, thread)


def make_session(api: Api, **fields: Any) -> str:
    body = {"title": "Jam", "bpm": 120, "loop_bars": 1, **fields}
    return api.ok("POST", "/api/sessions", body, expect=201)["session"]["id"]


# -- health & routing ------------------------------------------------------------------------
def test_health_reports_capabilities(api: Api) -> None:
    health = api.ok("GET", "/api/health")
    assert health["offline"] is True and {"sessions", "timbres", "samples"} <= set(health["capabilities"])
    assert {"track-sound", "restore-timing", "sampled-render", "audio-decode"} <= set(health["capabilities"])
    assert health["audio_formats"]["mp3"] is True and isinstance(health["audio_formats"]["m4a"], bool)


def test_routing_errors(api: Api) -> None:
    assert api.call("GET", "/api/nope") == (404, {"error": "Unknown API endpoint: /api/nope"})
    status, body = api.call("DELETE", "/api/health")
    assert status == 405 and "GET" in body["error"]
    status, _ = api.call("POST", "/index.html", {"x": 1})
    assert status == 405
    status, _ = api.call("GET", "/../../etc/passwd")
    assert status in (403, 404)


# -- sessions ------------------------------------------------------------------------------
def test_session_lifecycle_record_mute_undo_export(api: Api) -> None:
    sid = make_session(api)
    assert api.ok("GET", "/api/sessions")["sessions"][0]["id"] == sid

    guitar = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "plucked_clean", "tuning_id": "drop_d"})["track_id"]
    drums = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "drum_kit", "name": "Kit"})["track_id"]

    res = api.ok(
        "POST",
        f"/api/sessions/{sid}/tracks/{guitar}/record",
        {"notes": [{"pitch": "D2", "start": 0.04, "duration": 1}, [45, 1.02, 1, 90]], "quantize": {"grid": "1/8"}, "take_name": "Riff"},
    )
    assert res["take"] == {"id": "take_1", "name": "Riff", "mode": "overdub", "note_count": 2}
    track = res["session"]["tracks"][0]
    assert [(n["pitch"], n["start_tick"]) for n in track["notes"]] == [(38, 0), (45, 480)]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{drums}/record", {"notes": [[36, b, 0.25] for b in range(4)], "units": "beats"})

    session = api.ok("POST", f"/api/sessions/{sid}/tracks/{drums}", {"mute": True})["session"]
    assert session["tracks"][1]["mute"] is True and session["history"]["undo_label"] == "Mute track"
    assert len(parse_midi_bytes(api.ok("GET", f"/api/sessions/{sid}/export.mid", raw=True)).tracks) == 2
    assert len(parse_midi_bytes(api.ok("GET", f"/api/sessions/{sid}/export.mid?include_muted=1", raw=True)).tracks) == 3

    undo = api.ok("POST", f"/api/sessions/{sid}/undo")
    assert undo["undone"] == "Mute track" and undo["session"]["tracks"][1]["mute"] is False
    redo = api.ok("POST", f"/api/sessions/{sid}/redo")
    assert redo["redone"] == "Mute track" and redo["session"]["history"]["can_redo"] is False

    midi = parse_midi_bytes(api.ok("GET", f"/api/sessions/{sid}/export.mid?loops=2", raw=True))
    assert midi.duration_ticks() == 2 * 1920 and [m[2] for m in midi.markers()] == ["Loop 1", "Loop 2"]
    wav = decode_wav_bytes(api.ok("GET", f"/api/sessions/{sid}/export.wav?sample_rate=8000&loops=2&include_muted=true", raw=True))
    assert wav.channels == 2 and wav.frame_count == 2 * 2 * 8000 and max(map(abs, wav.left)) > 0.05
    chart = api.ok("GET", f"/api/sessions/{sid}/export.chart.json")
    assert validate_chart_dict(chart) == [] and chart["arrangements"][0]["tuning"]["id"] == "drop_d"

    api.ok("DELETE", f"/api/sessions/{sid}/tracks/{drums}")
    assert len(api.ok("GET", f"/api/sessions/{sid}")["session"]["tracks"]) == 1
    assert api.ok("DELETE", f"/api/sessions/{sid}") == {"deleted": sid}
    assert api.call("GET", f"/api/sessions/{sid}")[0] == 404


def test_settings_clear_quantize_and_take_routes(api: Api) -> None:
    sid = make_session(api, loop_bars=2)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "epiano"})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[60, 0.1, 0.5], [64, 5.0, 0.5]]})
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[67, 2.1, 0.5]]})

    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/quantize", {"grid": "1/4"})
    assert res["report"]["notes_moved"] == 2 and res["report"]["settings"]["grid"] == "1/4"
    res = api.ok("DELETE", f"/api/sessions/{sid}/tracks/{tid}/takes/take_2")
    assert [n["pitch"] for n in res["session"]["tracks"][0]["notes"]] == [60, 64]
    assert api.call("DELETE", f"/api/sessions/{sid}/tracks/{tid}/takes/take_2")[0] == 404

    res = api.ok("POST", f"/api/sessions/{sid}/settings", {"loop_bars": 1, "bpm": 96, "title": "Tight"})
    assert res["session"]["loop_bars"] == 1 and [n["pitch"] for n in res["session"]["tracks"][0]["notes"]] == [60]
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/clear")
    assert res["session"]["tracks"][0]["notes"] == []


def test_punch_and_replace_over_http(api: Api) -> None:
    sid = make_session(api)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[60, b, 0.5] for b in range(4)]})
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[72, 1, 0.5]], "mode": "punch", "punch_range": [1, 3]})
    assert [(n["pitch"], n["start_tick"]) for n in res["session"]["tracks"][0]["notes"]] == [(60, 0), (72, 480), (60, 1440)]
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[48, 0, 4]], "mode": "replace", "units": "beats"})
    assert [n["pitch"] for n in res["session"]["tracks"][0]["notes"]] == [48]


@pytest.mark.parametrize(
    ("path_suffix", "body", "status"),
    [
        ("/tracks", {"timbre": "nope"}, 400),
        ("/tracks", {"timbre": "plucked_clean", "tuning_id": "bass_4_standard"}, 400),
        ("/tracks", {"colour": "red"}, 400),
        ("/tracks/trk_9", {"mute": True}, 404),
        ("/tracks/trk_1", {"mute": "yes"}, 400),
        ("/tracks/trk_1/record", {"notes": "C4"}, 400),
        ("/tracks/trk_1/record", {"notes": [[60, 0, 0]]}, 400),
        ("/tracks/trk_1/record", {"notes": [[60, 0, 1]], "quantize": "1/8"}, 400),
        ("/tracks/trk_1/record", {"notes": [[60, 0, 1]], "quantize": {"grid": "1/5"}}, 400),
        ("/tracks/trk_1/record", {"notes": [[60, 0, 1]], "mode": "loop"}, 400),
        ("/tracks/trk_1/quantize", {"swing": 0.9}, 400),
        ("/settings", {}, 400),
        ("/settings", {"bpm": 1000}, 400),
        ("/undo", {"expected_revision": "1"}, 400),
        ("/redo", {}, 400),
        ("/progression", {"preset": "pop", "tuning": "zither"}, 400),
        ("/progression", {"preset": "nope"}, 400),
    ],
)
def test_session_validation_errors(api: Api, path_suffix: str, body: dict, status: int) -> None:
    sid = make_session(api)
    api.ok("POST", f"/api/sessions/{sid}/tracks", {})
    before = api.ok("GET", f"/api/sessions/{sid}")["session"]["revision"]
    code, payload = api.call("POST", f"/api/sessions/{sid}{path_suffix}", body)
    assert code == status and payload["error"]
    assert api.ok("GET", f"/api/sessions/{sid}")["session"]["revision"] == before  # nothing changed


def test_create_session_validation_and_unknown_session(api: Api) -> None:
    assert api.call("POST", "/api/sessions", {"bpm": -1})[0] == 400
    assert api.call("POST", "/api/sessions", {"time_signature": "5/3"})[0] == 400
    assert api.call("POST", "/api/sessions", {"owner": "me"})[0] == 400
    assert api.call("POST", "/api/sessions/ses_9999/tracks", {})[0] == 404
    assert api.call("GET", "/api/sessions/ses_9999/export.mid")[0] == 404
    sid = make_session(api)
    assert api.call("GET", f"/api/sessions/{sid}/export.wav?loops=99")[0] == 400
    assert api.call("GET", f"/api/sessions/{sid}/export.wav?sample_rate=abc")[0] == 400


def test_revision_conflict_returns_409(api: Api) -> None:
    sid = make_session(api)
    rev = api.ok("POST", f"/api/sessions/{sid}/tracks", {})["session"]["revision"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/trk_1", {"gain": 0.5, "expected_revision": rev})
    status, body = api.call("POST", f"/api/sessions/{sid}/tracks/trk_1", {"gain": 0.6, "expected_revision": rev})
    assert status == 409 and body["revision"] == rev + 1


def test_body_parsing_errors(api: Api) -> None:
    sid = make_session(api)
    assert api.call("POST", f"/api/sessions/{sid}/tracks", b"{not json", content_type="application/json")[0] == 400
    assert api.call("POST", f"/api/sessions/{sid}/tracks", b"[1, 2]", content_type="application/json")[0] == 400
    assert api.call("POST", f"/api/sessions/{sid}/tracks", b"a=1", content_type="application/x-www-form-urlencoded")[0] == 415

    conn = http.client.HTTPConnection("127.0.0.1", api.port, timeout=10)
    conn.putrequest("POST", f"/api/sessions/{sid}/tracks")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", str(50 * 1024 * 1024))
    conn.endheaders()
    resp = conn.getresponse()
    assert resp.status == 413 and "exceeds" in json.loads(resp.read())["error"]
    conn.close()


def _raw_post(api: Api, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", api.port, timeout=10)
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    result = resp.status, json.loads(resp.read())
    conn.close()
    return result


def test_cross_site_writes_are_blocked(api: Api) -> None:
    """A malicious page can send 'simple' cross-origin requests to localhost; none may mutate state."""
    sid = make_session(api)
    api.ok("POST", f"/api/sessions/{sid}/tracks", {})
    body = json.dumps({"timbre": "epiano"}).encode()
    evil = {"Origin": "http://evil.example", "Content-Type": "application/json"}
    assert _raw_post(api, f"/api/sessions/{sid}/tracks", body, evil)[0] == 403
    assert _raw_post(api, f"/api/sessions/{sid}/undo", b"", {"Origin": "http://evil.example"})[0] == 403
    assert _raw_post(api, f"/api/sessions/{sid}/undo", b"", {"Origin": "null"})[0] == 403
    # text/plain and form bodies never count as JSON (they skip CORS preflight in browsers)
    assert _raw_post(api, f"/api/sessions/{sid}/tracks", body, {"Content-Type": "text/plain"})[0] == 415
    assert _raw_post(api, f"/api/sessions/{sid}/tracks", body, {"Content-Type": "application/x-www-form-urlencoded"})[0] == 415
    assert api.ok("GET", f"/api/sessions/{sid}")["session"]["revision"] == 1  # nothing changed

    same_origin = {"Origin": f"http://127.0.0.1:{api.port}", "Content-Type": "application/json"}
    status, payload = _raw_post(api, f"/api/sessions/{sid}/tracks", body, same_origin)
    assert status == 200 and payload["track_id"] == "trk_2"
    assert _raw_post(api, f"/api/sessions/{sid}/undo", b"", {})[0] == 200  # body-less POST from curl/scripts


def test_progression_endpoint_builds_tracks_and_extends_loop(api: Api) -> None:
    sid = make_session(api, bpm=96, loop_bars=2)
    res = api.ok("POST", f"/api/sessions/{sid}/progression", {"key": "Am", "preset": "andalusian", "pattern": "strum", "tuning": "drop_d"})
    assert res["progression"]["symbols"] == ["Am", "G", "F", "E"]
    session = res["session"]
    assert session["loop_bars"] == 4 and len(res["track_ids"]) == 2
    chords, bass = session["tracks"]
    assert (chords["family"], chords["tuning_id"], bass["family"]) == ("guitar", "drop_d", "bass")
    chart = api.ok("GET", f"/api/sessions/{sid}/export.chart.json")
    assert [a["instrument_family"] for a in chart["arrangements"]] == ["guitar", "bass"]
    assert api.ok("POST", f"/api/sessions/{sid}/undo")["session"]["tracks"] == []


def test_concurrent_recordings_are_serialized(api: Api) -> None:
    sid = make_session(api)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {})["track_id"]

    def record(i: int) -> int:
        return api.call("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[40 + i, (i % 8) * 0.5, 0.25]]})[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(record, range(24)))
    assert statuses == [200] * 24
    session = api.ok("GET", f"/api/sessions/{sid}")["session"]
    assert session["revision"] == 1 + 24 and session["tracks"][0]["note_count"] == 24  # add_track + 24 takes, none lost
    assert len(session["tracks"][0]["takes"]) == 24


# -- timbres & samples -----------------------------------------------------------------------
def test_timbre_crud_and_preview(api: Api) -> None:
    listing = api.ok("GET", "/api/timbres")
    assert {t["id"] for t in listing["timbres"]} >= {"plucked_clean", "drum_kit", "epiano"}
    assert "sample" in listing["engines"] and all(t["builtin"] for t in listing["timbres"])

    patch = {"id": "glass-bell", "name": "Glass Bell", "engine": "waveform", "waveform": "sine", "family": "keyboard", "envelope": {"release_sec": 0.4}}
    created = api.ok("POST", "/api/timbres", patch, expect=201)["timbre"]
    assert created["envelope"]["release_sec"] == 0.4 and created["builtin"] is False
    assert api.call("POST", "/api/timbres", patch)[0] == 400  # duplicate without overwrite
    updated = api.ok("POST", "/api/timbres?overwrite=1", {**patch, "waveform": "triangle"})["timbre"]
    assert updated["waveform"] == "triangle"
    assert api.ok("GET", "/api/timbres/glass-bell")["timbre"]["name"] == "Glass Bell"

    wav = decode_wav_bytes(api.ok("GET", "/api/timbres/glass-bell/preview.wav?pitch=C5&duration=0.5&sample_rate=8000", raw=True))
    assert wav.sample_rate == 8000 and wav.frame_count == pytest.approx(0.9 * 8000, abs=2)
    for query in ("pitch=H9", "pitch=200", "duration=20", "velocity=0"):
        assert api.call("GET", f"/api/timbres/glass-bell/preview.wav?{query}")[0] == 400

    for bad in ({"id": "x", "engine": "fm"}, {"id": "Bad Id", "engine": "waveform"}, {"id": "x", "engine": "waveform", "wavefrom": "saw"}):
        assert api.call("POST", "/api/timbres", bad)[0] == 400
    assert api.call("POST", "/api/timbres?overwrite=1", {"id": "epiano", "engine": "waveform"})[0] == 400
    assert api.call("GET", "/api/timbres/missing")[0] == 404
    assert api.call("DELETE", "/api/timbres/epiano")[0] == 400

    sid = make_session(api)
    api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "glass-bell"})
    status, body = api.call("DELETE", "/api/timbres/glass-bell")
    assert status == 409 and sid in body["error"]
    api.ok("DELETE", f"/api/sessions/{sid}")
    assert api.ok("DELETE", "/api/timbres/glass-bell") == {"deleted": "glass-bell"}


def test_sample_upload_patch_and_render(api: Api) -> None:
    wav24 = make_wav(220.0, seconds=0.5, rate=22050, width=3, channels=2)
    info = api.ok("POST", "/api/samples?id=cello-a3&root=A3&name=Cello&loop_start=1000&loop_end=9000", wav24, content_type="audio/wav", expect=201)["sample"]
    assert info == {"id": "cello-a3", "name": "Cello", "sample_rate": 22050, "frame_count": 11025, "duration_sec": 0.5, "root_pitch": 57, "loop_start": 1000, "loop_end": 9000}
    assert api.ok("GET", "/api/samples")["samples"] == [info]
    assert api.ok("GET", "/api/samples/cello-a3")["sample"] == info
    stored = decode_wav_bytes(api.ok("GET", "/api/samples/cello-a3/wav", raw=True))
    assert stored.channels == 1 and stored.frame_count == 11025

    assert api.call("POST", "/api/samples?id=cello-a3", wav24, content_type="audio/wav")[0] == 400  # exists
    assert api.call("POST", "/api/samples?id=cello-a3&overwrite=1", wav24, content_type="audio/wav")[0] == 200
    assert api.call("POST", "/api/samples?id=Bad%20Id", wav24, content_type="audio/wav")[0] == 400
    assert api.call("POST", "/api/samples?id=x", wav24, content_type="application/json")[0] == 415
    assert api.call("POST", "/api/samples?id=x", b"garbage", content_type="audio/wav")[0] == 400
    assert api.call("POST", "/api/samples?id=x&root=Q9", wav24, content_type="audio/wav")[0] == 400
    assert api.call("POST", "/api/samples?id=x&loop_start=5", wav24, content_type="audio/wav")[0] == 400

    api.ok("POST", "/api/timbres", {"id": "cello", "engine": "sample", "sample_id": "cello-a3", "family": "keyboard"}, expect=201)
    assert api.call("POST", "/api/timbres", {"id": "ghost", "engine": "sample", "sample_id": "missing"})[0] == 400
    sid = make_session(api)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "cello"})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[57, 0, 2], [64, 2, 2]]})
    wav = decode_wav_bytes(api.ok("GET", f"/api/sessions/{sid}/export.wav?sample_rate=8000", raw=True))
    assert max(map(abs, wav.left)) > 0.05

    assert api.call("DELETE", "/api/samples/cello-a3")[0] == 400  # referenced by the 'cello' timbre
    assert api.call("GET", "/api/samples/nope")[0] == 404


def test_everything_persists_across_server_restart(tmp_path: Path, project_root: Path) -> None:
    data = tmp_path / "data"
    server, thread = start(data, project_root)
    try:
        api = Api(server.server_address[1])
        api.ok("POST", "/api/samples?id=pad-c4&root=C4", make_wav(261.63, 0.3, 16000), content_type="audio/wav", expect=201)
        api.ok("POST", "/api/timbres", {"id": "pad", "engine": "sample", "sample_id": "pad-c4"}, expect=201)
        sid = make_session(api, title="Keeper")
        tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "pad"})["track_id"]
        api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[60, 0, 1]]})
        before = api.ok("GET", f"/api/sessions/{sid}/export.wav?sample_rate=8000", raw=True)
    finally:
        stop(server, thread)

    assert sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()) == [
        "samples/pad-c4.json",
        "samples/pad-c4.wav",
        f"sessions/{sid}.json",
        "timbres/pad.json",
    ]
    server, thread = start(data, project_root)
    try:
        api = Api(server.server_address[1])
        session = api.ok("GET", f"/api/sessions/{sid}")["session"]
        assert session["title"] == "Keeper" and session["tracks"][0]["timbre"] == "pad"
        assert session["history"]["can_undo"] is False
        assert api.ok("GET", f"/api/sessions/{sid}/export.wav?sample_rate=8000", raw=True) == before
        assert make_session(api) == "ses_0002"
    finally:
        stop(server, thread)


# -- v3 studio UI support routes -----------------------------------------------------------
def test_notes_route_replaces_track_notes(api: Api) -> None:
    sid = make_session(api)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[60, 0, 1]]})
    res = api.ok(
        "POST",
        f"/api/sessions/{sid}/tracks/{tid}/notes",
        {"notes": [{"pitch": 60, "start": 0, "duration": 240, "take_id": "take_1"}, {"pitch": 64, "start": 480, "duration": 240}]},
    )
    assert res["take"]["name"] == "Edit" and res["session"]["history"]["undo_label"] == "Edit notes"
    assert [(n["pitch"], n["duration_ticks"]) for n in res["session"]["tracks"][0]["notes"]] == [(60, 240), (64, 240)]
    assert api.call("POST", f"/api/sessions/{sid}/tracks/{tid}/notes", {"notes": "x"})[0] == 400
    assert api.call("POST", f"/api/sessions/{sid}/tracks/{tid}/notes", {"notes": [], "extra": 1})[0] == 400
    assert api.call("POST", f"/api/sessions/{sid}/tracks/{tid}/notes", {"notes": [{"pitch": 1, "start": 0, "duration": 1, "take_id": "nope"}]})[0] == 400


def test_progression_preview_and_presets(api: Api) -> None:
    presets = api.ok("GET", "/api/progression/presets")["presets"]
    assert "pop" in [p["id"] for p in presets]
    res = api.ok("POST", "/api/progression/preview", {"key": "C", "preset": "pop", "tuning": "e_standard"})
    assert res["progression"]["symbols"] == ["C", "G", "Am", "F"]
    assert res["shapes"] == ["x3201x", "3200xx", "x0221x", "xx3211"]
    res = api.ok("POST", "/api/progression/preview", {"key": "D", "mode": "dorian", "seed": 4, "length": 6, "time_signature": [3, 4], "beats_per_chord": 3})
    assert len(res["progression"]["chords"]) == 6 and res["progression"]["beats_per_bar"] == 3 and "shapes" not in res
    for bad in ({"progression": "I-Q"}, {"preset": "nope"}, {"tuning": "banjo", "preset": "pop"}, {"time_signature": "4/4"}, {"foo": 1}):
        status, body = api.call("POST", "/api/progression/preview", bad)
        assert status == 400 and body["error"], bad
    assert api.ok("GET", "/api/sessions")["sessions"] == []  # previews never create sessions


def test_shape_string_brackets_high_frets() -> None:
    from rs_daw.instruments import FretPosition
    from rs_daw.server import _shape_string

    shape = [FretPosition(0, 12, 52), FretPosition(1, 0, 45), FretPosition(3, 9, 64)]
    assert _shape_string(shape, 6) == "(12)0x9xx"


def test_quantize_is_non_destructive_over_http(api: Api) -> None:
    sid = make_session(api, loop_bars=1)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[60, 0.03, 0.4], [62, 0.52, 0.4]]})
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/quantize", {"grid": "1/8", "swing": 0.6667})
    track = res["session"]["tracks"][0]
    assert [(n["start_tick"], n["raw_start_tick"]) for n in track["notes"]] == [(0, 14), (320, 250)]
    assert track["quantized_count"] == 2
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/restore-timing", {})
    assert res["restored"] == 2
    assert [n["start_tick"] for n in res["session"]["tracks"][0]["notes"]] == [14, 250]
    assert res["session"]["tracks"][0]["quantized_count"] == 0
    assert api.call("POST", f"/api/sessions/{sid}/tracks/trk_99/restore-timing", {})[0] == 404


def test_sample_upload_accepts_mp3_and_m4a(api: Api, tmp_path: Path, monkeypatch) -> None:
    import shutil as _shutil
    import subprocess as _subprocess

    from tests.test_codecs import pack_mp3

    mp3 = pack_mp3("bassoon", 0)
    status, body = api.call("POST", "/api/samples?id=bassoon-c&root=48&name=Bassoon", mp3, content_type="audio/mpeg")
    assert status == 201, body
    assert body["sample"]["sample_rate"] == 24000 and body["sample"]["frame_count"] == 48717
    status, body = api.call("POST", "/api/samples?id=bad&root=60", b"not audio at all", content_type="audio/mpeg")
    assert status == 400 and "audio" in body["error"].lower()
    status, body = api.call("POST", "/api/samples?id=bad&root=60", mp3, content_type="text/plain")
    assert status == 415
    m4a_header = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64
    monkeypatch.setenv("RS_DAW_NO_SYSTEM_DECODER", "1")
    status, body = api.call("POST", "/api/samples?id=m4a&root=60", m4a_header, content_type="audio/mp4")
    assert status == 415 and "ffmpeg" in body["error"]
    monkeypatch.delenv("RS_DAW_NO_SYSTEM_DECODER")
    if _shutil.which("ffmpeg"):
        out = tmp_path / "tone.m4a"
        proc = _subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=0.5", "-c:a", "aac", str(out)], capture_output=True
        )
        if proc.returncode == 0:
            status, body = api.call("POST", "/api/samples?id=tone-m4a&root=69", out.read_bytes(), content_type="audio/mp4")
            assert status == 201 and body["sample"]["root_pitch"] == 69


def test_track_sound_route_and_sampled_export_header(api: Api) -> None:
    sid = make_session(api)
    tid = api.ok("POST", f"/api/sessions/{sid}/tracks", {"timbre": "slap-bass"})["track_id"]
    api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}/record", {"notes": [[40, 0, 1], [43, 2, 1]]})
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}", {"sound": {"cutoff": 700, "reverb": 0.5}})
    assert res["session"]["tracks"][0]["sound"] == {"cutoff": 700.0, "reverb": 0.5}
    status, body = api.call("POST", f"/api/sessions/{sid}/tracks/{tid}", {"sound": {"cutoff": 5}})
    assert status == 400 and "cutoff" in body["error"]
    with urlopen(Request(api.base + f"/api/sessions/{sid}/export.wav?sample_rate=8000"), timeout=60) as resp:
        assert resp.headers["X-RSDaw-Render"] == "sampled" and resp.read(4) == b"RIFF"
    res = api.ok("POST", f"/api/sessions/{sid}/tracks/{tid}", {"sound": {}})
    assert res["session"]["tracks"][0]["sound"] == {}
