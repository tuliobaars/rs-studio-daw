"""Chord-progression engine: parser, seeded generator, voice leader, and MIDI/fretboard export.

Notation
--------
Progressions are written as tokens separated by whitespace, ``-``, ``,``, ``|`` or ``>``.

* **Roman numerals** (``I-V-vi-IV``, ``ii7-V7-Imaj7``, ``i-bVI-bIII-bVII``). Case selects the
  triad quality (upper = major, lower = minor). Degrees are measured against the *major
  scale of the tonic* (the chromatic "Berklee" convention), so accidentals are explicit and
  unambiguous in every mode: A minor's ``i-bVI-bIII-bVII`` is ``Am F C G``.
  Suffixes: ``7 maj7 M7 Δ7 6 9 5 sus2 sus4 7sus4 add9 ° o dim °7 dim7 ø ø7 m7b5 + aug``.
* **Applied (secondary) chords** — ``V7/V``, ``vii°7/ii``: the numeral is read in the major
  key of the target degree.
* **Chord symbols** (``Am F C G/B``, ``Bbmaj7``, ``F#m7b5``) — any token starting with an
  upper-case letter ``A``–``G``. Slash bass notes are supported on symbols.
* **Durations** — append ``:beats`` to any token (``ii7:2 V7:2 Imaj7:4``); otherwise the
  ``beats_per_chord`` default applies.

Generation
----------
``generate_progression_tokens`` walks a first-order functional-harmony Markov chain over
the seven diatonic degrees of the chosen mode. Start (tonic) and cadence constraints are
satisfied *exactly* by backward message passing over integer weights, followed by forward
sampling with ``random.Random(seed).randrange`` — fully deterministic for a given seed.

Voicing
-------
``voice_lead`` runs a Viterbi search over candidate voicings per chord, minimizing total
semitone motion plus doubling/omission/register penalties (integer costs, deterministic
tie-breaking). The guitar variant restricts candidates to fret-playable shapes verified by
``solve_chord_voicing`` and prefers the chord's bass note on the lowest string.
"""

from __future__ import annotations

import itertools
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction

from rs_daw.instruments import (
    CHORD_INTERVALS,
    NOTE_NAMES_SHARP,
    SCALES,
    FretPosition,
    Tuning,
    get_tuning,
    solve_chord_voicing,
    solve_fretboard_sequence,
)
from rs_daw.midi import (
    META_TEXT,
    MetaEvent,
    MidiBuilder,
    MidiFile,
    TempoMap,
    TimeSignature,
    bpm_to_tempo_us,
)
from rs_daw.quantize import GrooveGrid, round_half_up

LETTERS = "CDEFGAB"
NATURAL_PCS = (0, 2, 4, 5, 7, 9, 11)
MAJOR_STEPS = SCALES["major"]
ROMAN_NUMERALS = ("I", "II", "III", "IV", "V", "VI", "VII")

DIATONIC_MODES = (
    "major",
    "dorian",
    "phrygian",
    "lydian",
    "mixolydian",
    "natural_minor",
    "locrian",
    "harmonic_minor",
)
MODE_ALIASES = {"ionian": "major", "minor": "natural_minor", "aeolian": "natural_minor"}
MINOR_LIKE_MODES = frozenset({"natural_minor", "harmonic_minor", "dorian", "phrygian"})

FUNCTION_BY_DEGREE = ("tonic", "predominant", "tonic", "predominant", "dominant", "tonic", "dominant")
MINOR_QUALITIES = frozenset({"min", "min7", "min6", "dim", "dim7", "m7b5"})

# quality -> chord-symbol suffix
SYMBOL_SUFFIX: dict[str, str] = {
    "maj": "",
    "min": "m",
    "5": "5",
    "7": "7",
    "maj7": "maj7",
    "min7": "m7",
    "sus2": "sus2",
    "sus4": "sus4",
    "dim": "dim",
    "aug": "aug",
    "add9": "add9",
    "m7b5": "m7b5",
    "dim7": "dim7",
    "6": "6",
    "min6": "m6",
    "9": "9",
    "7sus4": "7sus4",
}

# quality -> canonical roman-numeral suffix (case of the numeral carries major/minor)
ROMAN_SUFFIX: dict[str, str] = {
    "maj": "",
    "min": "",
    "5": "5",
    "7": "7",
    "maj7": "maj7",
    "min7": "7",
    "sus2": "sus2",
    "sus4": "sus4",
    "dim": "°",
    "aug": "+",
    "add9": "add9",
    "m7b5": "ø7",
    "dim7": "°7",
    "6": "6",
    "min6": "6",
    "9": "9",
    "7sus4": "7sus4",
}

_CASE_FREE_SUFFIX = {
    "5": "5",
    "sus2": "sus2",
    "sus4": "sus4",
    "sus": "sus4",
    "7sus4": "7sus4",
    "°": "dim",
    "o": "dim",
    "dim": "dim",
    "°7": "dim7",
    "o7": "dim7",
    "dim7": "dim7",
    "ø": "m7b5",
    "ø7": "m7b5",
    "m7b5": "m7b5",
    "h7": "m7b5",
}
ROMAN_UPPER_SUFFIX = {
    **_CASE_FREE_SUFFIX,
    "": "maj",
    "7": "7",
    "maj7": "maj7",
    "M7": "maj7",
    "Δ": "maj7",
    "Δ7": "maj7",
    "6": "6",
    "9": "9",
    "add9": "add9",
    "+": "aug",
    "aug": "aug",
}
ROMAN_LOWER_SUFFIX = {**_CASE_FREE_SUFFIX, "": "min", "7": "min7", "6": "min6"}

