"""Instrument profiles, tunings, fretboard note solver, chord/scale helpers, and playability heuristics."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

NOTE_NAMES_SHARP = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
NOTE_NAME_TO_SEMITONE = {
    "C": 0,
    "B#": 0,
    "C#": 1,
    "DB": 1,
    "D": 2,
    "D#": 3,
    "EB": 3,
    "E": 4,
    "FB": 4,
    "F": 5,
    "E#": 5,
    "F#": 6,
    "GB": 6,
    "G": 7,
    "G#": 8,
    "AB": 8,
    "A": 9,
    "A#": 10,
    "BB": 10,
    "B": 11,
    "CB": 11,
}

# Classic 6-string highway lane palette (low-to-high string index 0..5)
GUITAR_LANE_COLORS = (
    "#e5484d",  # String 6 (Low E) - Red
    "#f5c542",  # String 5 (A)     - Yellow
    "#3b82f6",  # String 4 (D)     - Blue
    "#f97316",  # String 3 (G)     - Orange
    "#22c55e",  # String 2 (B)     - Green
    "#a855f7",  # String 1 (High E)- Purple
)

BASS_LANE_COLORS = (
    "#e5484d",  # String 4 (E)
    "#f5c542",  # String 3 (A)
    "#3b82f6",  # String 2 (D)
    "#f97316",  # String 1 (G)
)

BASS5_LANE_COLORS = (
    "#ec4899",  # Low B
    "#e5484d",  # E
    "#f5c542",  # A
    "#3b82f6",  # D
    "#f97316",  # G
)

NOTE_RE = re.compile(r"^([A-Ga-g])([#b]?)(-?\d)$")


def midi_to_note_name(pitch: int) -> str:
    """Convert a MIDI pitch (0..127) to scientific pitch notation (e.g. 60 -> 'C4')."""
    if not (0 <= pitch <= 127):
        raise ValueError(f"MIDI pitch out of range 0..127: {pitch}")
    octave = (pitch // 12) - 1
    return f"{NOTE_NAMES_SHARP[pitch % 12]}{octave}"


def note_name_to_midi(name: str) -> int:
    """Parse scientific pitch notation (e.g. 'E2', 'Eb3', 'F#4') into MIDI pitch."""
    match = NOTE_RE.match(name.strip())
    if not match:
        raise ValueError(f"Invalid note name: {name!r}")
    letter, accidental, octave_str = match.groups()
    key = (letter + accidental).upper()
    semitone = NOTE_NAME_TO_SEMITONE[key]
    pitch = (int(octave_str) + 1) * 12 + semitone
    if not (0 <= pitch <= 127):
        raise ValueError(f"Parsed pitch {pitch} out of MIDI range 0..127 for {name!r}")
    return pitch


def midi_to_freq(pitch: float, a4_hz: float = 440.0) -> float:
    """Convert MIDI pitch number to frequency in Hz."""
    return a4_hz * (2.0 ** ((pitch - 69.0) / 12.0))


def freq_to_midi(freq_hz: float, a4_hz: float = 440.0) -> float:
    """Convert frequency in Hz to fractional MIDI pitch."""
    if freq_hz <= 0:
        raise ValueError(f"Frequency must be positive, got {freq_hz}")
    return 69.0 + 12.0 * math.log2(freq_hz / a4_hz)


@dataclass(frozen=True)
class Tuning:
    """Fretted instrument tuning definition (open strings ordered low-to-high)."""

    id: str
    name: str
    instrument_type: str  # "guitar" or "bass"
    open_pitches: tuple[int, ...]
    max_fret: int = 22
    description: str = ""

    @property
    def string_count(self) -> int:
        return len(self.open_pitches)

    @property
    def min_pitch(self) -> int:
        return min(self.open_pitches)

    @property
    def max_pitch(self) -> int:
        return max(self.open_pitches) + self.max_fret

    def string_names(self) -> list[str]:
        return [midi_to_note_name(p) for p in self.open_pitches]

    def lane_colors(self) -> tuple[str, ...]:
        if self.instrument_type == "bass":
            if self.string_count == 5:
                return BASS5_LANE_COLORS
            return BASS_LANE_COLORS[: self.string_count]
        return GUITAR_LANE_COLORS[: self.string_count]

    def pitch_at(self, string_index: int, fret: int) -> int:
        if not (0 <= string_index < self.string_count):
            raise IndexError(f"string_index {string_index} out of range for {self.name}")
        if not (0 <= fret <= self.max_fret):
            raise ValueError(f"fret {fret} out of range 0..{self.max_fret}")
        return self.open_pitches[string_index] + fret

    def candidate_positions(self, pitch: int) -> list[FretPosition]:
        """Return all valid (string_index, fret) positions for a MIDI pitch."""
        positions: list[FretPosition] = []
        for idx, open_pitch in enumerate(self.open_pitches):
            fret = pitch - open_pitch
            if 0 <= fret <= self.max_fret:
                positions.append(FretPosition(string_index=idx, fret=fret, pitch=pitch))
        return positions

    def clamp_pitch(self, pitch: int) -> int:
        """Octave-fold a pitch into this tuning's playable range if needed."""
        p = pitch
        while p < self.min_pitch and p + 12 <= self.max_pitch:
            p += 12
        while p > self.max_pitch and p - 12 >= self.min_pitch:
            p -= 12
        return max(self.min_pitch, min(self.max_pitch, p))

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "instrument_type": self.instrument_type,
            "string_count": self.string_count,
            "open_pitches": list(self.open_pitches),
            "open_notes": self.string_names(),
            "max_fret": self.max_fret,
            "lane_colors": list(self.lane_colors()),
            "description": self.description,
        }


