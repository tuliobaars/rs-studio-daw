"""RockShiny preset library: importer, catalog, riffs/loops, demo songs, timbres, API and CLI."""

from __future__ import annotations

import filecmp
import json
from pathlib import Path
import shutil
from urllib.request import Request, urlopen

import pytest

from rs_daw.audio import (
    SynthPatch,
    TimbreRegistry,
    default_timbre_registry,
    library_standin,
    render_patch_note,
    uses_library_timbres,
)
from rs_daw.cli import main as cli_main
from rs_daw.library import (
    DEMO_SONGS,
    FAMILY_DIRS,
    demo_songs,
    gm_program,
    import_rockshiny_presets,
    load_library,
    riff_notes,
    riff_swing_ratio,
    standin_patch_fields,
    track_family,
)
from rs_daw.session import LoopSession, SessionStore

from tests.test_session_api import Api, make_session, start, stop


@pytest.fixture(scope="module")
def library():
    lib = load_library()
    if not lib.presets:
        pytest.skip("preset library not imported")
    return lib


def _mini_export(tmp_path: Path, library_dir: Path, ids: list[str]) -> Path:
    """A small RockShiny-style export (family folders + samples/) copied from the integrated library."""
    src = tmp_path / "export"
    for pid in ids:
        path = next((library_dir / "source").glob(f"*/{pid}.json"))
        (src / path.parent.name).mkdir(parents=True, exist_ok=True)
        shutil.copy(path, src / path.parent.name / path.name)
        doc = json.loads(path.read_text())
        if doc["engine"] == "sampler":
            pack = doc["sampler"]["samples"].split("/")[1]
            (src / "samples").mkdir(exist_ok=True)
            shutil.copy(library_dir / "samples" / pack, src / "samples" / pack)
    return src


# -- importer -----------------------------------------------------------------------------
def test_committed_library_regenerates_byte_for_byte(project_root: Path, tmp_path: Path, library) -> None:
    summary = import_rockshiny_presets(project_root / "web" / "presets", tmp_path / "out")
    assert (summary["presets"], summary["instruments"], summary["riffs"]) == (179, 149, 30)
    for name in ("library.json", "library.js"):
        assert filecmp.cmp(project_root / "web" / "presets" / name, tmp_path / "out" / name, shallow=False), name
    packs = sorted(p.name for p in (tmp_path / "out" / "samples").iterdir())
    assert packs == sorted(p.name for p in (project_root / "web" / "presets" / "samples").iterdir())
    assert len(packs) == 148  # slow-strings shares the string-ensemble pack


def test_import_is_idempotent_and_prunes_stale_packs(project_root: Path, tmp_path: Path, library) -> None:
    lib_dir = project_root / "web" / "presets"
    src = _mini_export(tmp_path, lib_dir, ["clean-guitar", "funk-kit", "funk-groove", "slow-strings"])
    out = tmp_path / "lib"
    first = import_rockshiny_presets(src, out)
    assert (first["instruments"], first["riffs"]) == (3, 1)
    assert sorted(p.name for p in (out / "samples").iterdir()) == ["clean-guitar.js", "funk-kit.js", "string-ensemble.js"]
    snapshot = (out / "library.json").read_bytes()
    (out / "samples" / "obsolete-pack.js").write_text('"use strict";\n')
    import_rockshiny_presets(src, out)
    assert (out / "library.json").read_bytes() == snapshot
    assert not (out / "samples" / "obsolete-pack.js").exists()
    pack = (out / "samples" / "clean-guitar.js").read_text()
    assert pack.splitlines()[1] == '"use strict";' and "data:audio/mpeg;base64," in pack


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(format="other/1"), "format must be"),
        (lambda d: d.update(id="Bad Id"), "invalid id"),
        (lambda d: d.update(family="Kazoos"), "unknown family"),
        (lambda d: d.update(engine="fm"), "unknown engine"),
        (lambda d: d["sampler"].update(samples="../etc/passwd.js"), "sample pack must be"),
        (lambda d: d["sampler"].update(samples="samples/missing-pack.js"), "is missing"),
        (lambda d: d["sampler"]["zones"][0].update(sample=99), "out of range"),
        (lambda d: d["sampler"]["zones"][0].update(lo=90, hi=10), "bad zone key range"),
        (lambda d: d.update(id="renamed"), "does not match the file name"),
    ],
)
def test_import_rejects_invalid_presets(project_root: Path, tmp_path: Path, library, mutate, message: str) -> None:
    src = _mini_export(tmp_path, project_root / "web" / "presets", ["clean-guitar"])
    path = src / "guitars" / "clean-guitar.json"
    doc = json.loads(path.read_text())
    mutate(doc)
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match=message):
        import_rockshiny_presets(src, tmp_path / "out")
    assert not (tmp_path / "out" / "library.json").exists()  # nothing is written on failure