SYMBOL_SUFFIX_PARSE = {
    **_CASE_FREE_SUFFIX,
    "": "maj",
    "M": "maj",
    "maj": "maj",
    "m": "min",
    "min": "min",
    "7": "7",
    "maj7": "maj7",
    "M7": "maj7",
    "Δ": "maj7",
    "Δ7": "maj7",
    "m7": "min7",
    "min7": "min7",
    "+": "aug",
    "aug": "aug",
    "add9": "add9",
    "6": "6",
    "m6": "min6",
    "9": "9",
}

TOKEN_SPLIT_RE = re.compile(r"[\s,|>\u2192\u2013\u2014-]+")
ROMAN_RE = re.compile(r"^(?P<acc>[b#\u266d\u266f]*)(?P<num>VII|VI|V|IV|III|II|I|vii|vi|v|iv|iii|ii|i)(?P<suffix>.*)$")
SYMBOL_RE = re.compile(r"^(?P<letter>[A-G])(?P<acc>[b#\u266d\u266f]?)(?P<suffix>.*)$")
NOTE_RE = re.compile(r"^(?P<letter>[A-Ga-g])(?P<acc>[b#\u266d\u266f]?)$")
KEY_RE = re.compile(r"^(?P<letter>[A-Ga-g])(?P<acc>[b#\u266d\u266f]?)(?P<minor>m|min|minor)?$")

# First-order functional-harmony transition weights over 0-based diatonic degrees.
# No self-loops, so generated progressions never repeat a chord back-to-back.
TRANSITION_WEIGHTS: dict[int, dict[int, int]] = {
    0: {1: 2, 2: 1, 3: 4, 4: 4, 5: 3},  # I   -> ii iii IV V vi
    1: {3: 1, 4: 5, 6: 2},  # ii  -> IV V vii°
    2: {1: 1, 3: 2, 5: 4},  # iii -> ii IV vi
    3: {0: 2, 1: 2, 4: 5, 6: 1},  # IV  -> I ii V vii°
    4: {0: 6, 3: 1, 5: 2},  # V   -> I IV vi
    5: {1: 4, 2: 1, 3: 4, 4: 1},  # vi  -> ii iii IV V
    6: {0: 5, 2: 1, 5: 1},  # vii -> I iii vi
}

CADENCES: dict[str, tuple[int, ...]] = {
    "authentic": (4, 0),
    "plagal": (3, 0),
    "half": (4,),
    "deceptive": (4, 5),
    "none": (),
}


@dataclass(frozen=True)
class ProgressionPreset:
    id: str
    progression: str
    mode: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "progression": self.progression, "mode": self.mode, "description": self.description}


PROGRESSION_PRESETS: dict[str, ProgressionPreset] = {
    p.id: p
    for p in (
        ProgressionPreset("pop", "I-V-vi-IV", "major", "The ubiquitous four-chord pop loop."),
        ProgressionPreset("doo_wop", "I-vi-IV-V", "major", "1950s doo-wop / 'Stand By Me' changes."),
        ProgressionPreset("canon", "I-V-vi-iii-IV-I-IV-V", "major", "Pachelbel's Canon ground bass."),
        ProgressionPreset("jazz_ii_v_i", "ii7-V7-Imaj7-Imaj7", "major", "The essential jazz ii-V-I cadence."),
        ProgressionPreset("circle", "vi7-ii7-V7-Imaj7", "major", "Circle-of-fifths turnaround."),
        ProgressionPreset("royal_road", "IVmaj7-V7-iii7-vi", "major", "J-pop 'royal road' progression."),
        ProgressionPreset(
            "blues_12bar",
            "I7-IV7-I7-I7-IV7-IV7-I7-I7-V7-IV7-I7-V7",
            "major",
            "Quick-change 12-bar blues with a V7 turnaround.",
        ),
        ProgressionPreset("andalusian", "i-bVII-bVI-V", "natural_minor", "Flamenco Andalusian cadence."),
        ProgressionPreset("epic_minor", "i-bVI-bIII-bVII", "natural_minor", "Cinematic minor loop."),
        ProgressionPreset("mixolydian_rock", "I-bVII-IV-I", "mixolydian", "Classic-rock bVII double plagal."),
        ProgressionPreset("dorian_vamp", "i7-IV7", "dorian", "Two-chord Dorian funk vamp."),
        ProgressionPreset(
            "applied_dominants",
            "I-V7/vi-vi-V7/V-V7-I",
            "major",
            "Tonicizations via secondary dominants.",
        ),
    )
}


# ----------------------------------------------------------------------------------------
# Keys and spelling
# ----------------------------------------------------------------------------------------
def _accidental_value(acc: str) -> int:
    return sum(1 if ch in "#\u266f" else -1 for ch in acc)


def spell_pitch_class(letter_index: int, pc: int) -> str:
    """Spell pitch class ``pc`` on a given letter (0=C .. 6=B), e.g. (1, 1) -> 'Db'."""
    letter = LETTERS[letter_index % 7]
    diff = (pc - NATURAL_PCS[letter_index % 7] + 6) % 12 - 6
    if diff == 0:
        return letter
    if 1 <= diff <= 2:
        return letter + "#" * diff
    if -2 <= diff <= -1:
        return letter + "b" * (-diff)
    return NOTE_NAMES_SHARP[pc % 12]


def normalize_mode(mode: str) -> str:
    key = mode.strip().lower().replace(" ", "_").replace("-", "_")
    key = MODE_ALIASES.get(key, key)
    if key not in DIATONIC_MODES:
        available = ", ".join(DIATONIC_MODES)
        raise ValueError(f"Unknown mode {mode!r}. Available: {available} (+ aliases {sorted(MODE_ALIASES)})")
    return key