@dataclass(frozen=True)
class FretPosition:
    """Single note placement on a fretted neck (string_index 0 = lowest string)."""

    string_index: int
    fret: int
    pitch: int

    def string_number(self, string_count: int = 6) -> int:
        """Return musician string numbering (1 = highest string, N = lowest)."""
        return string_count - self.string_index


@dataclass(frozen=True)
class InstrumentProfile:
    """High-level DAW instrument definition."""

    id: str
    name: str
    family: str  # "guitar", "bass", "keyboard", "drums"
    gm_program: int
    default_tuning_id: str | None
    min_pitch: int
    max_pitch: int
    synth_preset: str
    description: str

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "gm_program": self.gm_program,
            "default_tuning_id": self.default_tuning_id,
            "min_pitch": self.min_pitch,
            "max_pitch": self.max_pitch,
            "synth_preset": self.synth_preset,
            "description": self.description,
        }


TUNINGS: dict[str, Tuning] = {
    "e_standard": Tuning(
        id="e_standard",
        name="E Standard",
        instrument_type="guitar",
        open_pitches=(40, 45, 50, 55, 59, 64),
        max_fret=22,
        description="Standard 6-string guitar tuning (E2-A2-D3-G3-B3-E4).",
    ),
    "drop_d": Tuning(
        id="drop_d",
        name="Drop D",
        instrument_type="guitar",
        open_pitches=(38, 45, 50, 55, 59, 64),
        max_fret=22,
        description="Low 6th string dropped a whole step for one-finger power chords (D2-A2-D3-G3-B3-E4).",
    ),
    "eb_standard": Tuning(
        id="eb_standard",
        name="Eb Standard",
        instrument_type="guitar",
        open_pitches=(39, 44, 49, 54, 58, 63),
        max_fret=22,
        description="All 6 strings tuned down one half-step (Eb2-Ab2-Db3-Gb3-Bb3-Eb4).",
    ),
    "open_g": Tuning(
        id="open_g",
        name="Open G",
        instrument_type="guitar",
        open_pitches=(38, 43, 50, 55, 59, 62),
        max_fret=22,
        description="Open G major triad tuning suited for slide and roots riffs (D2-G2-D3-G3-B3-D4).",
    ),
    "dadgad": Tuning(
        id="dadgad",
        name="DADGAD",
        instrument_type="guitar",
        open_pitches=(38, 45, 50, 55, 57, 62),
        max_fret=22,
        description="Modal Dsus4 acoustic tuning (D2-A2-D3-G3-A3-D4).",
    ),
    "bass_4_standard": Tuning(
        id="bass_4_standard",
        name="4-String Bass Standard",
        instrument_type="bass",
        open_pitches=(28, 33, 38, 43),
        max_fret=20,
        description="Standard 4-string electric bass tuning (E1-A1-D2-G2).",
    ),
    "bass_4_drop_d": Tuning(
        id="bass_4_drop_d",
        name="4-String Bass Drop D",
        instrument_type="bass",
        open_pitches=(26, 33, 38, 43),
        max_fret=20,
        description="4-string bass with low E dropped to D1 (D1-A1-D2-G2).",
    ),
    "bass_5_standard": Tuning(
        id="bass_5_standard",
        name="5-String Bass Standard",
        instrument_type="bass",
        open_pitches=(23, 28, 33, 38, 43),
        max_fret=20,
        description="Extended-range 5-string bass tuning (B0-E1-A1-D2-G2).",
    ),
}

