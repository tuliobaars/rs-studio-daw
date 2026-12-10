"""Tests for rs_daw.session: loop recording, overdub/punch/replace, mute/solo, undo/redo, export, and store."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rs_daw.audio import TimbreRegistry, load_wav_sample, read_wav
from rs_daw.chart import load_chart_json, validate_chart_dict
from rs_daw.fixtures import build_blues_shuffle_midi
from rs_daw.midi import META_MARKER, MetaEvent, parse_midi_bytes, serialize_midi
from rs_daw.session import (
    MAX_HISTORY,
    MAX_TRACKS,
    LoopSession,
    RevisionConflict,
    SessionStore,
)

from tests.test_timbres import make_wav

TPB = 480


def new_session(**kwargs) -> LoopSession:
    params = {"bpm": 120.0, "loop_bars": 2, **kwargs}
    return LoopSession("ses_0001", **params)


def notes_of(session: LoopSession, track_id: str) -> list[tuple[int, int, int, int, str]]:
    return [(n.pitch, n.start_tick, n.duration_ticks, n.velocity, n.take_id) for n in session.get_track(track_id).notes]


# -- construction & tracks ---------------------------------------------------------------
def test_session_timing_properties() -> None:
    s = new_session(time_signature="7/8", loop_bars=3, bpm=90)
    assert s.bar_ticks == 7 * 240 and s.loop_ticks == 3 * 1680
    assert s.beats_per_bar == 3.5
    assert s.loop_seconds == pytest.approx(3 * 3.5 * 60 / 90)


@pytest.mark.parametrize(
    "kwargs",
    [{"bpm": 5}, {"loop_bars": 0}, {"loop_bars": 65}, {"time_signature": "4/3"}, {"time_signature": [4]}, {"title": " "}],
)
def test_session_rejects_invalid_settings(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        new_session(**kwargs)


def test_session_id_format_is_enforced() -> None:
    with pytest.raises(ValueError):
        LoopSession("../etc/passwd")


def test_add_track_defaults_by_family() -> None:
    s = new_session()
    guitar = s.add_track(timbre="plucked_drive", tuning_id="drop_d")
    bass = s.add_track(timbre="bass_finger")
    drums = s.add_track(timbre="drum_kit")
    keys = s.add_track(name="  Pad  ", timbre="saw_lead", gain=0.5, pan=-0.4)
    assert [(t.id, t.family, t.channel, t.program, t.tuning_id) for t in s.tracks] == [
        ("trk_1", "guitar", 0, 27, "drop_d"),
        ("trk_2", "bass", 1, 33, "bass_4_standard"),
        ("trk_3", "drums", 9, 0, None),
        ("trk_4", "keyboard", 2, 4, None),
    ]
    assert guitar.name == "Overdrive Guitar 1" and keys.name == "Pad" and (keys.gain, keys.pan) == (0.5, -0.4)
    assert bass.tuning_id and drums.channel == 9


@pytest.mark.parametrize(
    "kwargs",
    [{"timbre": "nope"}, {"timbre": 5}, {"tuning_id": "bass_4_standard"}, {"tuning_id": "zither"}, {"gain": 3}, {"pan": 2}, {"name": ""}],
)
def test_add_track_validation(kwargs: dict) -> None:
    s = new_session()
    with pytest.raises(ValueError):
        s.add_track(**kwargs)
    assert s.tracks == [] and not s.can_undo  # failed edits leave no trace


def test_track_and_channel_limits() -> None:
    s = new_session()
    for _ in range(15):
        s.add_track(timbre="epiano")
    with pytest.raises(ValueError, match="channel"):
        s.add_track(timbre="epiano")  # 15 melodic channels (channel 10 is reserved for drums)
    s.add_track(timbre="drum_kit")
    with pytest.raises(ValueError, match=str(MAX_TRACKS)):
        s.add_track(timbre="drum_kit")


def test_update_track_timbre_family_switch_moves_channel_and_tuning() -> None:
    s = new_session()
    t = s.add_track(timbre="plucked_clean")
    s.update_track(t.id, timbre="drum_kit")
    assert (t.family, t.channel, t.program, t.tuning_id) == ("drums", 9, 0, None)
    s.update_track(t.id, timbre="bass_finger", name="Low End", gain=1.2)
    assert (t.family, t.channel, t.tuning_id, t.name, t.gain) == ("bass", 0, "bass_4_standard", "Low End", 1.2)
    for bad in ({"mute": "yes"}, {"colour": "red"}, {}, {"tuning_id": "e_standard"}, {"program": 128}):
        with pytest.raises(ValueError):
            s.update_track(t.id, **bad)
    with pytest.raises(KeyError):
        s.update_track("trk_99", mute=True)


# -- recording -----------------------------------------------------------------------------
def test_record_units_are_equivalent() -> None:
    results = []
    for units, notes in (
        ("ticks", [[60, 480, 240]]),
        ("beats", [[60, 1.0, 0.5]]),
        ("seconds", [[60, 0.5, 0.25]]),  # 120 BPM: one beat = 0.5 s
    ):
        s = new_session()
        t = s.add_track()
        s.record(t.id, notes, units=units)
        results.append(notes_of(s, t.id))
    assert results[0] == results[1] == results[2] == [(60, 480, 240, 100, "take_1")]


def test_record_accepts_objects_note_names_and_velocity() -> None:
    s = new_session()
    t = s.add_track()
    take = s.record(t.id, [{"pitch": "E2", "start": 0, "duration": 1, "velocity": 64}, ["G2", 1, 1]], take_name="  Riff ")
    assert take.to_dict() == {"id": "take_1", "name": "Riff", "mode": "overdub", "note_count": 2}
    assert notes_of(s, t.id) == [(40, 0, 480, 64, "take_1"), (43, 480, 480, 100, "take_1")]


@pytest.mark.parametrize(
    "notes",
    [[], [[60, 0, 0]], [[60, -1, 1]], [[128, 0, 1]], [[60, 0, 1, 0]], [{"pitch": 60, "start": 0}], [{"pitch": 60, "start": 0, "duration": 1, "vel": 3}], ["C4"]],
)
def test_record_rejects_bad_notes(notes: list) -> None:
    s = new_session()
    t = s.add_track()
    with pytest.raises(ValueError):
        s.record(t.id, notes)
    assert t.notes == [] and s.revision == 1


def test_record_rejects_bad_mode_units_and_punch_usage() -> None:
    s = new_session()
    t = s.add_track()
    with pytest.raises(ValueError):
        s.record(t.id, [[60, 0, 1]], mode="loop")
    with pytest.raises(ValueError):
        s.record(t.id, [[60, 0, 1]], units="bars")
    with pytest.raises(ValueError):
        s.record(t.id, [[60, 0, 1]], punch_range=[0, 1])


def test_later_passes_wrap_and_tails_clip_at_loop_end() -> None:
    s = new_session(loop_bars=1)  # 4 beats = 1920 ticks
    t = s.add_track()
    s.record(t.id, [[60, 3.5, 2.0], [62, 4.25, 0.5], [64, 9.0, 0.5]])
    assert notes_of(s, t.id) == [
        (62, 120, 240, 100, "take_1"),  # pass 2, beat 0.25
        (64, 480, 240, 100, "take_1"),  # pass 3, beat 1.0
        (60, 1680, 240, 100, "take_1"),  # tail clipped at the loop end
    ]


def test_quantize_on_record_and_loop_end_wraps_to_zero() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track()
    s.record(t.id, [[60, 1.04, 0.5], [62, 3.97, 0.5], [64, 2.5, 0.5]], quantize={"grid": "1/8", "swing": 2 / 3})
    # 1.04 -> beat 1; 3.97 -> loop end (1920) -> wraps to 0; straight offbeat 2.5 -> swung offbeat 2 + 2/3
    assert [(n[0], n[1]) for n in notes_of(s, t.id)] == [(62, 0), (60, 480), (64, 1280)]


def test_overdub_newer_note_wins_and_overlaps_truncate() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 2, 80], [62, 1, 1]])
    s.record(t.id, [[60, 0, 1, 110], [62, 1.5, 1]])
    assert notes_of(s, t.id) == [
        (60, 0, 480, 110, "take_2"),
        (62, 480, 240, 100, "take_1"),  # truncated by the overdubbed 62 at beat 1.5
        (62, 720, 480, 100, "take_2"),
    ]
    assert [(k.id, k.note_count) for k in t.takes] == [("take_1", 1), ("take_2", 2)]


def test_replace_mode_clears_the_track() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1], [62, 1, 1]])
    s.record(t.id, [[67, 2, 1]], mode="replace")
    assert notes_of(s, t.id) == [(67, 960, 480, 100, "take_2")]
    assert [k.id for k in t.takes] == ["take_2"]  # empty takes are dropped


def test_punch_mode_default_and_explicit_ranges() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, b, 0.5] for b in range(8)])
    s.record(t.id, [[72, 2.0, 0.5], [72, 3.0, 0.5]], mode="punch")  # erases starts in [2, 3.5)
    assert [(n[0], n[1] // TPB) for n in notes_of(s, t.id)] == [(60, 0), (60, 1), (72, 2), (72, 3), (60, 4), (60, 5), (60, 6), (60, 7)]
    s.record(t.id, [[74, 5.0, 0.5]], mode="punch", punch_range=[4, 7])
    assert [(n[0], n[1] // TPB) for n in notes_of(s, t.id)][4:] == [(74, 5), (60, 7)]
    for bad in ([5, 4], [0, 99], [1]):
        with pytest.raises(ValueError):
            s.record(t.id, [[74, 5.0, 0.5]], mode="punch", punch_range=bad)


def test_delete_take_clear_track_and_quantize_track_keep_take_ids() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0.1, 0.5], [62, 1.05, 0.5]])
    s.record(t.id, [[64, 2.02, 0.5]])
    report = s.quantize_track(t.id, {"grid": "1/4"})
    assert report.notes_moved == 3
    assert notes_of(s, t.id) == [(60, 0, 240, 100, "take_1"), (62, 480, 240, 100, "take_1"), (64, 960, 240, 100, "take_2")]
    s.delete_take(t.id, "take_1")
    assert [n[0] for n in notes_of(s, t.id)] == [64] and [k.id for k in t.takes] == ["take_2"]
    with pytest.raises(KeyError):
        s.delete_take(t.id, "take_1")
    s.clear_track(t.id)
    assert t.notes == [] and t.takes == []


def test_mute_and_solo_decide_audible_tracks() -> None:
    s = new_session()
    a, b, c = (s.add_track(timbre=x) for x in ("plucked_clean", "bass_finger", "drum_kit"))
    assert s.audible_tracks() == [a, b, c]
    s.update_track(b.id, mute=True)
    assert s.audible_tracks() == [a, c]
    s.update_track(c.id, solo=True)
    assert s.audible_tracks() == [c]
    s.update_track(b.id, solo=True)
    assert s.audible_tracks() == [c]  # a muted track stays silent even when soloed


# -- settings ------------------------------------------------------------------------------
def test_shrinking_loop_drops_and_clips_notes() -> None:
    s = new_session(loop_bars=2)
    t = s.add_track()
    s.record(t.id, [[60, 0, 1], [62, 3.5, 1], [64, 6, 1]])
    s.update_settings(loop_bars=1, bpm=90, title="Shorter")
    assert notes_of(s, t.id) == [(60, 0, 480, 100, "take_1"), (62, 1680, 240, 100, "take_1")]
    assert (s.bpm, s.title, s.loop_bars) == (90.0, "Shorter", 1)
    s.undo()
    assert len(t.notes) == 3 and (s.loop_bars, s.bpm, s.title) == (2, 120.0, "Untitled Loop")


# -- undo / redo ---------------------------------------------------------------------------
def test_undo_redo_labels_and_redo_invalidation() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1]])
    s.update_track(t.id, mute=True)
    assert s.to_dict()["history"] == {"can_undo": True, "can_redo": False, "undo_label": "Mute track", "redo_label": None}
    assert s.undo() == "Mute track" and not s.get_track(t.id).mute
    assert s.undo() == "Overdub" and s.get_track(t.id).notes == []
    assert s.redo() == "Overdub" and len(s.get_track(t.id).notes) == 1
    s.update_track(t.id, solo=True)  # a new edit invalidates the redo stack
    assert not s.can_redo
    with pytest.raises(ValueError):
        s.redo()
    assert s.undo() == "Solo track" and s.undo() == "Overdub" and s.undo() == "Add track"
    assert s.tracks == []
    with pytest.raises(ValueError):
        s.undo()


def test_track_references_survive_rollback_undo_and_redo() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1]])
    with pytest.raises(ValueError):
        s.record(t.id, [[60, 0, -1]])  # failed edit rolls back in place
    s.update_track(t.id, gain=0.1)
    s.undo()
    assert s.get_track(t.id) is t and t.gain == 0.8 and len(t.notes) == 1
    s.redo()
    assert s.get_track(t.id) is t and t.gain == 0.1


def test_undo_restores_identity_of_ids_and_revision_increases() -> None:
    s = new_session()
    s.add_track()
    rev = s.revision
    s.undo()
    assert s.revision == rev + 1
    assert s.add_track().id == "trk_1"  # counters are part of the undoable state


def test_history_is_bounded() -> None:
    s = new_session()
    t = s.add_track()
    for i in range(MAX_HISTORY + 20):
        s.update_track(t.id, gain=(i % 10) / 10)
    count = 0
    while s.can_undo:
        s.undo()
        count += 1
    assert count == MAX_HISTORY


def test_import_midi_is_one_undo_step_and_fits_loop() -> None:
    s = new_session(bpm=108, loop_bars=2)
    created = s.import_midi(build_blues_shuffle_midi())
    assert [t.timbre for t in created] == ["plucked_clean", "bass_finger", "drum_kit"]
    assert s.loop_bars == 8  # the 8-bar fixture extends the 2-bar loop
    assert all(t.notes for t in created)
    assert s.undo() == "Import MIDI"
    assert s.tracks == [] and s.loop_bars == 2


def test_import_midi_rescales_ticks() -> None:
    from rs_daw.midi import MidiBuilder

    builder = MidiBuilder(bpm=120, ticks_per_beat=96)
    builder.add_track("Lead", channel=0, program=27, notes=[(60, 1.0, 0.5, 90)])
    s = new_session()
    (track,) = s.import_midi(builder.build(), tuning_ids={1: "open_g"}, names={1: "Lead Line"})
    assert notes_of(s, track.id) == [(60, 480, 240, 90, "take_1")]
    assert (track.name, track.tuning_id) == ("Lead Line", "open_g")
    with pytest.raises(ValueError):
        s.import_midi(MidiBuilder().build())


# -- export --------------------------------------------------------------------------------
def _demo_session() -> LoopSession:
    s = new_session(loop_bars=1)
    g = s.add_track(timbre="plucked_clean")
    b = s.add_track(timbre="bass_finger")
    d = s.add_track(timbre="drum_kit")
    s.record(g.id, [[52, 0, 1], [55, 1, 1], [59, 2, 1], [64, 3, 1]])
    s.record(b.id, [[28, 0, 2], [31, 2, 2]])
    s.record(d.id, [[36, 0, 0.25], [38, 1, 0.25], [36, 2, 0.25], [38, 3, 0.25]])
    return s


def test_to_midi_structure_loops_and_mute() -> None:
    s = _demo_session()
    midi = parse_midi_bytes(serialize_midi(s.to_midi(loops=3)))
    assert midi.duration_ticks() == 3 * 1920
    assert [m[2] for m in midi.markers()] == ["Loop 1", "Loop 2", "Loop 3"]
    assert [t.resolved_name(i) for i, t in enumerate(midi.tracks)][1:] == [t.name for t in s.tracks]
    assert midi.tracks[1].programs_used() == {0: 27} and midi.tracks[3].programs_used() == {}
    assert len(midi.extract_notes(track_index=1)) == 12

    s.update_track("trk_2", mute=True)
    assert len(s.to_midi().tracks) == 3
    assert len(s.to_midi(include_muted=True).tracks) == 4
    with pytest.raises(ValueError):
        s.to_midi(loops=0)


def test_render_audio_is_exact_loop_length_and_seamless() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track(timbre="epiano")
    s.record(t.id, [[60, 3.5, 0.5]])  # release tail crosses the loop end
    seamless = s.render_audio(sample_rate=8000)
    assert seamless.frame_count == 2 * 8000  # 4 beats @ 120 BPM = 2 s
    assert max(map(abs, seamless.left[:200])) > 0.0  # tail folded onto the loop start
    raw = s.render_audio(sample_rate=8000, seamless=False)
    assert raw.frame_count > seamless.frame_count and max(map(abs, raw.left[:200])) == 0.0
    empty = new_session().render_audio(sample_rate=8000)
    assert empty.frame_count == 4 * 8000 and max(empty.left) == 0.0


def test_render_uses_session_gain_and_custom_timbres() -> None:
    reg = TimbreRegistry()
    reg.add_sample(load_wav_sample(make_wav(220.0, seconds=0.5, rate=8000), "tone", 57))
    reg.register_patch({"id": "tone-keys", "engine": "sample", "sample_id": "tone", "family": "keyboard"})
    s = LoopSession("ses_0002", bpm=120, loop_bars=1, registry=reg)
    t = s.add_track(timbre="tone-keys", gain=1.0)
    s.record(t.id, [[57, 0, 1]])
    loud = max(map(abs, s.render_audio(sample_rate=8000).left))
    s.update_track(t.id, gain=0.25)
    quiet = max(map(abs, s.render_audio(sample_rate=8000).left))
    assert loud > 0.1 and quiet == pytest.approx(loud / 4, rel=0.05)


def test_chart_export_uses_track_tunings() -> None:
    s = _demo_session()
    s.update_track("trk_1", tuning_id="drop_d")
    chart = s.to_chart(loops=2)
    assert validate_chart_dict(chart.to_dict()) == []
    assert [(a.instrument_family, a.tuning.id) for a in chart.arrangements] == [("guitar", "drop_d"), ("bass", "bass_4_standard")]
    assert [sec.name for sec in chart.sections] == ["Loop 1", "Loop 2"]
    assert any(e.preset == "drum_kit" for e in chart.backing_events)


def test_export_writes_all_formats_deterministically(tmp_path: Path) -> None:
    a = _demo_session().export(tmp_path / "a", loops=2, sample_rate=8000)
    b = _demo_session().export(tmp_path / "b", loops=2, sample_rate=8000)
    assert sorted(a) == ["chart", "mid", "wav"]
    for fmt in a:
        assert a[fmt].read_bytes() == b[fmt].read_bytes()
    assert read_wav(a["wav"]).frame_count == 2 * 2 * 8000
    assert load_chart_json(a["chart"])["id"] == "ses_0001"
    only_mid = _demo_session().export(tmp_path / "c", formats=["mid"])
    assert list(only_mid) == ["mid"]
    with pytest.raises(ValueError):
        _demo_session().export(tmp_path / "d", formats=["mp3"])


# -- serialization & store -----------------------------------------------------------------
def test_session_json_roundtrip_and_clone(tmp_path: Path) -> None:
    s = _demo_session()
    s.update_track("trk_3", solo=True)
    path = s.save(tmp_path / "s.json")
    loaded = LoopSession.load(path)
    assert loaded.to_dict()["tracks"] == s.to_dict()["tracks"]
    assert not loaded.can_undo  # history is not persisted
    assert loaded.revision == s.revision and loaded.add_track().id == "trk_4"
    clone = s.clone()
    clone.clear_track("trk_1")
    assert s.get_track("trk_1").notes  # clones are detached
    with pytest.raises(ValueError):
        LoopSession.from_dict({"format": "something-else"})
    with pytest.raises(ValueError):
        LoopSession.from_dict({**s.to_dict(), "format_version": 99})


def test_session_store_persistence_and_conflicts(tmp_path: Path) -> None:
    store = SessionStore(storage_dir=tmp_path)
    first = store.create(title="One")
    second = store.create(title="Two", bpm=90)
    assert (first.id, second.id) == ("ses_0001", "ses_0002")
    with store.edit(first.id) as s:
        s.add_track(timbre="bass_finger")
    with pytest.raises(RevisionConflict):
        with store.edit(first.id, expected_revision=0):
            pass
    with pytest.raises(ValueError):
        with store.edit(first.id) as s:
            s.add_track(timbre="missing")

    reopened = SessionStore(storage_dir=tmp_path)
    assert [x["id"] for x in reopened.list()] == ["ses_0001", "ses_0002"]
    assert json.loads((tmp_path / "ses_0001.json").read_text())["tracks"][0]["timbre"] == "bass_finger"
    assert reopened.create().id == "ses_0003"  # ids continue after the highest stored id
    assert reopened.timbre_in_use("bass_finger") == ["ses_0001"]
    reopened.delete("ses_0002")
    assert not (tmp_path / "ses_0002.json").exists()
    with pytest.raises(KeyError):
        reopened.get("ses_0002")


def test_marker_events_mark_loop_passes() -> None:
    midi = _demo_session().to_midi(loops=2)
    markers = [ev for ev in midi.tracks[0].events if isinstance(ev, MetaEvent) and ev.meta_type == META_MARKER]
    assert [(m.tick, m.text) for m in markers] == [(0, "Loop 1"), (1920, "Loop 2")]


# -- piano-roll editing (set_notes) --------------------------------------------------------
def test_set_notes_keeps_takes_groups_new_notes_and_is_one_undo_step() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1], [62, 1, 1]])
    s.set_notes(
        t.id,
        [
            {"pitch": 60, "start": 0, "duration": 960, "take_id": "take_1"},  # resized
            {"pitch": 65, "start": 1440, "duration": 240},  # new
            {"pitch": 67, "start": 1920, "duration": 240, "velocity": 70},  # new
        ],
    )
    assert notes_of(s, t.id) == [(60, 0, 960, 100, "take_1"), (65, 1440, 240, 100, "take_2"), (67, 1920, 240, 70, "take_2")]
    assert [(k.id, k.name, k.mode, k.note_count) for k in t.takes] == [("take_1", "Take 1", "overdub", 1), ("take_2", "Edit", "edit", 2)]
    assert s.undo() == "Edit notes"
    assert [n[0] for n in notes_of(s, t.id)] == [60, 62]


def test_set_notes_without_new_notes_creates_no_take_and_empty_list_clears() -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1]])
    assert s.set_notes(t.id, [{"pitch": 61, "start": 0, "duration": 480, "take_id": "take_1"}]) is None
    assert [k.id for k in t.takes] == ["take_1"]
    assert s.set_notes(t.id, []) is None
    assert t.notes == [] and t.takes == []


@pytest.mark.parametrize(
    "notes",
    [
        [{"pitch": 60, "start": 0, "duration": 10, "take_id": "take_99"}],
        [{"pitch": 60, "start": 0, "duration": 10, "take_id": 5}],
        [{"pitch": 60, "start": 0, "duration": 0}],
        "not a list",
    ],
)
def test_set_notes_validation_rolls_back(notes) -> None:
    s = new_session()
    t = s.add_track()
    s.record(t.id, [[60, 0, 1]])
    before = notes_of(s, t.id)
    with pytest.raises(ValueError):
        s.set_notes(t.id, notes)
    assert notes_of(s, t.id) == before and s._undo[-1][0] == "Overdub"


def test_record_still_rejects_take_ids() -> None:
    s = new_session()
    t = s.add_track()
    with pytest.raises(ValueError):
        s.record(t.id, [{"pitch": 60, "start": 0, "duration": 1, "take_id": "take_1"}])


# -- non-destructive quantize (raw timing) -------------------------------------------------
SWING = {"grid": "1/8", "swing": 0.6667, "strength": 1.0}


def raw_of(session: LoopSession, track_id: str) -> list[tuple[int, int, int]]:
    return [(n.pitch, n.raw_start_tick, n.raw_duration_ticks) for n in session.get_track(track_id).notes]


def test_recorded_notes_keep_raw_timing_and_quantize_reads_from_raw() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track()
    s.record(t.id, [[60, 0.03, 0.4], [62, 0.52, 0.4], [64, 1.47, 0.3]], units="beats")
    played = raw_of(s, t.id)
    assert played == [(60, 14, 192), (62, 250, 192), (64, 706, 144)]
    assert all(not n.is_quantized for n in s.get_track(t.id).notes)

    s.quantize_track(t.id, SWING)
    # 1/8 at 2/3 swing: the off-beat eighth lands on tick 320, the others on the beat.
    assert [(p, st) for p, st, *_ in notes_of(s, t.id)] == [(60, 0), (62, 320), (64, 800)]
    assert raw_of(s, t.id) == played, "quantize must not touch the raw timing"
    assert s.to_dict()["tracks"][0]["quantized_count"] == 3

    # Re-quantizing with a straight grid starts from the raw take again (no compounding).
    s.quantize_track(t.id, {"grid": "1/8", "swing": 0.5})
    assert [(p, st) for p, st, *_ in notes_of(s, t.id)] == [(60, 0), (62, 240), (64, 720)]
    assert raw_of(s, t.id) == played

    assert s.restore_timing(t.id) == 3
    assert [(p, st, d) for p, st, d, *_ in notes_of(s, t.id)] == played
    assert s.undo() == "Restore timing"
    assert [(p, st) for p, st, *_ in notes_of(s, t.id)] == [(60, 0), (62, 240), (64, 720)]


def test_quantize_on_record_keeps_played_timing_as_raw() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track()
    # played just before the loop end: quantized onto tick 0, raw stays at the end.
    s.record(t.id, [[60, 3.97, 0.25], [64, 1.1, 0.5]], units="beats", quantize={"grid": "1/4"})
    notes = {n.pitch: n for n in s.get_track(t.id).notes}
    assert (notes[60].start_tick, notes[60].raw_start_tick) == (0, 1906)
    assert (notes[64].start_tick, notes[64].raw_start_tick) == (480, 528)
    s.restore_timing(t.id)
    assert sorted((n.pitch, n.start_tick) for n in s.get_track(t.id).notes) == [(60, 1906), (64, 528)]


def test_set_notes_raw_fields_and_edited_notes_rebase_raw() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track()
    s.record(t.id, [[60, 0.05, 0.5]], units="beats")
    s.quantize_track(t.id, {"grid": "1/4"})
    note = s.get_track(t.id).notes[0]
    assert (note.start_tick, note.raw_start_tick) == (0, 24)
    take = note.take_id
    # Editor save that keeps the note untouched passes its raw timing back.
    s.set_notes(t.id, [{"pitch": 60, "start": 0, "duration": 240, "velocity": 100, "take_id": take, "raw_start": 24, "raw_duration": 240}])
    assert raw_of(s, t.id) == [(60, 24, 240)]
    # A note dragged in the editor arrives without raw fields: its new position becomes its raw timing.
    s.set_notes(t.id, [{"pitch": 60, "start": 960, "duration": 240, "velocity": 100, "take_id": take}])
    assert raw_of(s, t.id) == [(60, 960, 240)]
    assert s.restore_timing(t.id) == 0
    with pytest.raises(ValueError, match="raw_duration"):
        s.set_notes(t.id, [{"pitch": 60, "start": 0, "duration": 10, "raw_duration": 0}])
    with pytest.raises(ValueError, match="unknown field"):
        s.record(t.id, [{"pitch": 60, "start": 0, "duration": 1, "raw_start": 3}])


def test_raw_timing_roundtrips_json_and_legacy_notes_default_to_played() -> None:
    s = new_session(loop_bars=1)
    t = s.add_track()
    s.record(t.id, [[60, 0.05, 0.5]], units="beats", quantize={"grid": "1/4"})
    clone = LoopSession.from_dict(json.loads(json.dumps(s.to_dict())))
    assert raw_of(clone, t.id) == raw_of(s, t.id) == [(60, 24, 240)]
    payload = s.to_dict()
    for n in payload["tracks"][0]["notes"]:
        del n["raw_start_tick"], n["raw_duration_ticks"]  # a v1-era session file
    legacy = LoopSession.from_dict(payload)
    assert raw_of(legacy, t.id) == [(60, 0, 240)]


def test_shrinking_loop_rebases_raw_timing_beyond_the_end() -> None:
    s = new_session(loop_bars=2)
    t = s.add_track()
    s.record(t.id, [[60, 3.97, 0.25]], units="beats", quantize={"grid": "1/4"})  # plays at beat 4, raw 3.97
    s.record(t.id, [[62, 7.9, 0.1]], units="beats", quantize={"grid": "1/4"})  # snaps to the loop end -> tick 0
    s.update_settings(loop_bars=1)
    notes = {n.pitch: n for n in s.get_track(t.id).notes}
    assert 60 not in notes  # started at beat 4 == the new loop end
    assert (notes[62].start_tick, notes[62].raw_start_tick, notes[62].raw_duration_ticks) == (0, 0, 48)