@dataclass(frozen=True)
class Key:
    """A tonic (letter + pitch class) and a seven-note diatonic mode."""

    letter_index: int
    tonic_pc: int
    mode: str = "major"

    @property
    def tonic(self) -> str:
        return spell_pitch_class(self.letter_index, self.tonic_pc)

    @property
    def scale_pcs(self) -> tuple[int, ...]:
        return tuple((self.tonic_pc + step) % 12 for step in SCALES[self.mode])

    @property
    def name(self) -> str:
        return f"{self.tonic} {self.mode.replace('_', ' ')}"

    def to_dict(self) -> dict[str, object]:
        return {"tonic": self.tonic, "tonic_pc": self.tonic_pc, "mode": self.mode, "name": self.name}


def parse_key(key: str, mode: str | None = None, default_mode: str = "major") -> Key:
    """Parse 'C', 'F#', 'Bb', 'Am', 'c#m' (+ optional explicit mode, which wins)."""
    match = KEY_RE.match(key.strip())
    if not match:
        raise ValueError(f"Invalid key {key!r}; expected e.g. 'C', 'F#', 'Bb', 'Am'")
    letter_index = LETTERS.index(match.group("letter").upper())
    pc = (NATURAL_PCS[letter_index] + _accidental_value(match.group("acc"))) % 12
    if mode is not None:
        resolved = normalize_mode(mode)
    elif match.group("minor"):
        resolved = "natural_minor"
    else:
        resolved = normalize_mode(default_mode)
    return Key(letter_index=letter_index, tonic_pc=pc, mode=resolved)


def _parse_note(name: str) -> tuple[int, int]:
    match = NOTE_RE.match(name.strip())
    if not match:
        raise ValueError(f"Invalid note name {name!r}")
    letter_index = LETTERS.index(match.group("letter").upper())
    return letter_index, (NATURAL_PCS[letter_index] + _accidental_value(match.group("acc"))) % 12


# ----------------------------------------------------------------------------------------
# Chord model
# ----------------------------------------------------------------------------------------
def chord_pitch_classes(root_pc: int, quality: str) -> tuple[int, ...]:
    """Chord tones as pitch classes in chord-tone order (root, 3rd, 5th, 7th, ...)."""
    if quality not in CHORD_INTERVALS:
        raise KeyError(f"Unknown chord quality {quality!r}")
    out: list[int] = []
    for interval in CHORD_INTERVALS[quality]:
        pc = (root_pc + interval) % 12
        if pc not in out:
            out.append(pc)
    return tuple(out)


# semitones above the root -> letter steps above the root letter (3rds, 5ths, 7ths, 9ths ...)
_INTERVAL_LETTER_STEPS = {0: 0, 1: 1, 2: 1, 3: 2, 4: 2, 5: 3, 6: 4, 7: 4, 8: 4, 9: 5, 10: 6, 11: 6}


def spell_chord_tone(pitch: int, root: str, quality: str) -> str:
    """Scientific pitch name spelled relative to the chord root (e.g. Bb3 in Cm7, Ab3 in Bdim7)."""
    root_letter, root_pc = _parse_note(root)
    interval = (pitch - root_pc) % 12
    steps = _INTERVAL_LETTER_STEPS[interval]
    if quality == "dim7" and interval == 9:
        steps = 6  # diminished seventh is spelled as a 7th (bb7), not a 6th
    name = spell_pitch_class(root_letter + steps, pitch % 12)
    # Octave follows the written letter, so B#3 sounds as C4 and Cb4 sounds as B3.
    octave = (pitch - _accidental_value(name[1:])) // 12 - 1
    return f"{name}{octave}"


def render_roman(degree_index: int, accidental: int, quality: str) -> str:
    """Canonical roman numeral, e.g. (6, -1, 'maj') -> 'bVII', (6, 0, 'm7b5') -> 'viiø7'."""
    numeral = ROMAN_NUMERALS[degree_index]
    if quality in MINOR_QUALITIES:
        numeral = numeral.lower()
    prefix = ("#" * accidental) if accidental > 0 else ("b" * -accidental)
    return f"{prefix}{numeral}{ROMAN_SUFFIX[quality]}"


@dataclass(frozen=True)
class ProgressionChord:
    """One chord slot on the progression timeline."""

    index: int
    token: str
    roman: str
    symbol: str
    root: str
    root_pc: int
    quality: str
    bass: str
    bass_pc: int
    function: str
    start_beat: float
    duration_beats: float
    pitch_classes: tuple[int, ...]
    voicing: tuple[int, ...] = ()
    bass_pitch: int | None = None

    @property
    def end_beat(self) -> float:
        return self.start_beat + self.duration_beats

    def to_dict(self, beats_per_bar: float = 4.0) -> dict[str, object]:
        bar_index = int(self.start_beat // beats_per_bar)
        return {
            "index": self.index,
            "token": self.token,
            "roman": self.roman,
            "symbol": self.symbol,
            "root": self.root,
            "quality": self.quality,
            "bass": self.bass,
            "function": self.function,
            "start_beat": self.start_beat,
            "duration_beats": self.duration_beats,
            "bar": bar_index + 1,
            "beat_in_bar": round(self.start_beat - bar_index * beats_per_bar + 1, 6),
            "pitch_classes": list(self.pitch_classes),
            "voicing": list(self.voicing),
            "voicing_notes": [spell_chord_tone(p, self.root, self.quality) for p in self.voicing],
            "bass_pitch": self.bass_pitch,
            "bass_note": spell_chord_tone(self.bass_pitch, self.bass, "maj") if self.bass_pitch is not None else None,
        }


@dataclass(frozen=True)
class ChordProgression:
    """A key, a meter, and a voiced sequence of chords."""

    key: Key
    chords: tuple[ProgressionChord, ...]
    time_signature: tuple[int, int] = (4, 4)
    source: str = "custom"
    seed: int | None = None

    @property
    def beats_per_bar(self) -> float:
        num, den = self.time_signature
        return num * 4.0 / den

    @property
    def total_beats(self) -> float:
        return max((c.end_beat for c in self.chords), default=0.0)

    def symbols(self) -> list[str]:
        return [c.symbol for c in self.chords]

    def romans(self) -> list[str]:
        return [c.roman for c in self.chords]

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key.to_dict(),
            "time_signature": list(self.time_signature),
            "beats_per_bar": self.beats_per_bar,
            "total_beats": self.total_beats,
            "source": self.source,
            "seed": self.seed,
            "symbols": self.symbols(),
            "romans": self.romans(),
            "chords": [c.to_dict(self.beats_per_bar) for c in self.chords],
        }