INSTRUMENT_PROFILES: dict[str, InstrumentProfile] = {
    "electric_guitar_clean": InstrumentProfile(
        id="electric_guitar_clean",
        name="Electric Guitar (Clean)",
        family="guitar",
        gm_program=27,
        default_tuning_id="e_standard",
        min_pitch=38,
        max_pitch=86,
        synth_preset="plucked_clean",
        description="Balanced clean electric guitar using Karplus-Strong string synthesis.",
    ),
    "electric_guitar_overdrive": InstrumentProfile(
        id="electric_guitar_overdrive",
        name="Electric Guitar (Overdrive)",
        family="guitar",
        gm_program=29,
        default_tuning_id="drop_d",
        min_pitch=36,
        max_pitch=86,
        synth_preset="plucked_drive",
        description="Saturated rock guitar tone with soft-clipped harmonic sustain.",
    ),
    "acoustic_guitar_steel": InstrumentProfile(
        id="acoustic_guitar_steel",
        name="Acoustic Guitar (Steel)",
        family="guitar",
        gm_program=25,
        default_tuning_id="open_g",
        min_pitch=38,
        max_pitch=84,
        synth_preset="plucked_acoustic",
        description="Bright acoustic steel-string voice with natural body decay.",
    ),
    "electric_bass_finger": InstrumentProfile(
        id="electric_bass_finger",
        name="Electric Bass (Finger)",
        family="bass",
        gm_program=33,
        default_tuning_id="bass_4_standard",
        min_pitch=23,
        max_pitch=63,
        synth_preset="bass_finger",
        description="Warm fingerstyle electric bass with reinforced fundamental.",
    ),
    "electric_piano": InstrumentProfile(
        id="electric_piano",
        name="Studio Electric Piano",
        family="keyboard",
        gm_program=4,
        default_tuning_id=None,
        min_pitch=21,
        max_pitch=108,
        synth_preset="epiano",
        description="Additive bell-tine electric piano suitable for backing chords.",
    ),
    "analog_synth_pad": InstrumentProfile(
        id="analog_synth_pad",
        name="Analog Poly Synth",
        family="keyboard",
        gm_program=81,
        default_tuning_id=None,
        min_pitch=24,
        max_pitch=108,
        synth_preset="saw_lead",
        description="Subtractive sawtooth synth with one-pole low-pass filter.",
    ),
    "studio_drum_kit": InstrumentProfile(
        id="studio_drum_kit",
        name="Studio Drum Kit",
        family="drums",
        gm_program=0,
        default_tuning_id=None,
        min_pitch=35,
        max_pitch=81,
        synth_preset="drum_kit",
        description="Synthesized GM channel 10 percussion kit (kick, snare, hats, toms, crash).",
    ),
}