def test_import_rejects_riffs_with_unknown_instruments_and_empty_exports(project_root: Path, tmp_path: Path, library) -> None:
    src = _mini_export(tmp_path, project_root / "web" / "presets", ["funk-groove"])  # riff without its kit
    with pytest.raises(ValueError, match="played by unknown preset 'funk-kit'"):
        import_rockshiny_presets(src, tmp_path / "out")
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="no presets found"):
        import_rockshiny_presets(tmp_path / "empty", tmp_path / "out")
    with pytest.raises(ValueError, match="different directory"):
        import_rockshiny_presets(src, src)


# -- catalog ------------------------------------------------------------------------------
def test_catalog_contents_and_families(library) -> None:
    counts: dict[str, int] = {}
    for p in library.presets:
        counts[p["family"]] = counts.get(p["family"], 0) + 1
    assert counts == {
        "Keyboards": 22, "Mallets": 10, "Guitars": 13, "Bass": 11, "Strings": 11, "Brass": 8, "Woodwinds": 10,
        "Synths": 16, "Voices": 8, "World": 9, "Drums": 15, "From songs": 16, "Riffs & Loops": 30,
    }  # fmt: skip
    assert set(counts) == set(FAMILY_DIRS)
    for p in library.instruments:
        assert p["sampler"]["samples"].startswith("presets/samples/") and p["track_family"] in ("guitar", "bass", "keyboard", "drums")
        assert 0 <= p["gm_program"] <= 127
        assert "timbre" not in p  # the heavy analysis blob stays in source/
    for riff in library.riffs:
        assert library.get(riff["pattern"]["preset"])["engine"] == "sampler"
    song_presets = [p for p in library.instruments if p.get("song")]
    assert len(song_presets) == 16 and all({"song", "artist"} <= set(p["song"]) for p in song_presets)


def test_track_family_and_gm_program_mapping(library) -> None:
    expect = {
        "grand-piano": ("keyboard", 0), "funk-kit": ("drums", 0), "slap-bass": ("bass", 36),
        "distortion-guitar": ("guitar", 30), "alto-sax": ("keyboard", 65), "string-ensemble": ("keyboard", 48),
        "edyn-bass": ("bass", 33), "edyn-kit": ("drums", 0), "warm-pad": ("keyboard", 89), "sitar": ("keyboard", 104),
    }  # fmt: skip
    for pid, (family, program) in expect.items():
        preset = library.get(pid)
        assert (track_family(preset), gm_program(preset)) == (family, program), pid


# -- riffs ----------------------------------------------------------------------------------
def test_every_riff_converts_without_losing_notes_and_drums_hit_real_pads(library) -> None:
    for riff in library.riffs:
        pat = riff["pattern"]
        notes = riff_notes(riff, float(pat["bars"] * pat["beats"]))
        assert len(notes) == len(pat["notes"]), riff["id"]
        if pat["drums"]:
            kit = library.get(pat["preset"])["sampler"]["kit"]
            assert all(str(n[0]) in kit for n in notes), riff["id"]


def test_drum_riffs_use_absolute_gm_keys_and_ignore_transpose(library) -> None:
    latin = library.get("latin-tumbao")
    assert sorted({n[0] for n in riff_notes(latin, 4.0)}) == [62, 63, 64, 69, 75]
    assert riff_notes(latin, 4.0, transpose=5) == riff_notes(latin, 4.0)


def test_melodic_riffs_transpose_tile_and_swing(library) -> None:
    octaves = library.get("funk-octaves")  # 1 bar, root E2, straight
    bar = riff_notes(octaves, 4.0)
    two_bars = riff_notes(octaves, 8.0)
    assert len(two_bars) == 2 * len(bar) and two_bars[len(bar)][1] == pytest.approx(bar[0][1] + 4.0)
    assert [n[0] - 2 for n in bar] == [n[0] for n in riff_notes(octaves, 4.0, transpose=-2)]
    half = riff_notes(library.get("walking-bass"), 2.0)  # a 2-bar riff cut to half a bar
    assert all(n[1] < 2.0 and n[1] + n[2] <= 2.0 + 1e-9 for n in half)
    lick = library.get("blues-lick")  # swing 0.2 -> 0.6 ratio
    assert riff_swing_ratio(lick["pattern"]["swing"]) == pytest.approx(0.6)
    straight = {round(n["t"], 3) for n in lick["pattern"]["notes"]}
    swung = {round(n[1], 3) for n in riff_notes(lick, 4.0)}
    assert 0.5 in straight and 0.5 not in swung and 0.6 in swung  # offbeat eighth delayed to 0.6