# ----------------------------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------------------------
def _classify_function(key: Key, root_pc: int, pcs: Sequence[int], quality: str, applied: bool) -> str:
    if applied:
        return "applied"
    scale = key.scale_pcs
    pcs_set = set(pcs)
    # A diatonic root + diatonic triad keeps its degree function even with a chromatic 7th
    # (e.g. blues I7 / IV7); added tones beyond the triad do not change harmonic function.
    if root_pc in scale and set(pcs[:3]) <= set(scale):
        return FUNCTION_BY_DEGREE[scale.index(root_pc)]
    rel = (root_pc - key.tonic_pc) % 12
    if key.mode in MINOR_LIKE_MODES:
        if rel == 7 and quality in ("maj", "7", "9", "7sus4", "sus4"):
            return "dominant"  # harmonic-minor V / V7
        if rel == 11 and quality in ("dim", "dim7", "m7b5"):
            return "dominant"  # leading-tone diminished
    parallel_major = {(key.tonic_pc + s) % 12 for s in SCALES["major"]}
    parallel_minor = {(key.tonic_pc + s) % 12 for s in SCALES["natural_minor"]}
    if pcs_set <= parallel_major or pcs_set <= parallel_minor:
        return "borrowed"
    return "chromatic"


def _roman_root(head: str, local_letter: int, local_pc: int, token: str) -> tuple[re.Match[str], int, int, int, int]:
    match = ROMAN_RE.match(head)
    if not match:
        raise ValueError(f"Cannot parse chord token {token!r}")
    acc = _accidental_value(match.group("acc"))
    degree = ROMAN_NUMERALS.index(match.group("num").upper())
    letter = local_letter + degree
    pc = (local_pc + MAJOR_STEPS[degree] + acc) % 12
    return match, degree, acc, letter, pc


def parse_chord_token(token: str, key: Key) -> dict[str, object]:
    """Parse one chord token (without duration) relative to ``key``."""
    raw = token.strip()
    if not raw:
        raise ValueError("Empty chord token")

    if SYMBOL_RE.match(raw):
        head, _, slash = raw.partition("/")
        match = SYMBOL_RE.match(head)
        assert match is not None
        suffix = match.group("suffix")
        if suffix not in SYMBOL_SUFFIX_PARSE:
            raise ValueError(f"Unknown chord-symbol quality {suffix!r} in token {token!r}")
        quality = SYMBOL_SUFFIX_PARSE[suffix]
        root_letter, root_pc = _parse_note(match.group("letter") + match.group("acc"))
        degree = (root_letter - key.letter_index) % 7
        acc = (root_pc - (key.tonic_pc + MAJOR_STEPS[degree]) + 6) % 12 - 6
        roman = render_roman(degree, acc, quality) if abs(acc) <= 2 else f"?{SYMBOL_SUFFIX[quality]}"
        bass_letter, bass_pc = _parse_note(slash) if slash else (root_letter, root_pc)
        applied = False
    else:
        head, _, target = raw.partition("/")
        local_letter, local_pc = key.letter_index, key.tonic_pc
        if target:
            _, _, _, local_letter, local_pc = _roman_root(target, key.letter_index, key.tonic_pc, token)
        match, degree, acc, root_letter, root_pc = _roman_root(head, local_letter, local_pc, token)
        numeral = match.group("num")
        table = ROMAN_UPPER_SUFFIX if numeral.isupper() else ROMAN_LOWER_SUFFIX
        suffix = match.group("suffix")
        if suffix not in table:
            raise ValueError(f"Unknown roman-numeral quality {suffix!r} in token {token!r}")
        quality = table[suffix]
        if target:
            roman = f"{render_roman(degree, acc, quality)}/{target}"
        else:
            roman = render_roman(degree, acc, quality)
        bass_letter, bass_pc = root_letter, root_pc
        applied = bool(target)

    pcs = chord_pitch_classes(root_pc, quality)
    root_name = spell_pitch_class(root_letter, root_pc)
    bass_name = spell_pitch_class(bass_letter, bass_pc)
    symbol = root_name + SYMBOL_SUFFIX[quality] + (f"/{bass_name}" if bass_pc != root_pc else "")
    return {
        "token": raw,
        "roman": roman,
        "symbol": symbol,
        "root": root_name,
        "root_pc": root_pc,
        "quality": quality,
        "bass": bass_name,
        "bass_pc": bass_pc,
        "function": _classify_function(key, root_pc, pcs, quality, applied),
        "pitch_classes": pcs,
    }


def split_progression_tokens(text: str) -> list[str]:
    return [tok for tok in TOKEN_SPLIT_RE.split(text.strip()) if tok]