# Curated General MIDI Level 1 Program Catalog (0-indexed)
GM_PROGRAMS: dict[int, tuple[str, str]] = {
    0: ("Acoustic Grand Piano", "keyboard"),
    4: ("Electric Piano 1", "keyboard"),
    5: ("Electric Piano 2", "keyboard"),
    16: ("Drawbar Organ", "keyboard"),
    18: ("Rock Organ", "keyboard"),
    24: ("Acoustic Guitar (Nylon)", "guitar"),
    25: ("Acoustic Guitar (Steel)", "guitar"),
    26: ("Electric Guitar (Jazz)", "guitar"),
    27: ("Electric Guitar (Clean)", "guitar"),
    28: ("Electric Guitar (Muted)", "guitar"),
    29: ("Overdriven Guitar", "guitar"),
    30: ("Distortion Guitar", "guitar"),
    32: ("Acoustic Bass", "bass"),
    33: ("Electric Bass (Finger)", "bass"),
    34: ("Electric Bass (Pick)", "bass"),
    35: ("Fretless Bass", "bass"),
    36: ("Slap Bass 1", "bass"),
    38: ("Synth Bass 1", "bass"),
    48: ("String Ensemble 1", "keyboard"),
    80: ("Lead 1 (Square)", "keyboard"),
    81: ("Lead 2 (Sawtooth)", "keyboard"),
    88: ("Pad 1 (New Age)", "keyboard"),
}

GM_DRUM_MAP: dict[int, str] = {
    35: "kick",
    36: "kick",
    37: "rimshot",
    38: "snare",
    39: "clap",
    40: "snare",
    41: "tom_low",
    42: "hihat_closed",
    43: "tom_low",
    44: "hihat_closed",
    45: "tom_mid",
    46: "hihat_open",
    47: "tom_mid",
    48: "tom_high",
    49: "crash",
    50: "tom_high",
    51: "ride",
    57: "crash",
}

SCALES: dict[str, tuple[int, ...]] = {
    "major": (0, 2, 4, 5, 7, 9, 11),
    "natural_minor": (0, 2, 3, 5, 7, 8, 10),
    "minor_pentatonic": (0, 3, 5, 7, 10),
    "major_pentatonic": (0, 2, 4, 7, 9),
    "blues": (0, 3, 5, 6, 7, 10),
    "dorian": (0, 2, 3, 5, 7, 9, 10),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10),
    # v2 additions (used by the chord-progression generator's diatonic harmony)
    "lydian": (0, 2, 4, 6, 7, 9, 11),
    "phrygian": (0, 1, 3, 5, 7, 8, 10),
    "locrian": (0, 1, 3, 5, 6, 8, 10),
    "harmonic_minor": (0, 2, 3, 5, 7, 8, 11),
}

CHORD_INTERVALS: dict[str, tuple[int, ...]] = {
    "maj": (0, 4, 7),
    "min": (0, 3, 7),
    "5": (0, 7),
    "7": (0, 4, 7, 10),
    "maj7": (0, 4, 7, 11),
    "min7": (0, 3, 7, 10),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
    "dim": (0, 3, 6),
    "aug": (0, 4, 8),
    "add9": (0, 4, 7, 14),
    # v2 additions (roman-numeral / chord-symbol progressions); not used by detect_chord_name
    "m7b5": (0, 3, 6, 10),
    "dim7": (0, 3, 6, 9),
    "6": (0, 4, 7, 9),
    "min6": (0, 3, 7, 9),
    "9": (0, 4, 7, 10, 14),
    "7sus4": (0, 5, 7, 10),
}


def get_tuning(tuning_id: str) -> Tuning:
    if tuning_id not in TUNINGS:
        raise KeyError(f"Unknown tuning '{tuning_id}'. Available: {sorted(TUNINGS)}")
    return TUNINGS[tuning_id]


def get_instrument_profile(profile_id: str) -> InstrumentProfile:
    if profile_id not in INSTRUMENT_PROFILES:
        raise KeyError(f"Unknown instrument '{profile_id}'. Available: {sorted(INSTRUMENT_PROFILES)}")
    return INSTRUMENT_PROFILES[profile_id]


