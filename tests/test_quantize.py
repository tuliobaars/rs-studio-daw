"""Tests for rs_daw.quantize: grid parsing, swing geometry, bar-relative meters, and MIDI quantization."""

from __future__ import annotations

from fractions import Fraction

import pytest

from rs_daw.fixtures import build_blues_shuffle_midi
from rs_daw.midi import (
    META_END_OF_TRACK,
    STATUS_NOTE_OFF,
    STATUS_NOTE_ON,
    ChannelEvent,
    MetaEvent,
    MidiFile,
    MidiNote,
    MidiTrack,
    TempoMap,
    TimeSignature,
    parse_midi_bytes,
    serialize_midi,
)
from rs_daw.quantize import (
    GrooveGrid,
    QuantizeSettings,
    grid_lines,
    parse_grid,
    quantize_midi,
    quantize_notes,
    round_half_up,
    swing_warp_tick,
)

TPB = 480


def _tempo_map(*sigs: tuple[int, int, int]) -> TempoMap:
    """TempoMap at 120 BPM with (tick, numerator, denominator) time signatures."""
    ts = [TimeSignature(tick=t, numerator=n, denominator=d) for t, n, d in sigs] or None
    return TempoMap(TPB, [(0, 500_000)], ts)


def _midi(notes: list[tuple[int, int, int]], channel: int = 0, extra: list | None = None, ts: tuple[int, int] = (4, 4)) -> MidiFile:
    """Build a 2-track SMF from (pitch, start_tick, end_tick) triples at exact ticks."""
    conductor = MidiTrack(
        events=[
            MetaEvent.track_name(0, "Conductor"),
            MetaEvent.set_tempo(0, bpm=120.0),
            MetaEvent.make_time_signature(0, ts[0], ts[1]),
        ],
        name="Conductor",
    )
    events: list = [MetaEvent.track_name(0, "Part")]
    for pitch, start, end in notes:
        events.append(ChannelEvent.note_on(start, channel, pitch, 100))
        events.append(ChannelEvent.note_off(end, channel, pitch, 0))
    events.extend(extra or [])
    return MidiFile(format=1, ticks_per_beat=TPB, tracks=[conductor, MidiTrack(events=events, name="Part")])


def _starts(midi: MidiFile, track_index: int = 1) -> list[tuple[int, int, int]]:
    return [(n.pitch, n.start_tick, n.end_tick) for n in midi.extract_notes(track_index=track_index)]


# -- grid parsing & settings ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("grid", "expected"),
    [("1/1", 1920), ("1/4", 480), ("1/8", 240), ("1/16", 120), ("1/32", 60), ("1/64", 30), ("1/8T", 160), ("1/16t", 80), ("1/4T", 320)],
)
def test_parse_grid_exact_step_ticks(grid: str, expected: int) -> None:
    assert parse_grid(grid, TPB) == Fraction(expected)


def test_parse_grid_keeps_exact_fractions_for_odd_resolutions() -> None:
    assert parse_grid("1/16T", 100) == Fraction(50, 3)  # not representable as an integer tick count