def parse_progression(text: str, key: Key, beats_per_chord: float = 4.0) -> list[ProgressionChord]:
    """Parse a progression string into unvoiced, time-laid-out ``ProgressionChord`` objects."""
    if beats_per_chord <= 0:
        raise ValueError(f"beats_per_chord must be positive, got {beats_per_chord}")
    tokens = split_progression_tokens(text)
    if not tokens:
        raise ValueError("Progression is empty")
    chords: list[ProgressionChord] = []
    cursor = 0.0
    for idx, tok in enumerate(tokens):
        body, sep, beats_txt = tok.partition(":")
        duration = beats_per_chord
        if sep:
            try:
                duration = float(beats_txt)
            except ValueError as exc:
                raise ValueError(f"Invalid duration {beats_txt!r} in token {tok!r}") from exc
            if duration <= 0:
                raise ValueError(f"Duration must be positive in token {tok!r}")
        fields = parse_chord_token(body, key)
        chords.append(ProgressionChord(index=idx, start_beat=cursor, duration_beats=duration, **fields))  # type: ignore[arg-type]
        cursor += duration
    return chords


# ----------------------------------------------------------------------------------------
# Generation
# ----------------------------------------------------------------------------------------
_TRIAD_BY_INTERVALS = {(4, 7): "maj", (3, 7): "min", (3, 6): "dim", (4, 8): "aug"}
_SEVENTH_BY_INTERVALS = {
    (4, 7, 11): "maj7",
    (4, 7, 10): "7",
    (3, 7, 10): "min7",
    (3, 6, 10): "m7b5",
    (3, 6, 9): "dim7",
}


def diatonic_chord_token(key: Key, degree: int, sevenths: bool = False, major_dominant: bool = True) -> str:
    """Roman token for the chord built by stacking diatonic thirds on a scale degree (0-based)."""
    steps = SCALES[key.mode]

    def interval(offset: int) -> int:
        return (steps[(degree + offset) % 7] - steps[degree]) % 12

    triad = _TRIAD_BY_INTERVALS[(interval(2), interval(4))]
    quality = triad
    if sevenths:
        quality = _SEVENTH_BY_INTERVALS.get((interval(2), interval(4), interval(6)), triad)
    if major_dominant and key.mode == "natural_minor" and degree == 4:
        quality = "7" if sevenths else "maj"  # raised leading tone (harmonic-minor dominant)
    accidental = steps[degree] - MAJOR_STEPS[degree]
    return render_roman(degree, accidental, quality)


def generate_progression_tokens(
    key: Key,
    length: int = 8,
    seed: int = 0,
    cadence: str = "authentic",
    sevenths: bool = False,
    start_on_tonic: bool = True,
    major_dominant: bool = True,
) -> list[str]:
    """Sample a diatonic progression (as roman tokens) satisfying start/cadence constraints exactly."""
    if cadence not in CADENCES:
        raise ValueError(f"Unknown cadence {cadence!r}. Available: {', '.join(CADENCES)}")
    if length < 1:
        raise ValueError(f"length must be >= 1, got {length}")

    allowed: list[set[int]] = [set(range(7)) for _ in range(length)]
    if start_on_tonic:
        allowed[0] &= {0}
    tail = CADENCES[cadence]
    if len(tail) > length:
        raise ValueError(f"Cadence {cadence!r} needs at least {len(tail)} chords")
    for offset, degree in enumerate(tail):
        allowed[length - len(tail) + offset] &= {degree}
    if any(not a for a in allowed):
        raise ValueError(f"length={length} is too short for start_on_tonic={start_on_tonic} + {cadence!r} cadence")

    # Backward pass: beta[i][s] = number of weighted completions from state s at position i.
    beta: list[dict[int, int]] = [dict() for _ in range(length)]
    beta[-1] = {s: 1 for s in allowed[-1]}
    for i in range(length - 2, -1, -1):
        beta[i] = {
            s: sum(w * beta[i + 1][t] for t, w in TRANSITION_WEIGHTS[s].items() if t in beta[i + 1])
            for s in allowed[i]
        }
        beta[i] = {s: v for s, v in beta[i].items() if v > 0}
    if not beta[0]:
        raise ValueError("No progression satisfies the requested constraints")

    rng = random.Random(seed)

    def pick(weighted: list[tuple[int, int]]) -> int:
        total = sum(w for _, w in weighted)
        r = rng.randrange(total)
        for state, w in weighted:
            if r < w:
                return state
            r -= w
        raise AssertionError("unreachable")

    degrees = [pick(sorted(beta[0].items()))]
    for i in range(1, length):
        prev = degrees[-1]
        options = sorted((t, w * beta[i][t]) for t, w in TRANSITION_WEIGHTS[prev].items() if t in beta[i])
        degrees.append(pick(options))
    return [diatonic_chord_token(key, d, sevenths=sevenths, major_dominant=major_dominant) for d in degrees]


# ----------------------------------------------------------------------------------------
# Voice leading
# ----------------------------------------------------------------------------------------
def _required_pcs(pcs: Sequence[int], voices: int) -> set[int]:
    ordered = list(pcs)
    if len(ordered) > voices and len(ordered) >= 3:
        fifth = (ordered[0] + 7) % 12
        if fifth in ordered[1:]:
            ordered.remove(fifth)
    while len(ordered) > max(1, voices):
        ordered.pop()
    return set(ordered)