def lookup_gm_program(program: int) -> tuple[str, str]:
    """Return (program_name, family) for a GM program number (0..127)."""
    if not (0 <= program <= 127):
        raise ValueError(f"GM program out of range 0..127: {program}")
    if program in GM_PROGRAMS:
        return GM_PROGRAMS[program]
    if 24 <= program <= 31:
        return (f"GM Guitar #{program}", "guitar")
    if 32 <= program <= 39:
        return (f"GM Bass #{program}", "bass")
    if 0 <= program <= 23 or 80 <= program <= 95:
        return (f"GM Keyboard/Synth #{program}", "keyboard")
    return (f"GM Instrument #{program}", "keyboard")


def _root_to_semitone(root: str) -> int:
    key = root.strip().upper()
    if key not in NOTE_NAME_TO_SEMITONE:
        raise ValueError(f"Unknown root pitch class: {root!r}")
    return NOTE_NAME_TO_SEMITONE[key]


def build_scale_pitches(root: str, scale_name: str, octave: int = 3, octaves: int = 1) -> list[int]:
    """Generate MIDI pitches for a scale starting at root+octave."""
    if scale_name not in SCALES:
        raise KeyError(f"Unknown scale '{scale_name}'. Available: {sorted(SCALES)}")
    base = (octave + 1) * 12 + _root_to_semitone(root)
    intervals = SCALES[scale_name]
    pitches: list[int] = []
    for oct_idx in range(max(1, octaves)):
        for interval in intervals:
            p = base + oct_idx * 12 + interval
            if 0 <= p <= 127:
                pitches.append(p)
    top = base + max(1, octaves) * 12
    if 0 <= top <= 127:
        pitches.append(top)
    return pitches


def build_chord_pitches(root: str, quality: str = "maj", octave: int = 3) -> list[int]:
    """Generate MIDI pitches for a chord quality at root+octave."""
    if quality not in CHORD_INTERVALS:
        raise KeyError(f"Unknown chord quality '{quality}'. Available: {sorted(CHORD_INTERVALS)}")
    base = (octave + 1) * 12 + _root_to_semitone(root)
    return [base + interval for interval in CHORD_INTERVALS[quality] if 0 <= base + interval <= 127]


def detect_chord_name(pitches: Sequence[int]) -> str | None:
    """Identify a human-readable chord symbol (e.g. 'E5', 'Am', 'G7') from simultaneous pitches."""
    if len(pitches) < 2:
        return None
    pitch_classes = sorted({p % 12 for p in pitches})
    if len(pitch_classes) < 2:
        return None

    bass_pc = min(pitches) % 12
    # Prefer matching with the lowest note as root first
    candidate_roots = [bass_pc, *[pc for pc in pitch_classes if pc != bass_pc]]
    quality_priority = ("maj", "min", "5", "7", "maj7", "min7", "sus4", "sus2", "dim", "aug")

    for root_pc in candidate_roots:
        rel = {(pc - root_pc) % 12 for pc in pitch_classes}
        for quality in quality_priority:
            template = {iv % 12 for iv in CHORD_INTERVALS[quality]}
            if rel == template:
                root_name = NOTE_NAMES_SHARP[root_pc]
                suffix = "" if quality == "maj" else ("m" if quality == "min" else quality)
                return f"{root_name}{suffix}"
    return None


def solve_single_note(pitch: int, tuning: Tuning, anchor_fret: float = 2.0) -> FretPosition:
    """Choose the best (string_index, fret) for a single pitch near anchor_fret."""
    clamped = tuning.clamp_pitch(pitch)
    candidates = tuning.candidate_positions(clamped)
    if not candidates:
        raise ValueError(f"Pitch {pitch} cannot be mapped onto tuning {tuning.id}")

    def score(pos: FretPosition) -> float:
        if pos.fret == 0:
            # Open strings are comfortable when anchor is near the nut
            return 0.4 + 0.12 * anchor_fret
        dist = abs(pos.fret - anchor_fret)
        high_fret_penalty = 0.08 * pos.fret
        return dist + high_fret_penalty

    return min(candidates, key=score)


