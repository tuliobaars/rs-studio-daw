"""Tests for rs_daw.instruments: tunings, fretboard solver, chords/scales, GM catalog, difficulty."""

from __future__ import annotations

import pytest

from rs_daw.instruments import (
    FretPosition,
    INSTRUMENT_PROFILES,
    TUNINGS,
    assess_difficulty,
    build_chord_pitches,
    build_scale_pitches,
    chord_box_voicing,
    detect_chord_name,
    freq_to_midi,
    get_instrument_profile,
    get_tuning,
    lookup_gm_program,
    midi_to_freq,
    midi_to_note_name,
    note_name_to_midi,
    solve_chord_voicing,
    solve_fretboard_sequence,
    solve_single_note,
)


def test_midi_note_name_and_frequency_math() -> None:
    assert midi_to_note_name(69) == "A4"
    assert midi_to_note_name(60) == "C4"
    assert midi_to_note_name(40) == "E2"
    assert note_name_to_midi("A4") == 69
    assert note_name_to_midi("Eb3") == 51
    assert note_name_to_midi("F#2") == 42

    assert midi_to_freq(69) == pytest.approx(440.0)
    assert midi_to_freq(57) == pytest.approx(220.0)
    assert freq_to_midi(440.0) == pytest.approx(69.0)
    assert freq_to_midi(midi_to_freq(52)) == pytest.approx(52.0)

    with pytest.raises(ValueError):
        note_name_to_midi("H9")
    with pytest.raises(ValueError):
        midi_to_note_name(128)
    with pytest.raises(ValueError):
        freq_to_midi(0.0)


def test_required_tunings_present_and_accurate() -> None:
    for tid in ("e_standard", "drop_d", "eb_standard", "open_g", "bass_4_standard"):
        tuning = get_tuning(tid)
        assert tuning.id == tid
        assert len(tuning.lane_colors()) == tuning.string_count

    e_std = get_tuning("e_standard")
    assert e_std.string_names() == ["E2", "A2", "D3", "G3", "B3", "E4"]
    assert e_std.pitch_at(0, 5) == 45  # 5th fret low E == open A
    assert e_std.pitch_at(1, 0) == 45

    drop_d = get_tuning("drop_d")
    assert drop_d.open_pitches[0] == 38  # D2
    assert drop_d.open_pitches[1:] == e_std.open_pitches[1:]

    bass4 = get_tuning("bass_4_standard")
    assert bass4.string_count == 4
    assert bass4.string_names() == ["E1", "A1", "D2", "G2"]

    assert len(TUNINGS) >= 5
    with pytest.raises(KeyError):
        get_tuning("nonexistent_tuning")


def test_candidate_positions_and_single_note_solver() -> None:
    e_std = get_tuning("e_standard")
    cands = e_std.candidate_positions(52)  # E3: (0,12), (1,7), (2,2)
    assert {(c.string_index, c.fret) for c in cands} == {(0, 12), (1, 7), (2, 2)}

    near_nut = solve_single_note(52, e_std, anchor_fret=2.0)
    assert (near_nut.string_index, near_nut.fret) == (2, 2)

    near_mid = solve_single_note(52, e_std, anchor_fret=7.0)
    assert (near_mid.string_index, near_mid.fret) == (1, 7)

    # Pitch out of low range folds safely into playable range
    low_note = solve_single_note(28, e_std)
    assert low_note.pitch == 40
    assert (low_note.string_index, low_note.fret) == (0, 0)


def test_drop_d_one_finger_power_chord_voicing() -> None:
    drop_d = get_tuning("drop_d")
    # G5 in Drop D (G2=43, D3=50, G3=55) -> frets (5, 5, 5) on lowest 3 strings
    voicing = solve_chord_voicing([43, 50, 55], drop_d, anchor_fret=5.0)
    assert len(voicing) == 3
    assert [(p.string_index, p.fret) for p in voicing] == [(0, 5), (1, 5), (2, 5)]
    assert detect_chord_name([p.pitch for p in voicing]) == "G5"


def test_fretboard_dp_sequence_minimizes_hand_jumps() -> None:
    e_std = get_tuning("e_standard")
    # Ascending A minor pentatonic starting at 5th fret A2 (45..69)
    scale = build_scale_pitches("A", "minor_pentatonic", octave=2, octaves=2)
    groups = [[p] for p in scale]
    solved = solve_fretboard_sequence(groups, e_std)
    assert len(solved) == len(scale)

    frets = [grp[0].fret for grp in solved]
    # Every note should verify back to its exact MIDI pitch
    for target_pitch, grp in zip(scale, solved):
        pos = grp[0]
        assert e_std.pitch_at(pos.string_index, pos.fret) == target_pitch
    # Adjacent transitions should stay smooth without wild neck leaps
    max_step = max(abs(b - a) for a, b in zip(frets, frets[1:]))
    assert max_step <= 6


def test_chord_and_scale_helpers_and_detection() -> None:
    c_maj = build_chord_pitches("C", "maj", octave=3)
    assert c_maj == [48, 52, 55]
    assert detect_chord_name(c_maj) == "C"

    a_min = build_chord_pitches("A", "min", octave=2)
    assert detect_chord_name(a_min) == "Am"

    e_pow = build_chord_pitches("E", "5", octave=2)
    assert detect_chord_name(e_pow) == "E5"

    voicing = chord_box_voicing("E", "min", get_tuning("e_standard"), octave=2)
    assert len(voicing) == 3
    assert len({p.string_index for p in voicing}) == 3


def test_gm_catalog_and_instrument_profiles() -> None:
    assert lookup_gm_program(27) == ("Electric Guitar (Clean)", "guitar")
    assert lookup_gm_program(33) == ("Electric Bass (Finger)", "bass")
    assert lookup_gm_program(0)[1] == "keyboard"
    assert lookup_gm_program(92)[1] == "keyboard"

    prof = get_instrument_profile("electric_guitar_overdrive")
    assert prof.family == "guitar"
    assert prof.default_tuning_id == "drop_d"
    assert len(INSTRUMENT_PROFILES) >= 6


def test_difficulty_heuristics_distinguish_easy_vs_hard() -> None:
    easy_events = [
        (i * 1.0, [FretPosition(0, 0, 40)])
        for i in range(8)
    ]
    hard_events = [
        (
            i * 0.14,
            [
                FretPosition(0, (i * 5) % 15 + 2, 42),
                FretPosition(3, (i * 5) % 15 + 4, 59),
            ],
        )
        for i in range(40)
    ]
    easy_rep = assess_difficulty(easy_events, duration_sec=8.0)
    hard_rep = assess_difficulty(hard_events, duration_sec=5.6)

    assert easy_rep.tier == "Beginner"
    assert hard_rep.score > easy_rep.score + 35.0
    assert hard_rep.tier in ("Advanced", "Master")
    assert assess_difficulty([]).score == 0.0