def _candidate_voicings(
    pcs: Sequence[int],
    voices: int,
    low: int,
    high: int,
    max_span: int,
    bass_pc: int | None,
    bass_cost: int,
    accept: Callable[[tuple[int, ...]], bool] | None,
    extra_cost: Callable[[tuple[int, ...]], int] | None,
    max_candidates: int,
    register_weight: int,
) -> list[tuple[int, tuple[int, ...]]]:
    pool = [p for p in range(low, high + 1) if p % 12 in pcs]
    required = _required_pcs(pcs, voices)
    root = pcs[0]
    center_x2 = low + high
    scored: list[tuple[int, tuple[int, ...]]] = []
    for combo in itertools.combinations(pool, voices):
        if combo[-1] - combo[0] > max_span:
            continue
        present = [p % 12 for p in combo]
        if not required <= set(present):
            continue
        if accept is not None and not accept(combo):
            continue
        doubled = sum(1 for pc in set(present) if pc != root and present.count(pc) > 1)
        omitted = sum(1 for pc in pcs if pc not in present)
        register = abs(2 * sum(combo) - center_x2 * voices) // max(1, voices)
        cost = doubled * 6 + omitted * 3 + register * register_weight
        if bass_pc is not None and combo[0] % 12 != bass_pc:
            cost += bass_cost
        if extra_cost is not None:
            cost += extra_cost(combo)
        scored.append((cost, combo))
    scored.sort()
    return scored[:max_candidates]


def voice_lead(
    chord_pcs: Sequence[Sequence[int]],
    voices: int = 4,
    low: int = 48,
    high: int = 72,
    max_span: int = 14,
    bass_pcs: Sequence[int] | None = None,
    bass_cost: int = 0,
    accept: Callable[[tuple[int, ...]], bool] | None = None,
    extra_cost: Callable[[tuple[int, ...]], int] | None = None,
    max_candidates: int = 96,
    register_weight: int = 1,
    motion_weight: int = 2,
    transition_cost: Callable[[tuple[int, ...], tuple[int, ...]], int] | None = None,
) -> list[tuple[int, ...]]:
    """Choose one voicing per chord minimizing total voice motion (Viterbi, integer costs).

    ``chord_pcs[i]`` lists chord tones in chord-tone order (root first). ``bass_pcs`` optionally
    names the desired lowest-voice pitch class per chord, enforced softly via ``bass_cost``.
    ``transition_cost`` replaces the default ``motion_weight * semitone_motion`` between
    consecutive voicings (the guitar voicer uses fretting-hand shift instead).
    """
    if voices < 1:
        raise ValueError(f"voices must be >= 1, got {voices}")
    if low > high:
        raise ValueError(f"Invalid register low={low} > high={high}")
    if not chord_pcs:
        return []

    per_chord: list[list[tuple[int, tuple[int, ...]]]] = []
    for idx, pcs in enumerate(chord_pcs):
        bass_pc = bass_pcs[idx] if bass_pcs is not None else None
        cands = _candidate_voicings(
            pcs, voices, low, high, max_span, bass_pc, bass_cost, accept, extra_cost, max_candidates, register_weight
        )
        if not cands:  # relax the span limit before giving up
            cands = _candidate_voicings(
                pcs, voices, low, high, 127, bass_pc, bass_cost, accept, extra_cost, max_candidates, register_weight
            )
        if not cands:
            raise ValueError(f"No {voices}-voice voicing for chord #{idx} {list(pcs)} in range {low}..{high}")
        per_chord.append(cands)

    def motion(a: tuple[int, ...], b: tuple[int, ...]) -> int:
        if transition_cost is not None:
            return transition_cost(a, b)
        return motion_weight * sum(abs(x - y) for x, y in zip(a, b, strict=True))

    costs = [static for static, _ in per_chord[0]]
    back: list[list[int]] = [[-1] * len(per_chord[0])]
    for step in range(1, len(per_chord)):
        prev_cands = per_chord[step - 1]
        new_costs: list[int] = []
        new_back: list[int] = []
        for static, combo in per_chord[step]:
            best_k, best = 0, None
            for k, (_, prev_combo) in enumerate(prev_cands):
                total = costs[k] + motion(prev_combo, combo)
                if best is None or total < best:
                    best, best_k = total, k
            assert best is not None
            new_costs.append(best + static)
            new_back.append(best_k)
        costs = new_costs
        back.append(new_back)

    idx = min(range(len(costs)), key=lambda j: (costs[j], j))
    path = [0] * len(per_chord)
    for step in range(len(per_chord) - 1, -1, -1):
        path[step] = idx
        idx = back[step][idx]
    return [per_chord[step][path[step]][1] for step in range(len(per_chord))]


def bass_line(bass_pcs: Sequence[int], low: int = 28, high: int = 50) -> list[int]:
    """Nearest-motion single-note bass line (first note nearest the register's lower third)."""
    out: list[int] = []
    anchor = low + (high - low) // 3
    for pc in bass_pcs:
        options = [p for p in range(low, high + 1) if p % 12 == pc]
        if not options:
            raise ValueError(f"Bass range {low}..{high} cannot host pitch class {pc}")
        ref = out[-1] if out else anchor
        out.append(min(options, key=lambda p: (abs(p - ref), p)))
    return out