def _voicing_cost(voicing: tuple[FretPosition, ...], anchor_fret: float) -> float:
    fretted = [pos.fret for pos in voicing if pos.fret > 0]
    span = (max(fretted) - min(fretted)) if len(fretted) >= 2 else 0
    center = (sum(fretted) / len(fretted)) if fretted else 0.0
    string_indices = sorted(pos.string_index for pos in voicing)
    gaps = sum(max(0, b - a - 1) for a, b in zip(string_indices, string_indices[1:]))
    return span * 2.2 + abs(center - anchor_fret) * 0.9 + gaps * 1.1 + center * 0.06


def solve_chord_voicing(
    pitches: Sequence[int],
    tuning: Tuning,
    anchor_fret: float = 2.0,
    max_span: int = 4,
) -> list[FretPosition]:
    """Assign simultaneous pitches to distinct strings minimizing fret span and hand movement."""
    unique_pitches = sorted({tuning.clamp_pitch(p) for p in pitches})
    if not unique_pitches:
        return []
    if len(unique_pitches) == 1:
        return [solve_single_note(unique_pitches[0], tuning, anchor_fret=anchor_fret)]

    # Trim to at most string_count pitches, keeping lowest bass note + upper structure
    if len(unique_pitches) > tuning.string_count:
        unique_pitches = unique_pitches[: tuning.string_count]

    cand_lists = [tuning.candidate_positions(p) for p in unique_pitches]
    best_voicing: tuple[FretPosition, ...] | None = None
    best_cost = float("inf")

    def backtrack(idx: int, used_strings: set[int], chosen: list[FretPosition]) -> None:
        nonlocal best_voicing, best_cost
        if idx == len(cand_lists):
            fretted = [pos.fret for pos in chosen if pos.fret > 0]
            if len(fretted) >= 2 and (max(fretted) - min(fretted)) > max_span:
                return
            voicing = tuple(sorted(chosen, key=lambda p: p.string_index))
            cost = _voicing_cost(voicing, anchor_fret)
            if cost < best_cost:
                best_cost = cost
                best_voicing = voicing
            return
        for pos in cand_lists[idx]:
            if pos.string_index in used_strings:
                continue
            used_strings.add(pos.string_index)
            chosen.append(pos)
            backtrack(idx + 1, used_strings, chosen)
            chosen.pop()
            used_strings.remove(pos.string_index)

    backtrack(0, set(), [])
    if best_voicing is not None:
        return list(best_voicing)

    # Fallback: relax max_span greedily if chord is wide
    used: set[int] = set()
    fallback: list[FretPosition] = []
    for p in unique_pitches:
        cands = [c for c in tuning.candidate_positions(p) if c.string_index not in used]
        if not cands:
            continue
        pick = min(cands, key=lambda pos: abs(pos.fret - anchor_fret))
        used.add(pick.string_index)
        fallback.append(pick)
    fallback.sort(key=lambda pos: pos.string_index)
    return fallback


def chord_box_voicing(
    root: str,
    quality: str,
    tuning: Tuning,
    octave: int = 2,
) -> list[FretPosition]:
    """Compute a playable chord voicing for a named chord in the given tuning.

    If lower chord tones collide on the same bass string (e.g., E2 and G2 in E Standard),
    upper chord tones are voiced an octave higher so every chord degree occupies a unique string.
    """
    raw_pitches = build_chord_pitches(root, quality=quality, octave=octave)
    voicing = solve_chord_voicing(raw_pitches, tuning=tuning, anchor_fret=2.0)
    if len(voicing) == len(raw_pitches):
        return voicing

    # Octave-lift colliding non-root tones to find a full playable guitar/bass voicing
    adjusted = [raw_pitches[0]]
    for p in raw_pitches[1:]:
        candidate = p
        while candidate + 12 <= tuning.max_pitch:
            test = solve_chord_voicing([*adjusted, candidate], tuning=tuning, anchor_fret=2.0)
            if len(test) == len(adjusted) + 1:
                break
            candidate += 12
        adjusted.append(candidate)
    return solve_chord_voicing(adjusted, tuning=tuning, anchor_fret=2.0)


