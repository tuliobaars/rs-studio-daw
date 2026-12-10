"""Tests for rs_daw.progression: parsing, spelling, constrained generation, voicing, and MIDI export."""

from __future__ import annotations

from collections import Counter
import json

import pytest

from rs_daw.chart import compile_song_chart, validate_chart_dict
from rs_daw.instruments import SCALES, TUNINGS
from rs_daw.midi import META_TEXT, MetaEvent, parse_midi_bytes, serialize_midi
from rs_daw.progression import (
    CADENCES,
    DIATONIC_MODES,
    PROGRESSION_PRESETS,
    TRANSITION_WEIGHTS,
    bass_line,
    build_progression,
    diatonic_chord_token,
    generate_progression_tokens,
    parse_chord_token,
    parse_key,
    parse_progression,
    progression_chart_tuning_overrides,
    progression_fret_voicings,
    progression_to_midi,
    spell_chord_tone,
    spell_pitch_class,
    voice_lead,
)


def _degrees(key_name: str, mode: str, symbols_or_romans: list[str]) -> list[int]:
    key = parse_key(key_name, mode)
    return [key.scale_pcs.index(parse_chord_token(tok, key)["root_pc"]) for tok in symbols_or_romans]


def _shape_str(shape) -> str:
    frets = {p.string_index: p.fret for p in shape}
    return "".join(str(frets[s]) if s in frets else "x" for s in range(6))


# -- keys & spelling -------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "mode", "tonic", "pc", "expected_mode"),
    [
        ("C", None, "C", 0, "major"),
        ("Am", None, "A", 9, "natural_minor"),
        ("bb", None, "Bb", 10, "major"),
        ("F#m", None, "F#", 6, "natural_minor"),
        ("Am", "dorian", "A", 9, "dorian"),
        ("D", "minor", "D", 2, "natural_minor"),
        ("E", "Aeolian", "E", 4, "natural_minor"),
        ("G", "ionian", "G", 7, "major"),
        ("Eb", "harmonic minor", "Eb", 3, "harmonic_minor"),
    ],
)
def test_parse_key_variants(text: str, mode: str | None, tonic: str, pc: int, expected_mode: str) -> None:
    key = parse_key(text, mode)
    assert (key.tonic, key.tonic_pc, key.mode) == (tonic, pc, expected_mode)


@pytest.mark.parametrize(("text", "mode"), [("H", None), ("C##", None), ("", None), ("C", "bebop")])
def test_parse_key_rejects_invalid(text: str, mode: str | None) -> None:
    with pytest.raises(ValueError):
        parse_key(text, mode)


def test_spelling_is_letter_based() -> None:
    assert spell_pitch_class(1, 1) == "Db"
    assert spell_pitch_class(0, 1) == "C#"
    assert spell_pitch_class(2, 5) == "E#"
    assert spell_pitch_class(0, 11) == "Cb"
    assert build_progression("Eb", progression="I bVII IV bVI").symbols() == ["Eb", "Db", "Ab", "Cb"]
    assert build_progression("F#", progression="I vii° iii").symbols() == ["F#", "E#dim", "A#m"]
    assert build_progression("Gb", progression="I IV V").symbols() == ["Gb", "Cb", "Db"]


def test_voicing_note_names_are_spelled_from_the_chord_root() -> None:
    rows = build_progression("Bb", progression="ii7 V7 Imaj7").to_dict()["chords"]
    assert rows[0]["voicing_notes"] == ["Bb3", "C4", "Eb4", "G4"]
    assert rows[2]["bass_note"] == "Bb2"
    assert spell_chord_tone(56, "B", "dim7") == "Ab3"  # bb7, not G#
    assert spell_chord_tone(60, "E", "aug") == "B#3"  # sounds as C4
    assert spell_chord_tone(59, "Cb", "maj") == "Cb4"  # sounds as B3
    assert spell_chord_tone(65, "C#", "7") == "E#4"