@pytest.mark.parametrize("bad", ["1/3", "quarter", "1/128", "2/4", ""])
def test_parse_grid_rejects_unsupported_values(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_grid(bad, TPB)


def test_parse_grid_rejects_nonpositive_resolution() -> None:
    with pytest.raises(ValueError):
        parse_grid("1/16", 0)


@pytest.mark.parametrize(
    "kwargs",
    [{"swing": 0.49}, {"swing": 0.76}, {"strength": 1.01}, {"strength": -0.1}, {"window": 1.5}, {"grid": "1/5"}],
)
def test_settings_validation(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        QuantizeSettings(**kwargs)


def test_round_half_up_is_not_bankers_rounding() -> None:
    assert [round_half_up(Fraction(n, 2)) for n in (1, 3, 5, -1)] == [1, 2, 3, 0]


# -- grid geometry ---------------------------------------------------------------------------
def test_straight_grid_nearest_line_and_tie_rule() -> None:
    grid = GrooveGrid(_tempo_map(), "1/16", 0.5)
    assert grid.nearest_line(0) == 0
    assert grid.nearest_line(59) == 0
    assert grid.nearest_line(60) == 0  # exact tie resolves to the earlier line
    assert grid.nearest_line(61) == 120
    assert grid.nearest_line(1900) == 1920  # next bar's downbeat is a candidate


def test_triplet_swing_on_eighth_grid() -> None:
    grid = GrooveGrid(_tempo_map(), "1/8", Fraction(2, 3))
    assert grid.swing_offset == 80
    assert grid.lines(0, 1920) == [0, 320, 480, 800, 960, 1280, 1440, 1760]
    assert [int(grid.nearest_line(t)) for t in (150, 200, 250, 400, 401, 479)] == [0, 320, 320, 320, 480, 480]


def test_float_swing_is_normalized_to_exact_ratio() -> None:
    assert GrooveGrid(_tempo_map(), "1/8", 0.6667).swing == Fraction(6667, 10000)
    assert GrooveGrid(_tempo_map(), "1/8", 2 / 3).swing == Fraction(2, 3)


def test_dotted_swing_on_sixteenth_grid() -> None:
    assert grid_lines(_tempo_map(), 0, 480, grid="1/16", swing=0.75) == [0, 180, 240, 420]


def test_swing_pairs_restart_every_bar_in_odd_meter() -> None:
    # 7/8: seven eighths per bar -> pairs (0,1) (2,3) (4,5) and a lone, unswung 7th eighth.
    lines = grid_lines(_tempo_map((0, 7, 8)), 0, 3360, grid="1/8", swing=0.75)
    assert lines == [0, 360, 480, 840, 960, 1320, 1440, 1680, 2040, 2160, 2520, 2640, 3000, 3120]
    # Without bar-relative pairing, tick 1680 (global eighth #7, odd) would have been swung.
    assert 1680 in lines


def test_meter_change_mid_bar_truncates_irregular_bar() -> None:
    grid = GrooveGrid(_tempo_map((0, 4, 4), (2400, 3, 4)), "1/4")
    assert grid.bar_bounds(100) == (0, 1920)
    assert grid.bar_bounds(2000) == (1920, 2400)
    assert grid.bar_bounds(2400) == (2400, 3840)
    assert grid.bar_bounds(4000) == (3840, 5280)
    assert grid.lines(1920, 3900) == [1920, 2400, 2880, 3360, 3840]


def test_swing_warp_fixed_points_and_monotonicity() -> None:
    tmap = _tempo_map()
    grid = GrooveGrid(tmap, "1/8", Fraction(2, 3))
    assert [grid.warp(t) for t in (0, 120, 240, 360, 480, 720, 960)] == [0, 160, 320, 400, 480, 800, 960]
    warped = [grid.warp(t) for t in range(0, 3841, 7)]
    assert warped == sorted(warped)
    assert swing_warp_tick(240, tmap, swing=0.75) == 360
    assert swing_warp_tick(250, tmap, swing=0.5) == 250  # straight swing is the identity


def test_swing_warp_leaves_incomplete_pair_straight() -> None:
    grid = GrooveGrid(_tempo_map((0, 7, 8)), "1/8", 0.75)
    assert grid.warp(1500) == 1500  # inside the lone 7th eighth of a 7/8 bar


# -- note quantization ----------------------------------------------------------------------
def _note(pitch: int, start: int, end: int, tmap: TempoMap) -> MidiNote:
    return MidiNote(pitch, 100, start, end, tmap.tick_to_seconds(start), tmap.tick_to_seconds(end))


def test_quantize_notes_full_strength_and_recomputed_seconds() -> None:
    tmap = _tempo_map()
    notes = [_note(60, 130, 370, tmap), _note(62, 500, 600, tmap), _note(64, 700, 710, tmap)]
    out, report = quantize_notes(notes, tmap, QuantizeSettings(grid="1/16"))
    assert [(n.start_tick, n.end_tick) for n in out] == [(120, 360), (480, 580), (720, 730)]
    assert out[0].start_sec == pytest.approx(0.125)
    assert out[0].end_sec == pytest.approx(0.375)
    assert report.notes_total == 3 and report.notes_captured == 3 and report.notes_moved == 3
    assert report.max_abs_shift_ticks == 20
    assert report.mean_abs_shift_ticks == pytest.approx((10 + 20 + 20) / 3)


def test_quantize_strength_moves_partway() -> None:
    tmap = _tempo_map()
    notes = [_note(60, 130, 200, tmap), _note(62, 500, 600, tmap), _note(64, 701, 800, tmap)]
    out, _ = quantize_notes(notes, tmap, QuantizeSettings(grid="1/16", strength=0.5))
    assert [n.start_tick for n in out] == [125, 490, 711]  # 701 -> 720 is 19 ticks; half rounds up to 10


def test_quantize_window_only_catches_nearby_notes() -> None:
    tmap = _tempo_map()
    notes = [_note(60, 130, 200, tmap), _note(62, 500, 600, tmap)]
    out, report = quantize_notes(notes, tmap, QuantizeSettings(grid="1/16", window=0.1))  # 12-tick catch range
    assert [n.start_tick for n in out] == [120, 500]
    assert report.notes_captured == 1 and report.notes_moved == 1


def test_quantize_ends_snaps_and_enforces_minimum_length() -> None:
    tmap = _tempo_map()
    notes = [_note(60, 130, 350, tmap), _note(62, 965, 975, tmap)]
    out, _ = quantize_notes(notes, tmap, QuantizeSettings(grid="1/16", quantize_ends=True))
    assert [(n.start_tick, n.end_tick) for n in out] == [(120, 360), (960, 1080)]


def test_quantize_to_swung_grid() -> None:
    tmap = _tempo_map()
    notes = [_note(60, t, t + 100, tmap) for t in (0, 250, 470, 700, 1000)]
    out, _ = quantize_notes(notes, tmap, QuantizeSettings(grid="1/8", swing=2 / 3))
    assert [n.start_tick for n in out] == [0, 320, 480, 800, 960]


# -- MIDI file quantization -----------------------------------------------------------------
def test_quantize_midi_preserves_non_note_events_and_roundtrips() -> None:
    extra = [
        ChannelEvent.program_change(0, 0, 27),
        ChannelEvent.control_change(5, 0, 64, 127),
        ChannelEvent.pitch_bend(333, 0, 1200),
        MetaEvent.marker(17, "Verse"),
    ]
    midi = _midi([(60, 13, 230), (64, 247, 470), (67, 489, 700)], extra=extra)
    out, report = quantize_midi(midi, QuantizeSettings(grid="1/8"))
    reparsed = parse_midi_bytes(serialize_midi(out))
    assert _starts(reparsed) == [(60, 0, 217), (64, 240, 463), (67, 480, 691)]

    def non_note(m: MidiFile, track_index: int) -> list:
        return sorted(
            (ev.tick, ev.to_bytes())
            for ev in m.tracks[track_index].events
            if not (isinstance(ev, ChannelEvent) and ev.status in (STATUS_NOTE_ON, STATUS_NOTE_OFF))
            and not (isinstance(ev, MetaEvent) and ev.meta_type == META_END_OF_TRACK)
        )

    assert non_note(reparsed, 1) == non_note(midi, 1)
    assert non_note(reparsed, 0) == non_note(midi, 0)
    assert report.notes_total == 3 and report.notes_moved == 3
    # The input MidiFile must not be mutated.
    assert _starts(midi)[0] == (60, 13, 230)


def test_quantize_midi_preserves_note_off_encoding() -> None:
    midi = _midi([])
    midi.tracks[1].events += [ChannelEvent.note_on(10, 0, 60, 90), ChannelEvent.note_on(200, 0, 60, 0)]
    out, _ = quantize_midi(midi, QuantizeSettings(grid="1/8"))
    offs = [ev for ev in out.tracks[1].events if isinstance(ev, ChannelEvent)]
    assert [(ev.tick, ev.status, ev.data2) for ev in offs] == [(0, STATUS_NOTE_ON, 90), (190, STATUS_NOTE_ON, 0)]


def test_quantize_midi_track_and_channel_selection() -> None:
    midi = _midi([(60, 13, 200)])
    drums = MidiTrack(
        events=[ChannelEvent.note_on(17, 9, 36, 110), ChannelEvent.note_off(100, 9, 36, 0)],
        name="Drums",
    )
    midi.tracks.append(drums)

    skipped, report = quantize_midi(midi, QuantizeSettings(grid="1/8"), exclude_channels=(9,))
    assert _starts(skipped, 1) == [(60, 0, 187)]
    assert _starts(skipped, 2) == [(36, 17, 100)]
    assert report.notes_total == 1

    only_drums, _ = quantize_midi(midi, QuantizeSettings(grid="1/8"), track_indices=[2])
    assert _starts(only_drums, 1) == [(60, 13, 200)]
    assert _starts(only_drums, 2) == [(36, 0, 83)]

    with pytest.raises(IndexError):
        quantize_midi(midi, track_indices=[7])


def test_overlap_resolution_merges_and_truncates() -> None:
    # Two sloppy hits of the same pitch collapse onto tick 0; a third overlaps the next one.
    midi = _midi([(60, 10, 100), (60, 25, 150), (62, 0, 300), (62, 230, 400)])
    midi.tracks[1].events[3] = ChannelEvent.note_on(25, 0, 60, 120)  # louder duplicate (index 0 = track name)
    out, report = quantize_midi(midi, QuantizeSettings(grid="1/8"))
    notes = out.extract_notes(track_index=1)
    assert [(n.pitch, n.start_tick, n.end_tick, n.velocity) for n in notes] == [
        (60, 0, 125, 120),
        (62, 0, 240, 100),
        (62, 240, 410, 100),
    ]
    assert report.notes_merged == 1 and report.notes_truncated == 1

    raw, raw_report = quantize_midi(midi, QuantizeSettings(grid="1/8", resolve_overlaps=False))
    assert len(raw.extract_notes(track_index=1)) == 4
    assert raw_report.notes_merged == 0


def test_dangling_note_on_is_shifted_without_inventing_note_off() -> None:
    midi = _midi([])
    midi.tracks[1].events.append(ChannelEvent.note_on(130, 0, 65, 80))
    out, report = quantize_midi(midi, QuantizeSettings(grid="1/16"))
    chans = [ev for ev in out.tracks[1].events if isinstance(ev, ChannelEvent)]
    assert [(ev.tick, ev.status) for ev in chans] == [(120, STATUS_NOTE_ON)]
    assert report.notes_total == 1


def test_quantize_midi_is_idempotent_and_deterministic() -> None:
    blues = build_blues_shuffle_midi()
    settings = QuantizeSettings(grid="1/16", swing=0.6, strength=1.0)
    once, _ = quantize_midi(blues, settings)
    again, _ = quantize_midi(build_blues_shuffle_midi(), settings)
    assert serialize_midi(once) == serialize_midi(again)

    twice, report = quantize_midi(once, settings)
    assert serialize_midi(twice) == serialize_midi(once)
    assert report.notes_moved == 0


def test_quantized_fixture_notes_all_sit_on_grid_lines() -> None:
    blues = build_blues_shuffle_midi()
    settings = QuantizeSettings(grid="1/8", swing=2 / 3)
    out, report = quantize_midi(blues, settings)
    tmap = out.tempo_map()
    lines = set(grid_lines(tmap, 0, out.duration_ticks() + 1920, grid="1/8", swing=2 / 3))
    starts = {n.start_tick for n in out.extract_notes()}
    assert starts <= lines
    assert report.to_dict()["notes_total"] == len(blues.extract_notes())