def solve_fretboard_sequence(
    note_groups: Sequence[Sequence[int]],
    tuning: Tuning,
) -> list[list[FretPosition]]:
    """Use dynamic programming to map a sequence of note/chord groups onto the fretboard.

    Each element of `note_groups` is a sequence of simultaneous MIDI pitches (length 1 for
    single notes, length >1 for chords). Minimizes hand jumps, string skips, and extreme frets.
    """
    if not note_groups:
        return []

    states_per_step: list[list[tuple[FretPosition, ...]]] = []
    for group in note_groups:
        unique = sorted({tuning.clamp_pitch(p) for p in group})
        if len(unique) == 1:
            cands = tuning.candidate_positions(unique[0])
            states_per_step.append([(c,) for c in cands])
        else:
            # Generate several candidate anchor positions for chords so DP can optimize transitions
            voicings: dict[tuple[tuple[int, int], ...], tuple[FretPosition, ...]] = {}
            for anchor in (1.5, 5.0, 9.0, 12.0):
                v = tuple(solve_chord_voicing(unique, tuning, anchor_fret=anchor))
                if v:
                    key = tuple((p.string_index, p.fret) for p in v)
                    voicings[key] = v
            states_per_step.append(list(voicings.values()) or [tuple(solve_chord_voicing(unique, tuning))])

    def hand_center(state: tuple[FretPosition, ...]) -> float:
        fretted = [p.fret for p in state if p.fret > 0]
        return (sum(fretted) / len(fretted)) if fretted else 0.0

    def emission_cost(state: tuple[FretPosition, ...]) -> float:
        fretted = [p.fret for p in state if p.fret > 0]
        span = (max(fretted) - min(fretted)) if len(fretted) >= 2 else 0
        mean_fret = hand_center(state)
        return span * 1.8 + mean_fret * 0.14

    def transition_cost(prev: tuple[FretPosition, ...], curr: tuple[FretPosition, ...]) -> float:
        prev_c = hand_center(prev)
        curr_c = hand_center(curr)
        # Open strings require negligible hand travel
        if curr_c == 0.0 or prev_c == 0.0:
            fret_jump = abs(curr_c - prev_c) * 0.2
        else:
            fret_jump = abs(curr_c - prev_c)
            if fret_jump > 4:
                fret_jump += (fret_jump - 4) * 0.65
        prev_str = sum(p.string_index for p in prev) / len(prev)
        curr_str = sum(p.string_index for p in curr) / len(curr)
        string_jump = abs(curr_str - prev_str) * 0.25
        return fret_jump + string_jump

    dp_cost: list[list[float]] = []
    dp_prev: list[list[int]] = []

    first_states = states_per_step[0]
    dp_cost.append([emission_cost(s) + hand_center(s) * 0.1 for s in first_states])
    dp_prev.append([-1 for _ in first_states])

    for step in range(1, len(states_per_step)):
        curr_states = states_per_step[step]
        prev_states = states_per_step[step - 1]
        step_costs: list[float] = []
        step_prevs: list[int] = []
        for c_state in curr_states:
            em = emission_cost(c_state)
            best_val = float("inf")
            best_idx = 0
            for p_idx, p_state in enumerate(prev_states):
                total = dp_cost[step - 1][p_idx] + transition_cost(p_state, c_state) + em
                if total < best_val:
                    best_val = total
                    best_idx = p_idx
            step_costs.append(best_val)
            step_prevs.append(best_idx)
        dp_cost.append(step_costs)
        dp_prev.append(step_prevs)

    # Backtrack best path
    last_best = min(range(len(dp_cost[-1])), key=lambda idx: dp_cost[-1][idx])
    path_indices = [0] * len(states_per_step)
    path_indices[-1] = last_best
    for step in range(len(states_per_step) - 2, -1, -1):
        path_indices[step] = dp_prev[step + 1][path_indices[step + 1]]

    return [list(states_per_step[step][idx]) for step, idx in enumerate(path_indices)]