# -- parsing ---------------------------------------------------------------------------------
def test_roman_numerals_in_major_and_minor() -> None:
    pop = build_progression("C", progression="I-V-vi-IV")
    assert pop.symbols() == ["C", "G", "Am", "F"]
    assert pop.romans() == ["I", "V", "vi", "IV"]
    assert [c.function for c in pop.chords] == ["tonic", "dominant", "tonic", "predominant"]

    epic = build_progression("Am", progression="i-bVI-bIII-bVII")
    assert epic.symbols() == ["Am", "F", "C", "G"]
    assert epic.key.mode == "natural_minor"


def test_roman_quality_suffixes() -> None:
    prog = build_progression("C", progression="ii7 V7 Imaj7 viiø7 vii°7 IV6 ii6 V9 Vsus4 V7sus4 Iadd9 III+ I5 IΔ7 viio")
    assert prog.symbols() == [
        "Dm7", "G7", "Cmaj7", "Bm7b5", "Bdim7", "F6", "Dm6", "G9",
        "Gsus4", "G7sus4", "Cadd9", "Eaug", "C5", "Cmaj7", "Bdim",
    ]  # fmt: skip
    assert prog.romans()[:5] == ["ii7", "V7", "Imaj7", "viiø7", "vii°7"]
    by_symbol = {c.symbol: c.pitch_classes for c in prog.chords}
    assert by_symbol["G7"] == (7, 11, 2, 5)
    assert by_symbol["Bm7b5"] == (11, 2, 5, 9)
    assert by_symbol["Bdim7"] == (11, 2, 5, 8)
    assert by_symbol["G9"] == (7, 11, 2, 5, 9)


def test_applied_secondary_chords() -> None:
    prog = build_progression("C", progression="V7/V V7/vi vii°7/V V/bVII IV/IV")
    assert prog.symbols() == ["D7", "E7", "F#dim7", "F", "Bb"]
    assert prog.romans()[0] == "V7/V"
    assert all(c.function == "applied" for c in prog.chords)


def test_chord_symbols_slash_bass_and_roman_analysis() -> None:
    prog = build_progression("C", progression="Am F C G/B Bbmaj7 F#m7b5 Eb E7")
    assert prog.symbols() == ["Am", "F", "C", "G/B", "Bbmaj7", "F#m7b5", "Eb", "E7"]
    assert prog.romans() == ["vi", "IV", "I", "V", "bVIImaj7", "#ivø7", "bIII", "III7"]
    slash = prog.chords[3]
    assert (slash.root, slash.bass, slash.bass_pc) == ("G", "B", 11)
    assert prog.chords[3].bass_pitch % 12 == 11
    assert [c.function for c in prog.chords] == [
        "tonic", "predominant", "tonic", "dominant", "chromatic", "chromatic", "borrowed", "chromatic",
    ]  # fmt: skip


def test_function_follows_diatonic_triad_for_blues_sevenths() -> None:
    blues = build_progression("E", preset="blues_12bar")
    assert [c.function for c in blues.chords[:2]] == ["tonic", "predominant"]
    assert blues.chords[8].function == "dominant"


def test_minor_key_dominant_and_leading_tone_functions() -> None:
    prog = build_progression("Am", progression="i iv V7 vii°7 i")
    assert prog.symbols() == ["Am", "Dm", "E7", "G#dim7", "Am"]
    assert [c.function for c in prog.chords] == ["tonic", "predominant", "dominant", "dominant", "tonic"]


def test_durations_layout_and_to_dict() -> None:
    prog = build_progression("G", progression="I:2 | IV:2 | V:4, I", beats_per_chord=4)
    assert [(c.start_beat, c.duration_beats) for c in prog.chords] == [(0.0, 2.0), (2.0, 2.0), (4.0, 4.0), (8.0, 4.0)]
    assert prog.total_beats == 12.0
    rows = prog.to_dict()["chords"]
    assert [(r["bar"], r["beat_in_bar"]) for r in rows] == [(1, 1.0), (1, 3.0), (2, 1.0), (3, 1.0)]
    json.dumps(prog.to_dict())  # fully JSON-serializable

    waltz = build_progression("C", progression="I IV V I", beats_per_chord=3, time_signature=(3, 4))
    assert [r["bar"] for r in waltz.to_dict()["chords"]] == [1, 2, 3, 4]