# -- timbres --------------------------------------------------------------------------------
def test_library_timbres_are_read_only_registry_entries(library) -> None:
    reg = default_timbre_registry()
    grand = reg.get_patch("grand-piano")
    assert (grand.engine, grand.source, grand.builtin, grand.gm_program, grand.family) == ("library", "library", True, 0, "keyboard")
    data = grand.to_dict()
    assert data["source"] == "library" and data["library"]["family"] == "Keyboards" and data["library"]["zones"] == 36
    assert reg.get_patch("funk-kit").to_dict()["library"]["kit"]["36"] == "Kick"
    ids = [p.id for p in reg.patches()]
    assert ids[:7] == sorted(p.id for p in reg.patches() if p.source == "builtin")
    assert len(ids) == 7 + 149
    with pytest.raises(ValueError, match="Library timbre"):
        reg.register_patch({"id": "grand-piano", "engine": "waveform"}, overwrite=True)
    with pytest.raises(ValueError, match="Library timbre"):
        reg.remove_patch("funk-kit")
    with pytest.raises(ValueError, match="engine"):
        SynthPatch.from_dict({"id": "fake", "engine": "library"})
    assert TimbreRegistry(include_library=False).has_patch("grand-piano") is False


def test_standin_voices_render_every_library_instrument(library) -> None:
    """The fallback voices (used when a sample pack cannot be decoded) cover every instrument."""
    reg = default_timbre_registry()
    for preset in library.instruments:
        pitches = (36, 38, 42) if preset["track_family"] == "drums" else (40, 64)
        standin = library_standin(reg.get_patch(preset["id"]))
        for pitch in pitches:
            frames = render_patch_note(standin, pitch, 0.2, 0.8, sample_rate=8000)
            peak = max(map(abs, frames))
            assert 0.01 < peak < 1.5, (preset["id"], pitch, peak)
    assert standin_patch_fields(library.get("funk-kit")) == {"engine": "drum_kit"}
    assert standin_patch_fields(library.get("distortion-guitar"))["drive"] == 0.65
    assert uses_library_timbres(reg, ["epiano", "grand-piano"]) and not uses_library_timbres(reg, ["epiano"])


# -- sessions ---------------------------------------------------------------------------------
def test_add_loop_track_extends_loop_and_is_one_undo_step(library) -> None:
    session = LoopSession("ses_0001", bpm=120, loop_bars=1)
    track = session.add_loop_track("walking-bass", transpose=2)
    assert session.loop_bars == 2 and track.timbre == "upright-bass" and track.program == 32
    assert [(k.name, k.note_count) for k in track.takes] == [("Walking Bass", 8)]
    assert track.notes[0].pitch == 43 + 2
    assert session.undo() == "Add loop"
    assert session.tracks == [] and session.loop_bars == 1
    other = session.add_loop_track("funk-groove", instrument="acoustic-kit", name="Kit", gain=0.5, pan=-0.3)
    assert (other.timbre, other.name, other.gain, other.pan, other.channel) == ("acoustic-kit", "Kit", 0.5, -0.3, 9)
    for bad in ({"loop_id": "nope"}, {"loop_id": "grand-piano"}, {"loop_id": "funk-groove", "transpose": 40}):
        with pytest.raises(ValueError):
            session.add_loop_track(**bad)


def test_every_demo_song_builds_a_clean_session(library) -> None:
    store = SessionStore()
    listed = demo_songs()
    assert [d["id"] for d in listed] == [d.id for d in DEMO_SONGS]
    for demo in DEMO_SONGS:
        session = store.create_from_demo(demo.id)
        assert (session.title, session.bpm, session.loop_bars) == (demo.title, demo.bpm, demo.bars)
        assert [t.name for t in session.tracks] == [p.name for p in demo.parts]
        assert all(t.notes for t in session.tracks) and not session.can_undo
        midi = session.to_midi()
        assert len(midi.tracks) == len(demo.parts) + 1
    with pytest.raises(ValueError, match="Unknown demo"):
        store.create_from_demo("polka")
    lofi = next(d for d in listed if d["id"] == "lofi-study")
    assert lofi["parts"][1] == {"name": "Felt Piano", "riff": "ballad-arpeggio", "instrument": "felt-piano", "instrument_name": "Felt Piano"}