# ----------------------------------------------------------------------------------------
# Progression assembly
# ----------------------------------------------------------------------------------------
def build_progression(
    key: str = "C",
    mode: str | None = None,
    progression: str | None = None,
    preset: str | None = None,
    length: int = 8,
    seed: int = 0,
    cadence: str = "authentic",
    sevenths: bool = False,
    beats_per_chord: float = 4.0,
    time_signature: tuple[int, int] = (4, 4),
    repeat: int = 1,
    voices: int = 4,
    register: tuple[int, int] = (48, 72),
    bass_register: tuple[int, int] = (28, 50),
) -> ChordProgression:
    """One-stop entry: parse (``progression``), expand a ``preset``, or generate (neither given)."""
    if progression and preset:
        raise ValueError("Pass either 'progression' or 'preset', not both")
    if repeat < 1:
        raise ValueError(f"repeat must be >= 1, got {repeat}")
    num, den = time_signature
    if num <= 0 or den <= 0 or den & (den - 1):
        raise ValueError(f"Invalid time signature {num}/{den}")

    used_seed: int | None = None
    if preset:
        if preset not in PROGRESSION_PRESETS:
            raise ValueError(f"Unknown preset {preset!r}. Available: {', '.join(PROGRESSION_PRESETS)}")
        spec = PROGRESSION_PRESETS[preset]
        parsed_key = parse_key(key, mode, default_mode=spec.mode)
        tokens = split_progression_tokens(spec.progression)
        source = f"preset:{preset}"
    elif progression:
        parsed_key = parse_key(key, mode)
        tokens = split_progression_tokens(progression)
        source = "custom"
    else:
        parsed_key = parse_key(key, mode)
        tokens = generate_progression_tokens(parsed_key, length=length, seed=seed, cadence=cadence, sevenths=sevenths)
        source = "generated"
        used_seed = seed

    chords = parse_progression(" ".join(tokens * repeat), parsed_key, beats_per_chord=beats_per_chord)
    voicings = voice_lead([c.pitch_classes for c in chords], voices=voices, low=register[0], high=register[1])
    basses = bass_line([c.bass_pc for c in chords], low=bass_register[0], high=bass_register[1])
    voiced = tuple(replace(c, voicing=v, bass_pitch=b) for c, v, b in zip(chords, voicings, basses, strict=True))
    return ChordProgression(key=parsed_key, chords=voiced, time_signature=(num, den), source=source, seed=used_seed)


# ----------------------------------------------------------------------------------------
# Fretboard voicings and MIDI export
# ----------------------------------------------------------------------------------------
def _resolve_tuning(tuning: Tuning | str) -> Tuning:
    return get_tuning(tuning) if isinstance(tuning, str) else tuning


def progression_fret_voicings(
    progression: ChordProgression,
    tuning: Tuning | str = "e_standard",
    voices: int | None = None,
) -> list[list[FretPosition]]:
    """Voice-led, fret-playable shapes (guitar) or a root/slash bass line (bass) per chord."""
    tun = _resolve_tuning(tuning)
    chords = progression.chords
    if tun.instrument_type == "bass":
        line = bass_line([c.bass_pc for c in chords], low=tun.min_pitch, high=tun.min_pitch + 19)
        return solve_fretboard_sequence([[p] for p in line], tun)

    n_voices = voices or min(4, tun.string_count)
    if not (1 <= n_voices <= tun.string_count):
        raise ValueError(f"voices must be 1..{tun.string_count} for {tun.name}, got {n_voices}")
    shapes: dict[tuple[int, ...], tuple[bool, int, list[FretPosition]]] = {}

    def evaluate(combo: tuple[int, ...]) -> tuple[bool, int, list[FretPosition]]:
        """(playable, comfort_cost, shape): one string per note, fretted span <= 4 frets."""
        if combo not in shapes:
            shape = solve_chord_voicing(list(combo), tun, anchor_fret=2.0)
            fretted = [p.fret for p in shape if p.fret > 0]
            ok = (
                len(shape) == len(combo)
                and {p.pitch for p in shape} == set(combo)
                and (max(fretted) - min(fretted) if len(fretted) >= 2 else 0) <= 4
            )
            strings = sorted(p.string_index for p in shape)
            gaps = sum(b - a - 1 for a, b in zip(strings, strings[1:]))  # muted inner strings
            cost = gaps * 30 + max((p.fret for p in shape), default=0) * 4
            shapes[combo] = (ok, cost, shape)
        return shapes[combo]

    def hand_shift(a: tuple[int, ...], b: tuple[int, ...]) -> int:
        """Fretting-hand travel between shapes (open strings need no hand position)."""

        def center(shape: list[FretPosition]) -> Fraction:
            fretted = [p.fret for p in shape if p.fret > 0]
            return Fraction(sum(fretted), len(fretted)) if fretted else Fraction(0)

        return round_half_up(4 * abs(center(evaluate(a)[2]) - center(evaluate(b)[2])))

    groups = voice_lead(
        [c.pitch_classes for c in chords],
        voices=n_voices,
        low=tun.min_pitch,
        high=tun.open_pitches[-1] + 7,
        max_span=36,
        bass_pcs=[c.bass_pc for c in chords],
        bass_cost=40,
        accept=lambda combo: evaluate(combo)[0],
        extra_cost=lambda combo: evaluate(combo)[1],
        register_weight=0,
        transition_cost=hand_shift,  # on guitar the hand moves, not individual voices
    )
    return [list(evaluate(g)[2]) for g in groups]


PATTERNS = ("block", "strum", "arpeggio")
INSTRUMENTS = ("guitar", "keys")
CHORD_TRACK_INDEX = 1
BASS_TRACK_INDEX = 2