@dataclass(frozen=True)
class DifficultyReport:
    """Playability and difficulty metrics for a fretted arrangement."""

    score: float  # 0..100
    tier: str
    event_count: int
    notes_per_second: float
    avg_fret_shift: float
    max_fret: int
    chord_ratio: float
    open_note_ratio: float
    string_crossings: int

    def to_dict(self) -> dict[str, object]:
        return {
            "score": round(self.score, 2),
            "tier": self.tier,
            "event_count": self.event_count,
            "notes_per_second": round(self.notes_per_second, 2),
            "avg_fret_shift": round(self.avg_fret_shift, 2),
            "max_fret": self.max_fret,
            "chord_ratio": round(self.chord_ratio, 3),
            "open_note_ratio": round(self.open_note_ratio, 3),
            "string_crossings": self.string_crossings,
        }


def assess_difficulty(
    timed_positions: Sequence[tuple[float, Sequence[FretPosition]]],
    duration_sec: float | None = None,
) -> DifficultyReport:
    """Compute a 0..100 playability score and difficulty tier for a solved fretboard chart."""
    if not timed_positions:
        return DifficultyReport(
            score=0.0,
            tier="Beginner",
            event_count=0,
            notes_per_second=0.0,
            avg_fret_shift=0.0,
            max_fret=0,
            chord_ratio=0.0,
            open_note_ratio=0.0,
            string_crossings=0,
        )

    ordered = sorted(timed_positions, key=lambda item: item[0])
    times = [t for t, _ in ordered]
    span_sec = duration_sec if (duration_sec is not None and duration_sec > 0) else max(1.0, times[-1] - times[0] + 0.5)
    event_count = len(ordered)
    nps = event_count / span_sec

    all_positions = [pos for _, grp in ordered for pos in grp]
    max_fret = max((pos.fret for pos in all_positions), default=0)
    open_ratio = sum(1 for pos in all_positions if pos.fret == 0) / max(1, len(all_positions))
    chord_ratio = sum(1 for _, grp in ordered if len(grp) > 1) / max(1, event_count)

    shifts: list[float] = []
    string_crossings = 0
    prev_center: float | None = None
    prev_string: float | None = None

    for _, grp in ordered:
        if not grp:
            continue
        fretted = [p.fret for p in grp if p.fret > 0]
        center = (sum(fretted) / len(fretted)) if fretted else 0.0
        mean_str = sum(p.string_index for p in grp) / len(grp)
        if prev_center is not None:
            shifts.append(abs(center - prev_center))
        if prev_string is not None and abs(mean_str - prev_string) >= 1.5:
            string_crossings += 1
        prev_center = center
        prev_string = mean_str

    avg_shift = (sum(shifts) / len(shifts)) if shifts else 0.0
    crossing_rate = string_crossings / max(1, event_count)

    raw_score = (
        min(40.0, nps * 7.5)
        + min(25.0, avg_shift * 5.0)
        + min(15.0, max_fret * 0.85)
        + min(12.0, chord_ratio * 24.0)
        + min(8.0, crossing_rate * 20.0)
        - open_ratio * 6.0
    )
    score = max(0.0, min(100.0, raw_score))
    if score < 28.0:
        tier = "Beginner"
    elif score < 55.0:
        tier = "Intermediate"
    elif score < 78.0:
        tier = "Advanced"
    else:
        tier = "Master"

    return DifficultyReport(
        score=score,
        tier=tier,
        event_count=event_count,
        notes_per_second=nps,
        avg_fret_shift=avg_shift,
        max_fret=max_fret,
        chord_ratio=chord_ratio,
        open_note_ratio=open_ratio,
        string_crossings=string_crossings,
    )