# -- API & CLI --------------------------------------------------------------------------------
@pytest.fixture
def api(tmp_path: Path, project_root: Path):
    server, thread = start(tmp_path / "data", project_root)
    try:
        yield Api(server.server_address[1])
    finally:
        stop(server, thread)


def test_library_and_demo_routes(api: Api, library) -> None:
    data = api.ok("GET", "/api/library")
    summary = data["summary"]
    assert (summary["instruments"], summary["riffs"]) == (149, 30)
    assert sum(summary["families"].values()) == 179 and summary["families"]["Riffs & Loops"] == 30
    assert len(data["presets"]) == 179 and "zones" not in json.dumps(data["presets"][0])
    bass = api.ok("GET", "/api/library?family=Bass")["presets"]
    assert len(bass) == 11 and all(p["track_family"] == "bass" for p in bass)
    assert [p["id"] for p in api.ok("GET", "/api/library?q=marimba")["presets"]] == ["marimba", "marimba-groove"]
    loop = next(p for p in data["presets"] if p["id"] == "house-bass")
    assert loop["loop"]["preset"] == "synth-bass" and loop["loop"]["bpm"] == 124
    demos = api.ok("GET", "/api/demos")["demos"]
    assert len(demos) == 8 and demos[0]["parts"][0]["instrument"] == "funk-kit"
    health = api.ok("GET", "/api/health")
    assert {"library", "demos"} <= set(health["capabilities"])


def test_demo_session_loops_and_render_header(api: Api, library) -> None:
    session = api.ok("POST", "/api/sessions", {"demo": "house-party"}, expect=201)["session"]
    assert [t["timbre"] for t in session["tracks"]] == ["dance-kit", "synth-bass", "bright-piano"]
    assert session["history"]["can_undo"] is False
    assert api.call("POST", "/api/sessions", {"demo": "nope"})[0] == 400
    assert api.call("POST", "/api/sessions", {"demo": "house-party", "bpm": 90})[0] == 400

    res = api.ok("POST", f"/api/sessions/{session['id']}/loops", {"loop_id": "acid-line", "transpose": -3, "name": "Acid"})
    assert res["track_id"] == "trk_4" and res["session"]["history"]["undo_label"] == "Add loop"
    assert api.call("POST", f"/api/sessions/{session['id']}/loops", {"loop_id": "nope"})[0] == 400
    assert api.call("POST", f"/api/sessions/{session['id']}/loops", {})[0] == 400

    with urlopen(Request(api.base + f"/api/sessions/{session['id']}/export.wav?sample_rate=8000"), timeout=60) as resp:
        assert resp.headers["X-RSDaw-Render"] == "sampled" and resp.read(4) == b"RIFF"
    plain = make_session(api)
    api.ok("POST", f"/api/sessions/{plain}/tracks", {"timbre": "epiano"})
    with urlopen(api.base + f"/api/sessions/{plain}/export.wav?sample_rate=8000", timeout=60) as resp:
        assert resp.headers["X-RSDaw-Render"] == "exact"


def test_progression_can_play_on_library_instruments(api: Api, library) -> None:
    sid = make_session(api)
    body = {"key": "C", "preset": "pop", "instrument": "keys", "chord_timbre": "warm-pad", "bass_timbre": "synth-bass"}
    res = api.ok("POST", f"/api/sessions/{sid}/progression", body)
    assert [(t["timbre"], t["program"]) for t in res["session"]["tracks"]] == [("warm-pad", 89), ("synth-bass", 38)]
    guitar = api.ok("POST", f"/api/sessions/{sid}/progression", {"key": "G", "preset": "pop", "chord_timbre": "steel-guitar", "tuning": "drop_d"})
    assert guitar["session"]["tracks"][2]["tuning_id"] == "drop_d"
    assert api.call("POST", f"/api/sessions/{sid}/progression", {"preset": "pop", "chord_timbre": "kazoo"})[0] == 400


def test_cli_import_presets(project_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], library) -> None:
    src = _mini_export(tmp_path, project_root / "web" / "presets", ["grand-piano", "ballad-arpeggio"])
    assert cli_main(["import-presets", str(src), "--dest", str(tmp_path / "lib")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["instruments"], out["riffs"]) == (1, 1)
    assert cli_main(["import-presets", str(tmp_path / "nothing"), "--dest", str(tmp_path / "lib2")]) == 2
    assert "no presets found" in json.loads(capsys.readouterr().err)["error"]