def progression_to_midi(
    progression: ChordProgression,
    bpm: float = 100.0,
    pattern: str = "block",
    instrument: str = "guitar",
    tuning: Tuning | str = "e_standard",
    swing: float = 0.5,
    swing_grid: str = "1/8",
    include_bass: bool = True,
    ticks_per_beat: int = 480,
    title: str | None = None,
    velocity: int = 90,
    strum_spread_ms: float = 18.0,
    chord_program: int | None = None,
) -> MidiFile:
    """Render a progression to an SMF format-1 file: Conductor, Chords, and (optional) Bass tracks.

    Chord symbols are written as META_TEXT events on the conductor track (markers are avoided
    because the chart compiler turns every marker into a highway section). Swing is applied with
    the quantizer's bar-relative time-warp so strum staggers survive intact.
    """
    if pattern not in PATTERNS:
        raise ValueError(f"Unknown pattern {pattern!r}. Available: {', '.join(PATTERNS)}")
    if instrument not in INSTRUMENTS:
        raise ValueError(f"Unknown instrument {instrument!r}. Available: {', '.join(INSTRUMENTS)}")
    if not (1 <= velocity <= 127):
        raise ValueError(f"velocity must be 1..127, got {velocity}")

    num, den = progression.time_signature
    tpb = ticks_per_beat
    tmap = TempoMap(tpb, [(0, bpm_to_tempo_us(bpm))], [TimeSignature(tick=0, numerator=num, denominator=den)])
    groove = GrooveGrid(tmap, grid=swing_grid, swing=swing)

    def warp(tick: int) -> int:
        return round_half_up(groove.warp(tick))

    if instrument == "guitar":
        tun = _resolve_tuning(tuning)
        shapes = [sorted(p.pitch for p in grp) for grp in progression_fret_voicings(progression, tun)]
        track_name = f"Chords - {tun.name}"
        program = chord_program if chord_program is not None else (25 if pattern == "strum" else 27)
    else:
        shapes = [sorted(c.voicing) for c in progression.chords]
        track_name = "Chords - Keys"
        program = chord_program if chord_program is not None else 4

    gap = max(1, tpb // 16)
    spread_total = strum_spread_ms / 1000.0 * (bpm / 60.0) * tpb
    chord_events: list[tuple[int, int, int, int]] = []  # (pitch, start_tick, end_tick, velocity)
    bass_events: list[tuple[int, int, int, int]] = []

    for chord, shape in zip(progression.chords, shapes, strict=True):
        start = _round_half_up_float(chord.start_beat * tpb)
        end = _round_half_up_float(chord.end_beat * tpb)
        accent = min(127, velocity + 10)
        if pattern == "block":
            for pitch in shape:
                chord_events.append((pitch, start, end - gap, accent))
        elif pattern == "strum":
            per_string = int(spread_total / max(1, len(shape) - 1))
            for beat_idx, t in enumerate(range(start, end, tpb)):
                hit_end = min(t + tpb, end) - gap
                vel = accent if beat_idx == 0 else max(1, velocity - 6)
                for s_idx, pitch in enumerate(shape):
                    chord_events.append((pitch, t + s_idx * per_string, hit_end, vel))
        else:  # arpeggio: eighth-note up/down cycle
            cycle = shape + shape[-2:0:-1] if len(shape) > 2 else shape
            step = tpb // 2
            for n_idx, t in enumerate(range(start, end, step)):
                vel = accent if n_idx == 0 else velocity
                chord_events.append((cycle[n_idx % len(cycle)], t, min(t + step, end) - gap // 2, vel))

        if include_bass and chord.bass_pitch is not None:
            if pattern == "block":
                bass_events.append((chord.bass_pitch, start, end - gap, min(127, velocity + 6)))
            else:
                for beat_idx, t in enumerate(range(start, end, tpb)):
                    bass_vel = min(127, velocity + (8 if beat_idx == 0 else 0))
                    bass_events.append((chord.bass_pitch, t, min(t + tpb, end) - 2 * gap, bass_vel))

    def to_builder_notes(events: list[tuple[int, int, int, int]]) -> list[tuple[int, float, float, int]]:
        notes = []
        for pitch, s, e, vel in events:
            ws = warp(s)
            we = max(ws + 1, warp(e))
            notes.append((pitch, ws / tpb, (we - ws) / tpb, vel))
        return notes

    builder = MidiBuilder(
        bpm=bpm,
        time_signature=(num, den),
        ticks_per_beat=tpb,
        title=title or f"{progression.key.name.title()} Progression",
    )
    builder.add_track(track_name, channel=0, program=program, notes=to_builder_notes(chord_events))
    if include_bass:
        builder.add_track("Bass", channel=1, program=33, notes=to_builder_notes(bass_events))
    midi = builder.build(smf_format=1)

    conductor = midi.tracks[0]
    for chord in progression.chords:
        tick = warp(_round_half_up_float(chord.start_beat * tpb))
        conductor.events.append(MetaEvent(tick=tick, meta_type=META_TEXT, data=chord.symbol.encode("utf-8")))
    conductor.events.sort(key=lambda ev: ev.tick)  # stable: header metas stay first at tick 0
    return midi


def _round_half_up_float(value: float) -> int:
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def progression_chart_tuning_overrides(
    instrument: str,
    tuning: Tuning | str = "e_standard",
    include_bass: bool = True,
    bass_tuning_id: str = "bass_4_standard",
) -> dict[int, str]:
    """Track-index -> tuning-id overrides for ``compile_song_chart`` on ``progression_to_midi`` output."""
    overrides: dict[int, str] = {}
    if instrument == "guitar":
        overrides[CHORD_TRACK_INDEX] = _resolve_tuning(tuning).id
    if include_bass:
        overrides[BASS_TRACK_INDEX] = bass_tuning_id
    return overrides


def list_progression_presets() -> list[dict[str, str]]:
    return [p.to_dict() for p in PROGRESSION_PRESETS.values()]


__all__: Sequence[str] = (
    "CADENCES",
    "DIATONIC_MODES",
    "PROGRESSION_PRESETS",
    "TRANSITION_WEIGHTS",
    "ChordProgression",
    "Key",
    "ProgressionChord",
    "ProgressionPreset",
    "bass_line",
    "build_progression",
    "chord_pitch_classes",
    "diatonic_chord_token",
    "generate_progression_tokens",
    "list_progression_presets",
    "parse_chord_token",
    "parse_key",
    "parse_progression",
    "progression_chart_tuning_overrides",
    "progression_fret_voicings",
    "progression_to_midi",
    "render_roman",
    "spell_chord_tone",
    "spell_pitch_class",
    "split_progression_tokens",
    "voice_lead",
)