@pytest.mark.parametrize("bad", ["I-X-V", "Imaj13", "vi:0", "vi:abc", "   ", "Hm", "C#m9b13", "Vi"])
def test_invalid_progressions_raise(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_progression(bad, parse_key("C"))


def test_build_progression_argument_validation() -> None:
    with pytest.raises(ValueError):
        build_progression(progression="I V", preset="pop")
    with pytest.raises(ValueError):
        build_progression(preset="nope")
    with pytest.raises(ValueError):
        build_progression(progression="I V", repeat=0)
    with pytest.raises(ValueError):
        build_progression(progression="I V", time_signature=(4, 3))


def test_repeat_loops_progression_with_continuous_timeline() -> None:
    prog = build_progression("C", preset="pop", repeat=3)
    assert prog.symbols() == ["C", "G", "Am", "F"] * 3
    assert prog.chords[-1].start_beat == 44.0 and prog.total_beats == 48.0


def test_preset_mode_defaults_and_overrides() -> None:
    assert build_progression("A", preset="andalusian").symbols() == ["Am", "G", "F", "E"]
    assert build_progression("A", preset="andalusian").key.mode == "natural_minor"
    assert build_progression("D", preset="dorian_vamp").symbols() == ["Dm7", "G7"]
    assert build_progression("A", preset="pop", mode="mixolydian").key.mode == "mixolydian"


# -- generation ------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", DIATONIC_MODES)
def test_diatonic_tokens_are_diatonic_in_every_mode(mode: str) -> None:
    key = parse_key("D", mode)
    scale = set(key.scale_pcs)
    for degree in range(7):
        for sevenths in (False, True):
            token = diatonic_chord_token(key, degree, sevenths=sevenths, major_dominant=False)
            parsed = parse_chord_token(token, key)
            assert parsed["root_pc"] == key.scale_pcs[degree], token
            assert set(parsed["pitch_classes"]) <= scale, (mode, degree, token)


def test_major_dominant_raises_leading_tone_in_natural_minor() -> None:
    key = parse_key("Am")
    assert diatonic_chord_token(key, 4) == "V"
    assert diatonic_chord_token(key, 4, sevenths=True) == "V7"
    assert diatonic_chord_token(key, 4, major_dominant=False) == "v"
    assert diatonic_chord_token(parse_key("C", "major"), 6, sevenths=True) == "viiø7"
    assert diatonic_chord_token(parse_key("C", "mixolydian"), 6) == "bVII"
    assert diatonic_chord_token(parse_key("C", "lydian"), 3) == "#iv°"


@pytest.mark.parametrize("cadence", sorted(CADENCES))
def test_generator_honours_start_cadence_and_transition_table(cadence: str) -> None:
    key = parse_key("G")
    for seed in range(40):
        tokens = generate_progression_tokens(key, length=8, seed=seed, cadence=cadence)
        degrees = _degrees("G", "major", tokens)
        assert len(degrees) == 8
        assert degrees[0] == 0
        tail = CADENCES[cadence]
        assert tuple(degrees[len(degrees) - len(tail) :]) == tail
        for a, b in zip(degrees, degrees[1:]):
            assert TRANSITION_WEIGHTS[a].get(b, 0) > 0, (seed, tokens)


def test_generator_is_deterministic_per_seed_and_varies_across_seeds() -> None:
    key = parse_key("E", "dorian")
    runs = [tuple(generate_progression_tokens(key, length=8, seed=s, sevenths=True)) for s in range(30)]
    assert runs == [tuple(generate_progression_tokens(key, length=8, seed=s, sevenths=True)) for s in range(30)]
    assert len(set(runs)) >= 10
    # Golden value pins the sampler (random.Random + integer randrange is stable across Python versions).
    assert generate_progression_tokens(parse_key("C"), length=8, seed=3) == ["I", "V", "vi", "ii", "V", "IV", "V", "I"]


def test_constrained_sampler_matches_exact_path_weights() -> None:
    # length 4 + authentic: I ? V I. Middle chord weights are w(I,x) * w(x,V):
    # ii: 2*5=10, IV: 4*5=20, vi: 3*1=3, iii & V: 0  -> proportions 10:20:3.
    key = parse_key("C")
    counts = Counter(generate_progression_tokens(key, length=4, seed=s)[1] for s in range(3300))
    assert set(counts) == {"ii", "IV", "vi"}
    assert counts["IV"] / 3300 == pytest.approx(20 / 33, abs=0.03)
    assert counts["ii"] / 3300 == pytest.approx(10 / 33, abs=0.03)
    assert counts["vi"] / 3300 == pytest.approx(3 / 33, abs=0.02)


def test_generator_rejects_impossible_constraints() -> None:
    key = parse_key("C")
    with pytest.raises(ValueError):
        generate_progression_tokens(key, length=1, cadence="authentic")
    with pytest.raises(ValueError):
        generate_progression_tokens(key, length=4, cadence="picardy")
    with pytest.raises(ValueError):
        generate_progression_tokens(key, length=0)
    assert generate_progression_tokens(key, length=1, cadence="none") == ["I"]


def test_build_progression_generated_metadata() -> None:
    prog = build_progression("Bb", length=6, seed=11, cadence="plagal", sevenths=True)
    assert prog.source == "generated" and prog.seed == 11
    assert len(prog.chords) == 6
    assert prog.romans()[-2:] == ["IVmaj7", "Imaj7"]
    assert prog.symbols()[-1] == "Bbmaj7"


# -- voice leading ---------------------------------------------------------------------------
def test_keyboard_voice_leading_is_smooth_and_complete() -> None:
    prog = build_progression("C", preset="canon")
    for chord in prog.chords:
        assert len(chord.voicing) == 4
        assert all(48 <= p <= 72 for p in chord.voicing)
        assert set(chord.pitch_classes) <= {p % 12 for p in chord.voicing}
    led = sum(sum(abs(a - b) for a, b in zip(x.voicing, y.voicing)) for x, y in zip(prog.chords, prog.chords[1:]))
    # Baseline: naive root-position block chords (root, 3rd, 5th, octave) starting in the same register.
    naive = []
    for c in prog.chords:
        root = 48 + c.root_pc
        naive.append(tuple(sorted(root + (pc - c.root_pc) % 12 for pc in c.pitch_classes)) + (root + 12,))
    naive_motion = sum(sum(abs(a - b) for a, b in zip(x, y)) for x, y in zip(naive, naive[1:]))
    assert led < naive_motion
    # No individual voice leaps more than a perfect fourth between neighbouring chords.
    assert max(abs(a - b) for x, y in zip(prog.chords, prog.chords[1:]) for a, b in zip(x.voicing, y.voicing)) <= 5


def test_voice_lead_viterbi_matches_brute_force_optimum() -> None:
    from itertools import product

    from rs_daw.progression import _candidate_voicings

    chords = [(0, 4, 7), (7, 11, 2, 5), (9, 0, 4), (5, 9, 0), (7, 11, 2)]
    low, high, voices, span = 48, 72, 3, 24
    cands = [_candidate_voicings(pcs, voices, low, high, span, None, 0, None, None, 10_000, 1) for pcs in chords]
    assert len(list(product(*cands))) > 100_000  # exhaustive search over a non-trivial space

    def path_cost(path) -> int:
        static = sum(c for c, _ in path)
        motion = sum(2 * sum(abs(a - b) for a, b in zip(x[1], y[1])) for x, y in zip(path, path[1:]))
        return static + motion

    best = min(path_cost(path) for path in product(*cands))
    chosen = voice_lead(chords, voices=voices, low=low, high=high, max_span=span, max_candidates=10_000)
    lookup = [{v: c for c, v in per} for per in cands]
    assert path_cost([(lookup[i][v], v) for i, v in enumerate(chosen)]) == best


def test_voice_lead_omits_fifth_first_when_voices_are_scarce() -> None:
    g7 = (7, 11, 2, 5)
    (voicing,) = voice_lead([g7], voices=3, low=48, high=72)
    assert {p % 12 for p in voicing} == {7, 11, 5}
    with pytest.raises(ValueError):
        voice_lead([g7], voices=3, low=60, high=61)
    with pytest.raises(ValueError):
        voice_lead([g7], voices=0)


def test_voice_lead_is_deterministic() -> None:
    chords = [(0, 4, 7), (9, 0, 4), (5, 9, 0), (7, 11, 2, 5)]
    assert voice_lead(chords) == voice_lead(chords)


def test_bass_line_follows_nearest_motion_and_slash_bass() -> None:
    assert bass_line([0, 7, 9, 5]) == [36, 31, 33, 29]
    prog = build_progression("C", progression="C G/B Am Am/G F")
    assert [c.bass_pitch for c in prog.chords] == [36, 35, 33, 31, 29]
    with pytest.raises(ValueError):
        bass_line([1], low=40, high=41)


# -- fretboard voicings ----------------------------------------------------------------------
def test_guitar_voicings_pick_idiomatic_open_shapes() -> None:
    pop = progression_fret_voicings(build_progression("C", preset="pop"), "e_standard")
    assert [_shape_str(s) for s in pop] == ["x3201x", "3200xx", "x0221x", "xx3211"]
    blues = progression_fret_voicings(build_progression("A", preset="blues_12bar"), "e_standard")
    assert {_shape_str(s) for s in blues} == {"x0202x", "xx0212", "0201xx"}  # A7, D7, E7 cowboy shapes
    minor = progression_fret_voicings(build_progression("Am", preset="andalusian"), "e_standard")
    assert [_shape_str(s) for s in minor] == ["x0221x", "3200xx", "1332xx", "0221xx"]


@pytest.mark.parametrize("tuning_id", ["e_standard", "drop_d", "open_g", "dadgad", "eb_standard"])
@pytest.mark.parametrize("preset", ["pop", "jazz_ii_v_i", "epic_minor", "applied_dominants", "mixolydian_rock"])
def test_guitar_voicings_are_playable_and_faithful(tuning_id: str, preset: str) -> None:
    tuning = TUNINGS[tuning_id]
    prog = build_progression("E", preset=preset)
    shapes = progression_fret_voicings(prog, tuning)
    assert len(shapes) == len(prog.chords)
    for chord, shape in zip(prog.chords, shapes):
        assert len(shape) == 4
        assert len({p.string_index for p in shape}) == 4
        for pos in shape:
            assert 0 <= pos.fret <= tuning.max_fret
            assert tuning.open_pitches[pos.string_index] + pos.fret == pos.pitch
            assert pos.pitch % 12 in chord.pitch_classes
        fretted = [p.fret for p in shape if p.fret > 0]
        assert (max(fretted) - min(fretted) if fretted else 0) <= 4
        assert min(p.pitch for p in shape) % 12 == chord.bass_pc


def test_bass_tuning_voicings_are_single_root_notes() -> None:
    prog = build_progression("C", progression="C G/B Am F")
    shapes = progression_fret_voicings(prog, "bass_4_standard")
    assert [[p.pitch % 12 for p in s] for s in shapes] == [[0], [11], [9], [5]]


def test_fret_voicings_reject_too_many_voices() -> None:
    with pytest.raises(ValueError):
        progression_fret_voicings(build_progression("C", preset="pop"), "e_standard", voices=7)


# -- MIDI export & chart integration ---------------------------------------------------------
def test_progression_to_midi_block_layout_and_chord_text_events() -> None:
    prog = build_progression("G", preset="pop")
    midi = progression_to_midi(prog, bpm=90, pattern="block", instrument="guitar")
    reparsed = parse_midi_bytes(serialize_midi(midi))
    assert [t.resolved_name(i) for i, t in enumerate(reparsed.tracks)] == ["G Major Progression", "Chords - E Standard", "Bass"]
    assert reparsed.tempo_map().initial_bpm() == pytest.approx(90.0, rel=1e-4)
    texts = [(e.tick, e.text) for e in reparsed.tracks[0].events if isinstance(e, MetaEvent) and e.meta_type == META_TEXT]
    assert texts == [(0, "G"), (1920, "D"), (3840, "Em"), (5760, "C")]
    chords = reparsed.extract_notes(track_index=1)
    assert len(chords) == 16 and {n.start_tick for n in chords} == {0, 1920, 3840, 5760}
    assert all(n.duration_ticks == 1890 for n in chords)
    bass = reparsed.extract_notes(track_index=2)
    assert [n.pitch for n in bass] == [c.bass_pitch for c in prog.chords]
    assert reparsed.markers() == []  # chord names must not become highway sections


def test_progression_strum_compiles_to_highway_chords() -> None:
    prog = build_progression("G", preset="pop", repeat=2)
    midi = progression_to_midi(prog, bpm=60, pattern="strum", instrument="guitar", tuning="drop_d")
    chart = compile_song_chart(
        midi, "prog", "Prog", tuning_overrides=progression_chart_tuning_overrides("guitar", "drop_d")
    )
    assert validate_chart_dict(chart.to_dict()) == []
    guitar, bass = chart.arrangements
    assert guitar.tuning.id == "drop_d" and bass.tuning.id == "bass_4_standard"
    # Staggered strums must still group into single highway chords even at slow tempi.
    assert guitar.chord_symbols == ("G", "D", "Em", "C")
    assert len({n.chord_id for n in guitar.notes}) == 8 * 4


def test_progression_swing_moves_only_offbeats() -> None:
    prog = build_progression("C", preset="pop")
    straight = progression_to_midi(prog, pattern="arpeggio", swing=0.5)
    swung = progression_to_midi(prog, pattern="arpeggio", swing=2 / 3)
    assert [n.start_tick for n in straight.extract_notes(track_index=1)][:4] == [0, 240, 480, 720]
    assert [n.start_tick for n in swung.extract_notes(track_index=1)][:4] == [0, 320, 480, 800]
    assert [n.start_tick for n in swung.extract_notes(track_index=2)] == [n.start_tick for n in straight.extract_notes(track_index=2)]


def test_keys_instrument_uses_keyboard_voicing_and_is_backing_only() -> None:
    prog = build_progression("C", preset="jazz_ii_v_i")
    midi = progression_to_midi(prog, pattern="block", instrument="keys", include_bass=False)
    assert len(midi.tracks) == 2
    pitches = sorted(n.pitch for n in midi.extract_notes(track_index=1) if n.start_tick == 0)
    assert pitches == sorted(prog.chords[0].voicing)
    chart = compile_song_chart(midi, "keys", "Keys", tuning_overrides=progression_chart_tuning_overrides("keys", include_bass=False))
    assert chart.arrangements == () and len(chart.backing_events) == 16


def test_progression_to_midi_is_byte_deterministic_and_validates_args() -> None:
    a = progression_to_midi(build_progression("D", seed=5), pattern="strum", swing=0.6)
    b = progression_to_midi(build_progression("D", seed=5), pattern="strum", swing=0.6)
    assert serialize_midi(a) == serialize_midi(b)
    prog = build_progression("C", preset="pop")
    for kwargs in ({"pattern": "polka"}, {"instrument": "sitar"}, {"velocity": 0}, {"swing": 0.9}):
        with pytest.raises(ValueError):
            progression_to_midi(prog, **kwargs)


@pytest.mark.parametrize("preset", sorted(PROGRESSION_PRESETS))
def test_every_preset_builds_voices_and_renders(preset: str) -> None:
    for key in ("C", "F#", "Bb"):
        prog = build_progression(key, preset=preset)
        assert len(prog.chords) == len(PROGRESSION_PRESETS[preset].progression.split("-"))
        midi = progression_to_midi(prog, pattern="strum")
        assert midi.extract_notes(track_index=1)
    assert set(SCALES) >= set(DIATONIC_MODES)
