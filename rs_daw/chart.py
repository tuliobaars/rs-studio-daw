"""Song and arrangement chart model, MIDI-to-highway compiler, and JSON serialization."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from rs_daw.instruments import (
    DifficultyReport,
    FretPosition,
    TUNINGS,
    Tuning,
    assess_difficulty,
    detect_chord_name,
    get_tuning,
    lookup_gm_program,
)
from rs_daw.midi import MidiFile, MidiNote, TempoMap

SUSTAIN_THRESHOLD_SEC = 0.42
CHORD_GROUP_TOLERANCE_SEC = 0.025


@dataclass(frozen=True)
class BeatMarker:
    """Single beat line on the 3D highway grid."""

    index: int
    measure: int
    beat_in_measure: int
    tick: int
    time_sec: float
    is_downbeat: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "measure": self.measure,
            "beat_in_measure": self.beat_in_measure,
            "tick": self.tick,
            "time_sec": round(self.time_sec, 4),
            "is_downbeat": self.is_downbeat,
        }


@dataclass(frozen=True)
class ChartSection:
    """Named musical section (Intro, Riff A, Chorus, etc.) for navigation & looping."""

    id: str
    name: str
    start_sec: float
    end_sec: float
    start_measure: int
    end_measure: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "start_sec": round(self.start_sec, 4),
            "end_sec": round(self.end_sec, 4),
            "start_measure": self.start_measure,
            "end_measure": self.end_measure,
        }


@dataclass(frozen=True)
class HighwayNote:
    """Single highway note or chord member placed on a color-coded string lane."""

    id: str
    time_sec: float
    duration_sec: float
    tick: int
    string_index: int
    fret: int
    pitch: int
    velocity: int
    chord_id: str | None = None
    chord_name: str | None = None
    technique: str = "standard"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "time_sec": round(self.time_sec, 4),
            "duration_sec": round(self.duration_sec, 4),
            "tick": self.tick,
            "string_index": self.string_index,
            "fret": self.fret,
            "pitch": self.pitch,
            "velocity": self.velocity,
            "chord_id": self.chord_id,
            "chord_name": self.chord_name,
            "technique": self.technique,
        }


@dataclass(frozen=True)
class ArrangementChart:
    """Playable fretted arrangement (Lead Guitar, Rhythm Guitar, Bass, etc.)."""

    id: str
    name: str
    instrument_family: str
    synth_preset: str
    tuning: Tuning
    track_index: int
    notes: tuple[HighwayNote, ...]
    difficulty: DifficultyReport
    chord_symbols: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "instrument_family": self.instrument_family,
            "synth_preset": self.synth_preset,
            "tuning": self.tuning.to_dict(),
            "track_index": self.track_index,
            "note_count": len(self.notes),
            "notes": [n.to_dict() for n in self.notes],
            "difficulty": self.difficulty.to_dict(),
            "chord_symbols": list(self.chord_symbols),
        }


@dataclass(frozen=True)
class BackingEvent:
    """Lightweight backing/drum note for synchronized offline Web Audio playback."""

    time_sec: float
    duration_sec: float
    pitch: int
    velocity: int
    channel: int
    preset: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_sec": round(self.time_sec, 4),
            "duration_sec": round(self.duration_sec, 4),
            "pitch": self.pitch,
            "velocity": self.velocity,
            "channel": self.channel,
            "preset": self.preset,
        }


@dataclass(frozen=True)
class SongChart:
    """Complete song chart document consumed by the CLI, server API, and HTML5 highway viewer."""

    id: str
    title: str
    artist: str
    bpm: float
    time_signature: tuple[int, int]
    duration_sec: float
    ticks_per_beat: int
    beats: tuple[BeatMarker, ...]
    sections: tuple[ChartSection, ...]
    arrangements: tuple[ArrangementChart, ...]
    backing_events: tuple[BackingEvent, ...] = ()
    description: str = ""
    midi_filename: str = ""
    wav_filename: str = ""

    def get_arrangement(self, arrangement_id: str) -> ArrangementChart:
        for arr in self.arrangements:
            if arr.id == arrangement_id:
                return arr
        raise KeyError(f"Unknown arrangement '{arrangement_id}' in song '{self.id}'")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "description": self.description,
            "bpm": round(self.bpm, 2),
            "time_signature": [self.time_signature[0], self.time_signature[1]],
            "duration_sec": round(self.duration_sec, 4),
            "ticks_per_beat": self.ticks_per_beat,
            "midi_filename": self.midi_filename,
            "wav_filename": self.wav_filename,
            "beats": [b.to_dict() for b in self.beats],
            "sections": [s.to_dict() for s in self.sections],
            "arrangements": [a.to_dict() for a in self.arrangements],
            "backing_events": [e.to_dict() for e in self.backing_events],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target


def build_beat_grid(tmap: TempoMap, total_ticks: int) -> list[BeatMarker]:
    """Generate measure and beat markers spanning [0, total_ticks]."""
    if total_ticks <= 0:
        return [BeatMarker(index=0, measure=1, beat_in_measure=1, tick=0, time_sec=0.0, is_downbeat=True)]

    beats: list[BeatMarker] = []
    tick = 0
    beat_idx = 0
    measure = 1
    beat_in_measure = 1

    while tick <= total_ticks + tmap.ticks_per_beat:
        ts = tmap.time_signature_at_tick(tick)
        step_ticks = max(1, int(round(tmap.ticks_per_beat * (4.0 / ts.denominator))))
        beats.append(
            BeatMarker(
                index=beat_idx,
                measure=measure,
                beat_in_measure=beat_in_measure,
                tick=tick,
                time_sec=tmap.tick_to_seconds(tick),
                is_downbeat=(beat_in_measure == 1),
            )
        )
        beat_idx += 1
        beat_in_measure += 1
        if beat_in_measure > ts.numerator:
            beat_in_measure = 1
            measure += 1
        tick += step_ticks
        if beat_idx > 4096:
            break

    return beats


def _extract_sections(midi: MidiFile, beats: Sequence[BeatMarker], duration_sec: float) -> list[ChartSection]:
    markers = midi.markers()
    if markers:
        sections: list[ChartSection] = []
        for idx, (tick, start_sec, label) in enumerate(markers):
            end_sec = markers[idx + 1][1] if idx + 1 < len(markers) else duration_sec
            start_measure = _measure_at_time(beats, start_sec)
            end_measure = max(start_measure, _measure_at_time(beats, max(start_sec, end_sec - 0.05)))
            sec_id = f"sec_{idx + 1}"
            sections.append(
                ChartSection(
                    id=sec_id,
                    name=label or f"Section {idx + 1}",
                    start_sec=start_sec,
                    end_sec=max(start_sec + 0.1, end_sec),
                    start_measure=start_measure,
                    end_measure=end_measure,
                )
            )
        return sections

    # Auto-segment every 4 measures when no explicit MIDI markers exist
    downbeats = [b for b in beats if b.is_downbeat]
    if not downbeats:
        return [ChartSection(id="sec_1", name="Full Song", start_sec=0.0, end_sec=max(1.0, duration_sec), start_measure=1, end_measure=1)]

    default_names = ("Intro", "Verse", "Chorus", "Bridge", "Solo", "Outro")
    sections = []
    chunk = 4
    for idx, start_pos in enumerate(range(0, len(downbeats), chunk)):
        start_b = downbeats[start_pos]
        if start_pos + chunk < len(downbeats):
            end_b = downbeats[start_pos + chunk]
            end_sec = end_b.time_sec
            end_measure = max(start_b.measure, end_b.measure - 1)
        else:
            end_sec = max(duration_sec, start_b.time_sec + 1.0)
            end_measure = downbeats[-1].measure
        name = default_names[idx] if idx < len(default_names) else f"Section {idx + 1}"
        sections.append(
            ChartSection(
                id=f"sec_{idx + 1}",
                name=name,
                start_sec=start_b.time_sec,
                end_sec=end_sec,
                start_measure=start_b.measure,
                end_measure=end_measure,
            )
        )
    return sections


def _measure_at_time(beats: Sequence[BeatMarker], time_sec: float) -> int:
    measure = 1
    for b in beats:
        if b.time_sec <= time_sec + 1e-4:
            measure = b.measure
        else:
            break
    return measure


def _group_simultaneous_notes(
    notes: Sequence[MidiNote],
    tolerance_sec: float = CHORD_GROUP_TOLERANCE_SEC,
) -> list[list[MidiNote]]:
    if not notes:
        return []
    ordered = sorted(notes, key=lambda n: (n.start_sec, n.pitch))
    groups: list[list[MidiNote]] = [[ordered[0]]]
    for note in ordered[1:]:
        anchor_time = groups[-1][0].start_sec
        if abs(note.start_sec - anchor_time) <= tolerance_sec:
            groups[-1].append(note)
        else:
            groups.append([note])
    return groups


def _infer_track_tuning_and_preset(
    track_name: str,
    programs: Mapping[int, int],
    channels: Sequence[int],
    notes: Sequence[MidiNote],
    override_tuning_id: str | None = None,
) -> tuple[str, Tuning, str]:
    """Return (instrument_family, Tuning, synth_preset) for a melodic MIDI track."""
    lower_name = track_name.lower()
    program = next(iter(programs.values()), 27)
    _, family = lookup_gm_program(program)

    if "bass" in lower_name or family == "bass":
        tuning = get_tuning(override_tuning_id or "bass_4_standard")
        return ("bass", tuning, "bass_finger")

    if override_tuning_id:
        tuning = get_tuning(override_tuning_id)
    else:
        min_pitch = min((n.pitch for n in notes), default=40)
        if "drop d" in lower_name or min_pitch in (38, 39):
            tuning = get_tuning("drop_d" if min_pitch == 38 or "drop" in lower_name else "eb_standard")
        elif "open g" in lower_name:
            tuning = get_tuning("open_g")
        else:
            tuning = get_tuning("e_standard")

    if program in (29, 30) or "drive" in lower_name or "riff" in lower_name:
        preset = "plucked_drive"
    elif program in (24, 25) or "acoustic" in lower_name:
        preset = "plucked_acoustic"
    else:
        preset = "plucked_clean"

    return ("guitar", tuning, preset)


def compile_arrangement(
    midi: MidiFile,
    track_index: int,
    arrangement_id: str | None = None,
    tuning_id: str | None = None,
) -> ArrangementChart:
    """Compile a single melodic MIDI track into a fretboard-solved ArrangementChart."""
    from rs_daw.instruments import solve_fretboard_sequence

    track = midi.tracks[track_index]
    notes = midi.extract_notes(track_index=track_index)
    name = track.resolved_name(track_index)
    family, tuning, preset = _infer_track_tuning_and_preset(
        name, track.programs_used(), track.channels_used(), notes, override_tuning_id=tuning_id
    )

    groups = _group_simultaneous_notes(notes)
    pitch_groups = [[n.pitch for n in grp] for grp in groups]
    solved_groups = solve_fretboard_sequence(pitch_groups, tuning=tuning)

    highway_notes: list[HighwayNote] = []
    timed_positions: list[tuple[float, list[FretPosition]]] = []
    chord_symbols_seen: list[str] = []
    chord_counter = 0
    note_counter = 0

    for grp, positions in zip(groups, solved_groups):
        if not positions:
            continue
        start_sec = grp[0].start_sec
        timed_positions.append((start_sec, positions))

        is_chord = len(positions) > 1
        chord_id: str | None = None
        chord_name: str | None = None
        if is_chord:
            chord_counter += 1
            chord_id = f"ch_{chord_counter}"
            chord_name = detect_chord_name([p.pitch for p in positions])
            if chord_name and chord_name not in chord_symbols_seen:
                chord_symbols_seen.append(chord_name)

        # Match each solved position back to its source MidiNote for duration/velocity
        by_pitch: dict[int, MidiNote] = {tuning.clamp_pitch(n.pitch): n for n in grp}
        for pos in positions:
            note_counter += 1
            src = by_pitch.get(pos.pitch, grp[0])
            dur = src.duration_sec
            if is_chord:
                technique = "power_chord" if (chord_name and chord_name.endswith("5")) else "chord"
            elif pos.fret == 0:
                technique = "open"
            elif dur >= SUSTAIN_THRESHOLD_SEC:
                technique = "sustain"
            elif src.velocity >= 112:
                technique = "accent"
            else:
                technique = "standard"

            highway_notes.append(
                HighwayNote(
                    id=f"n_{note_counter}",
                    time_sec=src.start_sec,
                    duration_sec=dur,
                    tick=src.start_tick,
                    string_index=pos.string_index,
                    fret=pos.fret,
                    pitch=pos.pitch,
                    velocity=src.velocity,
                    chord_id=chord_id,
                    chord_name=chord_name,
                    technique=technique,
                )
            )

    difficulty = assess_difficulty(timed_positions, duration_sec=max(1.0, midi.duration_seconds()))
    arr_id = arrangement_id or f"arr_{track_index}_{family}"

    return ArrangementChart(
        id=arr_id,
        name=name,
        instrument_family=family,
        synth_preset=preset,
        tuning=tuning,
        track_index=track_index,
        notes=tuple(highway_notes),
        difficulty=difficulty,
        chord_symbols=tuple(chord_symbols_seen),
    )


def compile_song_chart(
    midi: MidiFile,
    song_id: str,
    title: str,
    artist: str = "Studio Session Band",
    description: str = "",
    tuning_overrides: Mapping[int, str] | None = None,
    midi_filename: str = "",
    wav_filename: str = "",
) -> SongChart:
    """Compile a full MidiFile into a multi-arrangement SongChart ready for JSON export."""
    tmap = midi.tempo_map()
    total_ticks = midi.duration_ticks()
    duration_sec = max(1.0, midi.duration_seconds())
    beats = build_beat_grid(tmap, total_ticks)
    sections = _extract_sections(midi, beats, duration_sec)
    ts0 = tmap.time_signature_at_tick(0)

    arrangements: list[ArrangementChart] = []
    backing_events: list[BackingEvent] = []

    for idx, track in enumerate(midi.tracks):
        notes = midi.extract_notes(track_index=idx)
        if not notes:
            continue
        channels = track.channels_used()
        programs = track.programs_used()

        if 9 in channels:
            for n in notes:
                backing_events.append(
                    BackingEvent(
                        time_sec=n.start_sec,
                        duration_sec=max(0.05, n.duration_sec),
                        pitch=n.pitch,
                        velocity=n.velocity,
                        channel=9,
                        preset="drum_kit",
                    )
                )
            continue

        program = next(iter(programs.values()), 27)
        _, family = lookup_gm_program(program)
        if family in ("guitar", "bass") or (tuning_overrides and idx in tuning_overrides):
            override = (tuning_overrides or {}).get(idx)
            arr = compile_arrangement(midi, track_index=idx, tuning_id=override)
            arrangements.append(arr)
            for n in notes:
                backing_events.append(
                    BackingEvent(
                        time_sec=n.start_sec,
                        duration_sec=max(0.08, n.duration_sec),
                        pitch=n.pitch,
                        velocity=n.velocity,
                        channel=n.channel,
                        preset=arr.synth_preset,
                    )
                )
        else:
            preset = "saw_lead" if program in (80, 81) else "epiano"
            for n in notes:
                backing_events.append(
                    BackingEvent(
                        time_sec=n.start_sec,
                        duration_sec=max(0.08, n.duration_sec),
                        pitch=n.pitch,
                        velocity=n.velocity,
                        channel=n.channel,
                        preset=preset,
                    )
                )

    backing_events.sort(key=lambda e: (e.time_sec, e.channel, e.pitch))

    return SongChart(
        id=song_id,
        title=title,
        artist=artist,
        bpm=tmap.initial_bpm(),
        time_signature=(ts0.numerator, ts0.denominator),
        duration_sec=duration_sec,
        ticks_per_beat=midi.ticks_per_beat,
        beats=tuple(beats),
        sections=tuple(sections),
        arrangements=tuple(arrangements),
        backing_events=tuple(backing_events),
        description=description,
        midi_filename=midi_filename,
        wav_filename=wav_filename,
    )


def validate_chart_dict(payload: Mapping[str, Any]) -> list[str]:
    """Validate a deserialized song chart dictionary and return a list of error strings."""
    errors: list[str] = []
    required_top = ("id", "title", "bpm", "duration_sec", "beats", "sections", "arrangements")
    for key in required_top:
        if key not in payload:
            errors.append(f"Missing required top-level field: {key}")

    if "bpm" in payload and (not isinstance(payload["bpm"], (int, float)) or payload["bpm"] <= 0):
        errors.append("bpm must be a positive number")
    if "duration_sec" in payload and (
        not isinstance(payload["duration_sec"], (int, float)) or payload["duration_sec"] <= 0
    ):
        errors.append("duration_sec must be a positive number")

    arrangements = payload.get("arrangements")
    if isinstance(arrangements, list):
        for idx, arr in enumerate(arrangements):
            if not isinstance(arr, Mapping):
                errors.append(f"arrangements[{idx}] must be an object")
                continue
            tuning = arr.get("tuning", {})
            str_count = tuning.get("string_count", 0)
            max_fret = tuning.get("max_fret", 22)
            if str_count <= 0:
                errors.append(f"arrangements[{idx}] has invalid tuning.string_count")
                continue
            for n_idx, note in enumerate(arr.get("notes", [])):
                s_idx = note.get("string_index", -1)
                fret = note.get("fret", -1)
                if not (0 <= s_idx < str_count):
                    errors.append(f"arrangements[{idx}].notes[{n_idx}] string_index {s_idx} out of range")
                if not (0 <= fret <= max_fret):
                    errors.append(f"arrangements[{idx}].notes[{n_idx}] fret {fret} out of range")
    else:
        errors.append("arrangements must be a list")

    return errors


def load_chart_json(path: str | Path) -> dict[str, Any]:
    """Load and validate a SongChart JSON file from disk."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = validate_chart_dict(data)
    if errors:
        raise ValueError(f"Invalid chart JSON in {path}: {'; '.join(errors)}")
    return data


def list_supported_tunings() -> list[dict[str, object]]:
    """Return serialized list of all built-in tunings."""
    return [tuning.to_dict() for tuning in TUNINGS.values()]
