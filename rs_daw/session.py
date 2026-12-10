"""Multi-track loop session model: record / overdub / punch, mute / solo, undo / redo, and export.

A ``LoopSession`` is a fixed-length loop (``loop_bars`` bars at one tempo and meter) holding
up to 16 tracks. Each track owns a timbre from the ``TimbreRegistry`` and a list of notes
tagged with the *take* that recorded them, so whole record passes can be removed later.

Recording semantics
-------------------
* Input notes may be given in ``ticks``, ``beats``, or ``seconds`` (relative to loop start).
  Notes recorded on later passes (times beyond the loop) wrap modulo the loop length, and note
  tails are clipped at the loop end, so every note lives inside ``[0, loop_ticks)``.
* Optional quantize-on-record uses the v2 swing/grid quantizer *before* wrapping, so a note
  snapped onto the loop end lands on tick 0.
* Quantizing is non-destructive: every note keeps its raw (as-played) timing next to the timing
  that plays. ``quantize_track`` always quantizes from the raw timing (so changing the groove
  never compounds) and ``restore_timing`` puts the performance back.
* ``overdub`` merges the take into the track (a new note at the same pitch and tick replaces the
  old one; same-pitch overlaps are truncated). ``replace`` clears the track first. ``punch``
  erases existing notes that start inside the punch range, then merges.

Every mutating call is atomic (rolled back on error) and pushes one labelled undo step.
"""

from __future__ import annotations

import copy
import json
import math
import re
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rs_daw.audio import (
    DEFAULT_SAMPLE_RATE,
    AudioBuffer,
    TimbreRegistry,
    _preset_for_track,
    default_timbre_registry,
    render_midi_to_audio,
    soft_limit,
    write_wav,
)
from rs_daw.chart import SongChart, compile_song_chart
from rs_daw.effects import validate_sound
from rs_daw.instruments import get_tuning, note_name_to_midi
from rs_daw.midi import (
    ChannelEvent,
    MetaEvent,
    MidiFile,
    MidiNote,
    MidiTrack,
    TempoMap,
    TimeSignature,
    bpm_to_tempo_us,
    write_midi_file,
)
from rs_daw.quantize import QuantizeReport, QuantizeSettings, quantize_notes

RECORD_MODES = ("overdub", "replace", "punch")
TIME_UNITS = ("ticks", "beats", "seconds")
MAX_TRACKS = 16
MAX_HISTORY = 100
MAX_NOTES_PER_TAKE = 20_000
MAX_LOOP_BARS = 64
DRUM_CHANNEL = 9
FAMILY_DEFAULT_PROGRAM = {"guitar": 27, "bass": 33, "keyboard": 4, "custom": 4, "drums": 0}
FAMILY_DEFAULT_TUNING = {"guitar": "e_standard", "bass": "bass_4_standard"}
SESSION_ID_RE = re.compile(r"^ses_\d{4,}$")
SESSION_FORMAT = "rs-daw-session"
SESSION_FORMAT_VERSION = 1


# ----------------------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------------------
@dataclass
class SessionNote:
    """One note of a track. ``start_tick``/``duration_ticks`` are what plays; the ``raw_*``
    fields keep the performance timing as played (before any quantize), so quantizing is
    non-destructive: every quantize starts from the raw timing, and ``restore_timing`` puts it
    back. Raw fields default to the played position."""

    pitch: int
    start_tick: int
    duration_ticks: int
    velocity: int
    take_id: str
    raw_start_tick: int | None = None
    raw_duration_ticks: int | None = None

    def __post_init__(self) -> None:
        if self.raw_start_tick is None:
            self.raw_start_tick = self.start_tick
        if self.raw_duration_ticks is None:
            self.raw_duration_ticks = self.duration_ticks

    @property
    def end_tick(self) -> int:
        return self.start_tick + self.duration_ticks

    @property
    def is_quantized(self) -> bool:
        return self.start_tick != self.raw_start_tick or self.duration_ticks != self.raw_duration_ticks

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch": self.pitch,
            "start_tick": self.start_tick,
            "duration_ticks": self.duration_ticks,
            "velocity": self.velocity,
            "take_id": self.take_id,
            "raw_start_tick": self.raw_start_tick,
            "raw_duration_ticks": self.raw_duration_ticks,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SessionNote:
        raw_start = payload.get("raw_start_tick")
        raw_dur = payload.get("raw_duration_ticks")
        return cls(
            pitch=int(payload["pitch"]),
            start_tick=int(payload["start_tick"]),
            duration_ticks=int(payload["duration_ticks"]),
            velocity=int(payload["velocity"]),
            take_id=str(payload["take_id"]),
            raw_start_tick=None if raw_start is None else int(raw_start),
            raw_duration_ticks=None if raw_dur is None else int(raw_dur),
        )


@dataclass
class Take:
    id: str
    name: str
    mode: str
    note_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "mode": self.mode, "note_count": self.note_count}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Take:
        return cls(id=str(payload["id"]), name=str(payload["name"]), mode=str(payload["mode"]), note_count=int(payload.get("note_count", 0)))


@dataclass
class SessionTrack:
    id: str
    name: str
    timbre: str
    family: str
    channel: int
    program: int
    gain: float = 0.8
    pan: float = 0.0
    mute: bool = False
    solo: bool = False
    tuning_id: str | None = None
    notes: list[SessionNote] = field(default_factory=list)
    takes: list[Take] = field(default_factory=list)
    sound: dict[str, float] = field(default_factory=dict)  # per-track overrides (rs_daw.effects.SOUND_FIELDS)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "timbre": self.timbre,
            "family": self.family,
            "channel": self.channel,
            "program": self.program,
            "gain": self.gain,
            "pan": self.pan,
            "mute": self.mute,
            "solo": self.solo,
            "tuning_id": self.tuning_id,
            "sound": dict(self.sound),
            "note_count": len(self.notes),
            "quantized_count": sum(1 for n in self.notes if n.is_quantized),
            "takes": [t.to_dict() for t in self.takes],
            "notes": [n.to_dict() for n in self.notes],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SessionTrack:
        return cls(
            id=str(payload["id"]),
            name=str(payload["name"]),
            timbre=str(payload["timbre"]),
            family=str(payload["family"]),
            channel=int(payload["channel"]),
            program=int(payload["program"]),
            gain=float(payload.get("gain", 0.8)),
            pan=float(payload.get("pan", 0.0)),
            mute=bool(payload.get("mute", False)),
            solo=bool(payload.get("solo", False)),
            tuning_id=payload.get("tuning_id"),
            notes=[SessionNote.from_dict(n) for n in payload.get("notes", [])],
            takes=[Take.from_dict(t) for t in payload.get("takes", [])],
            sound=validate_sound(payload.get("sound")),
        )


# ----------------------------------------------------------------------------------------
# Validation helpers
# ----------------------------------------------------------------------------------------
def _require_number(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"'{name}' must be a number, got {value!r}")
    if not (lo <= value <= hi):
        raise ValueError(f"'{name}' must be within [{lo}, {hi}], got {value}")
    return float(value)


def _require_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise ValueError(f"'{name}' must be an integer, got {value!r}")
    if not (lo <= value <= hi):
        raise ValueError(f"'{name}' must be within [{lo}, {hi}], got {value}")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{name}' must be true or false, got {value!r}")
    return value


def _parse_time_signature(value: Any) -> tuple[int, int]:
    if isinstance(value, str):
        parts = value.split("/")
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError(f"time_signature must be like [4, 4] or '4/4', got {value!r}")
    if len(parts) != 2:
        raise ValueError(f"time_signature must have two parts, got {value!r}")
    try:
        num, den = int(parts[0]), int(parts[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid time_signature {value!r}") from exc
    if not (1 <= num <= 32) or den not in (1, 2, 4, 8, 16, 32):
        raise ValueError(f"Unsupported time signature {num}/{den}")
    return num, den


def _parse_pitch(value: Any) -> int:
    if isinstance(value, str):
        return note_name_to_midi(value)
    return _require_int(value, "pitch", 0, 127)


# ----------------------------------------------------------------------------------------
# Session
# ----------------------------------------------------------------------------------------
class LoopSession:
    """A multi-track loop project with record/overdub/punch, mute/solo, undo/redo, and export."""

    def __init__(
        self,
        session_id: str,
        title: str = "Untitled Loop",
        bpm: float = 100.0,
        time_signature: Sequence[int] | str = (4, 4),
        loop_bars: int = 4,
        ticks_per_beat: int = 480,
        registry: TimbreRegistry | None = None,
    ) -> None:
        if not SESSION_ID_RE.match(session_id):
            raise ValueError(f"Invalid session id {session_id!r}")
        self.id = session_id
        self.registry = registry or default_timbre_registry()
        self.title = self._check_title(title)
        self.bpm = _require_number(bpm, "bpm", 20.0, 400.0)
        self.time_signature = _parse_time_signature(time_signature)
        self.loop_bars = _require_int(loop_bars, "loop_bars", 1, MAX_LOOP_BARS)
        self.ticks_per_beat = _require_int(ticks_per_beat, "ticks_per_beat", 24, 3840)
        self.tracks: list[SessionTrack] = []
        self.revision = 0
        self._next_track = 1
        self._next_take = 1
        self._undo: list[tuple[str, dict[str, Any]]] = []
        self._redo: list[tuple[str, dict[str, Any]]] = []
        self._depth = 0  # nesting level of _mutation (only the outermost one snapshots)

    # -- derived timing -----------------------------------------------------------------
    @property
    def beats_per_bar(self) -> float:
        num, den = self.time_signature
        return num * 4.0 / den

    @property
    def bar_ticks(self) -> int:
        num, den = self.time_signature
        return num * 4 * self.ticks_per_beat // den

    @property
    def loop_ticks(self) -> int:
        return self.loop_bars * self.bar_ticks

    @property
    def loop_seconds(self) -> float:
        return self.loop_ticks / self.ticks_per_beat * 60.0 / self.bpm

    def tempo_map(self) -> TempoMap:
        num, den = self.time_signature
        return TempoMap(
            self.ticks_per_beat,
            [(0, bpm_to_tempo_us(self.bpm))],
            [TimeSignature(tick=0, numerator=num, denominator=den)],
        )

    # -- lookup -------------------------------------------------------------------------
    def get_track(self, track_id: str) -> SessionTrack:
        for track in self.tracks:
            if track.id == track_id:
                return track
        raise KeyError(f"Unknown track {track_id!r} in session {self.id}")

    def audible_tracks(self) -> list[SessionTrack]:
        """Unmuted tracks; if any track is soloed, only unmuted soloed tracks."""
        soloed = any(t.solo for t in self.tracks)
        return [t for t in self.tracks if not t.mute and (t.solo or not soloed)]

    # -- undo / redo ----------------------------------------------------------------------
    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def _state(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "bpm": self.bpm,
            "time_signature": self.time_signature,
            "loop_bars": self.loop_bars,
            "next_track": self._next_track,
            "next_take": self._next_take,
            "tracks": copy.deepcopy(self.tracks),
        }

    def _restore(self, state: Mapping[str, Any]) -> None:
        self.title = state["title"]
        self.bpm = state["bpm"]
        self.time_signature = state["time_signature"]
        self.loop_bars = state["loop_bars"]
        self._next_track = state["next_track"]
        self._next_take = state["next_take"]
        # Restore in place: tracks that exist on both sides keep their object identity, so
        # references held by callers stay valid across rollbacks, undo, and redo.
        live = {t.id: t for t in self.tracks}
        restored: list[SessionTrack] = []
        for snapshot in copy.deepcopy(state["tracks"]):
            current = live.get(snapshot.id)
            if current is None:
                restored.append(snapshot)
            else:
                current.__dict__.update(snapshot.__dict__)
                restored.append(current)
        self.tracks = restored

    @contextmanager
    def _mutation(self, label: str) -> Iterator[None]:
        """Atomic edit: roll back on error, otherwise push one undo step and bump the revision.

        Re-entrant: edits nested inside another edit (e.g. ``import_midi`` adding tracks and
        recording takes) join the outer edit, so the whole operation is a single undo step.
        """
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        before = self._state()
        self._depth = 1
        try:
            yield
        except BaseException:
            self._restore(before)
            raise
        finally:
            self._depth = 0
        self._undo.append((label, before))
        del self._undo[:-MAX_HISTORY]
        self._redo.clear()
        self.revision += 1

    def undo(self) -> str:
        if not self._undo:
            raise ValueError("Nothing to undo")
        label, state = self._undo.pop()
        self._redo.append((label, self._state()))
        self._restore(state)
        self.revision += 1
        return label

    def redo(self) -> str:
        if not self._redo:
            raise ValueError("Nothing to redo")
        label, state = self._redo.pop()
        self._undo.append((label, self._state()))
        self._restore(state)
        self.revision += 1
        return label

    # -- session settings -----------------------------------------------------------------
    @staticmethod
    def _check_title(title: Any) -> str:
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise ValueError("'title' must be a non-empty string of at most 120 characters")
        return title.strip()

    def update_settings(
        self,
        title: str | None = None,
        bpm: float | None = None,
        time_signature: Sequence[int] | str | None = None,
        loop_bars: int | None = None,
    ) -> None:
        """Change title/tempo/meter/length. Shrinking the loop drops or clips notes beyond the new end."""
        with self._mutation("Edit session settings"):
            if title is not None:
                self.title = self._check_title(title)
            if bpm is not None:
                self.bpm = _require_number(bpm, "bpm", 20.0, 400.0)
            if time_signature is not None:
                self.time_signature = _parse_time_signature(time_signature)
            if loop_bars is not None:
                self.loop_bars = _require_int(loop_bars, "loop_bars", 1, MAX_LOOP_BARS)
            end = self.loop_ticks
            for track in self.tracks:
                kept = []
                for note in track.notes:
                    if note.start_tick < end:
                        note.duration_ticks = max(1, min(note.duration_ticks, end - note.start_tick))
                        if note.raw_start_tick >= end:  # type: ignore[operator]
                            note.raw_start_tick, note.raw_duration_ticks = note.start_tick, note.duration_ticks
                        else:
                            note.raw_duration_ticks = max(1, min(note.raw_duration_ticks, end - note.raw_start_tick))  # type: ignore[operator,type-var]
                        kept.append(note)
                track.notes = kept
                self._refresh_takes(track)

    # -- tracks -------------------------------------------------------------------------
    def _patch(self, timbre: Any) -> Any:
        """Resolve a timbre id from user input (unknown ids are a ValueError, i.e. a bad request)."""
        if not isinstance(timbre, str):
            raise ValueError("'timbre' must be a timbre id string")
        if not self.registry.has_patch(timbre):
            raise ValueError(f"Unknown timbre {timbre!r}")
        return self.registry.get_patch(timbre)

    def _family_for(self, timbre: str) -> str:
        family = self._patch(timbre).family
        return "keyboard" if family == "custom" else family

    def _default_program(self, timbre: str, family: str) -> int:
        patch = self._patch(timbre)
        if family != "drums" and patch.gm_program is not None:
            return patch.gm_program
        return FAMILY_DEFAULT_PROGRAM[family]

    def _free_channel(self, exclude_track: SessionTrack | None = None) -> int:
        used = {t.channel for t in self.tracks if t is not exclude_track}
        for ch in range(16):
            if ch != DRUM_CHANNEL and ch not in used:
                return ch
        raise ValueError("No free MIDI channel left (15 melodic tracks maximum)")

    def _check_tuning(self, tuning_id: str | None, family: str) -> str | None:
        if family not in FAMILY_DEFAULT_TUNING:
            return None
        if tuning_id is None:
            return FAMILY_DEFAULT_TUNING[family]
        try:
            tuning = get_tuning(tuning_id)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Unknown tuning {tuning_id!r}") from exc
        if tuning.instrument_type != family:
            raise ValueError(f"Tuning {tuning_id!r} is for {tuning.instrument_type}, not {family}")
        return tuning_id

    def add_track(
        self,
        name: str | None = None,
        timbre: str = "plucked_clean",
        tuning_id: str | None = None,
        gain: float = 0.8,
        pan: float = 0.0,
        program: int | None = None,
    ) -> SessionTrack:
        with self._mutation("Add track"):
            if len(self.tracks) >= MAX_TRACKS:
                raise ValueError(f"A session holds at most {MAX_TRACKS} tracks")
            patch = self._patch(timbre)
            family = self._family_for(timbre)
            track_name = name if name is not None else f"{patch.name} {self._next_track}"
            if not isinstance(track_name, str) or not track_name.strip() or len(track_name) > 80:
                raise ValueError("'name' must be a non-empty string of at most 80 characters")
            track = SessionTrack(
                id=f"trk_{self._next_track}",
                name=track_name.strip(),
                timbre=timbre,
                family=family,
                channel=DRUM_CHANNEL if family == "drums" else self._free_channel(),
                program=_require_int(program, "program", 0, 127) if program is not None else self._default_program(timbre, family),
                gain=_require_number(gain, "gain", 0.0, 2.0),
                pan=_require_number(pan, "pan", -1.0, 1.0),
                tuning_id=self._check_tuning(tuning_id, family),
            )
            self._next_track += 1
            self.tracks.append(track)
        return track

    TRACK_FIELDS = ("name", "timbre", "gain", "pan", "mute", "solo", "tuning_id", "program", "sound")

    def update_track(self, track_id: str, **changes: Any) -> SessionTrack:
        if not changes:
            raise ValueError("No track fields to update")
        unknown = set(changes) - set(self.TRACK_FIELDS)
        if unknown:
            raise ValueError(f"Unknown track field(s): {sorted(unknown)}")
        labels = {"mute": "Mute track", "solo": "Solo track"}
        label = labels[next(iter(changes))] if len(changes) == 1 and next(iter(changes)) in labels else "Edit track"
        with self._mutation(label):
            track = self.get_track(track_id)
            if "name" in changes:
                name = changes["name"]
                if not isinstance(name, str) or not name.strip() or len(name) > 80:
                    raise ValueError("'name' must be a non-empty string of at most 80 characters")
                track.name = name.strip()
            if "timbre" in changes:
                timbre = changes["timbre"]
                family = self._family_for(timbre)
                if family != track.family:
                    track.channel = DRUM_CHANNEL if family == "drums" else self._free_channel(exclude_track=track)
                    track.tuning_id = self._check_tuning(None, family)
                    track.family = family
                track.program = self._default_program(timbre, family)
                track.timbre = timbre
            if "gain" in changes:
                track.gain = _require_number(changes["gain"], "gain", 0.0, 2.0)
            if "pan" in changes:
                track.pan = _require_number(changes["pan"], "pan", -1.0, 1.0)
            if "mute" in changes:
                track.mute = _require_bool(changes["mute"], "mute")
            if "solo" in changes:
                track.solo = _require_bool(changes["solo"], "solo")
            if "tuning_id" in changes:
                track.tuning_id = self._check_tuning(changes["tuning_id"], track.family)
            if "program" in changes:
                track.program = _require_int(changes["program"], "program", 0, 127)
            if "sound" in changes:
                # Replaces the whole override set; {} or null resets to the instrument's own sound.
                track.sound = validate_sound(changes["sound"])
        return track

    def remove_track(self, track_id: str) -> None:
        with self._mutation("Remove track"):
            self.tracks.remove(self.get_track(track_id))

    # -- recording ----------------------------------------------------------------------
    def _to_ticks(self, value: Any, units: str, name: str) -> int:
        number = _require_number(value, name, 0.0, 1e9)
        if units == "ticks":
            return int(round(number))
        if units == "beats":
            return int(round(number * self.ticks_per_beat))
        return int(round(number * self.bpm / 60.0 * self.ticks_per_beat))

    def _parse_input_notes(self, notes: Iterable[Any], units: str) -> list[tuple[int, int, int, int]]:
        return [note[:4] for note in self._parse_note_list(notes, units, allow_take_id=False)]  # type: ignore[misc]

    def _parse_note_list(
        self, notes: Iterable[Any], units: str, allow_take_id: bool
    ) -> list[tuple[int, int, int, int, str | None, int | None, int | None]]:
        """Parse notes; with ``allow_take_id`` (editor saves) notes may also carry ``take_id``
        and their raw (pre-quantize) timing as ``raw_start``/``raw_duration`` in ``units``."""
        if units not in TIME_UNITS:
            raise ValueError(f"'units' must be one of {list(TIME_UNITS)}, got {units!r}")
        if isinstance(notes, (str, bytes)) or not isinstance(notes, Iterable):
            raise ValueError("'notes' must be a list")
        allowed = {"pitch", "start", "duration", "velocity"} | (
            {"take_id", "raw_start", "raw_duration"} if allow_take_id else set()
        )
        parsed: list[tuple[int, int, int, int, str | None, int | None, int | None]] = []
        for idx, raw in enumerate(notes):
            take_id: str | None = None
            raw_start: Any = None
            raw_duration: Any = None
            if isinstance(raw, Mapping):
                unknown = set(raw) - allowed
                if unknown:
                    raise ValueError(f"Note #{idx}: unknown field(s) {sorted(unknown)}")
                if "pitch" not in raw or "start" not in raw or "duration" not in raw:
                    raise ValueError(f"Note #{idx}: 'pitch', 'start', and 'duration' are required")
                pitch, start, duration, velocity = raw["pitch"], raw["start"], raw["duration"], raw.get("velocity", 100)
                take_id = raw.get("take_id")
                raw_start, raw_duration = raw.get("raw_start"), raw.get("raw_duration")
                if take_id is not None and not isinstance(take_id, str):
                    raise ValueError(f"Note #{idx}: 'take_id' must be a string")
            elif isinstance(raw, (list, tuple)) and len(raw) in (3, 4):
                pitch, start, duration = raw[0], raw[1], raw[2]
                velocity = raw[3] if len(raw) == 4 else 100
            else:
                raise ValueError(f"Note #{idx}: expected an object or [pitch, start, duration(, velocity)]")
            try:
                if _require_number(duration, "duration", 0.0, 1e9) <= 0:
                    raise ValueError("'duration' must be positive")
                start_tick = self._to_ticks(start, units, "start")
                dur_ticks = max(1, self._to_ticks(duration, units, "duration"))
                raw_start_tick = None if raw_start is None else self._to_ticks(raw_start, units, "raw_start")
                raw_dur_ticks = None
                if raw_duration is not None:
                    if _require_number(raw_duration, "raw_duration", 0.0, 1e9) <= 0:
                        raise ValueError("'raw_duration' must be positive")
                    raw_dur_ticks = max(1, self._to_ticks(raw_duration, units, "raw_duration"))
                parsed.append(
                    (
                        _parse_pitch(pitch),
                        start_tick,
                        dur_ticks,
                        _require_int(velocity, "velocity", 1, 127),
                        take_id,
                        raw_start_tick,
                        raw_dur_ticks,
                    )
                )
            except ValueError as exc:
                raise ValueError(f"Note #{idx}: {exc}") from exc
            if len(parsed) > MAX_NOTES_PER_TAKE:
                raise ValueError(f"A take holds at most {MAX_NOTES_PER_TAKE} notes")
        return parsed

    def _wrap(self, start: int, duration: int) -> tuple[int, int]:
        start %= self.loop_ticks
        return start, max(1, min(duration, self.loop_ticks - start))

    @staticmethod
    def _normalize(notes: list[SessionNote]) -> list[SessionNote]:
        """Later notes win at identical (pitch, start); same-pitch overlaps are truncated."""
        by_key: dict[tuple[int, int], SessionNote] = {}
        for note in notes:
            by_key[(note.pitch, note.start_tick)] = note
        ordered = sorted(by_key.values(), key=lambda n: (n.start_tick, n.pitch))
        last_by_pitch: dict[int, SessionNote] = {}
        for note in ordered:
            prev = last_by_pitch.get(note.pitch)
            if prev is not None and prev.end_tick > note.start_tick:
                prev.duration_ticks = note.start_tick - prev.start_tick
            last_by_pitch[note.pitch] = note
        return ordered

    @staticmethod
    def _refresh_takes(track: SessionTrack) -> None:
        counts: dict[str, int] = {}
        for note in track.notes:
            counts[note.take_id] = counts.get(note.take_id, 0) + 1
        track.takes = [t for t in track.takes if counts.get(t.id)]
        for take in track.takes:
            take.note_count = counts[take.id]

    def record(
        self,
        track_id: str,
        notes: Iterable[Any],
        mode: str = "overdub",
        units: str = "beats",
        quantize: QuantizeSettings | Mapping[str, Any] | None = None,
        take_name: str | None = None,
        punch_range: Sequence[float] | None = None,
    ) -> Take:
        """Record one take into a track (see module docstring for mode semantics)."""
        if mode not in RECORD_MODES:
            raise ValueError(f"'mode' must be one of {list(RECORD_MODES)}, got {mode!r}")
        if punch_range is not None and mode != "punch":
            raise ValueError("'punch_range' is only valid with mode='punch'")
        settings = QuantizeSettings(**quantize) if isinstance(quantize, Mapping) else quantize
        with self._mutation({"overdub": "Overdub", "replace": "Record (replace)", "punch": "Punch-in"}[mode]):
            track = self.get_track(track_id)
            raw = self._parse_input_notes(notes, units)
            if not raw:
                raise ValueError("A take needs at least one note")
            # (pitch, start, duration, velocity, raw_start, raw_duration): the played timing is
            # kept as the raw timing, so quantize-on-record stays reversible.
            played = [(p, s, d, v, s, d) for p, s, d, v in raw]
            if settings is not None:
                tmap = self.tempo_map()
                as_midi = [
                    MidiNote(p, v, s, s + d, tmap.tick_to_seconds(s), tmap.tick_to_seconds(s + d), track.channel, idx)
                    for idx, (p, s, d, v) in enumerate(raw)
                ]
                quantized, _ = quantize_notes(as_midi, tmap, settings)
                played = [
                    (n.pitch, n.start_tick, max(1, n.duration_ticks), n.velocity, raw[n.track_index][1], raw[n.track_index][2])
                    for n in quantized
                ]

            take = Take(id=f"take_{self._next_take}", name="", mode=mode)
            self._next_take += 1
            take.name = take_name.strip() if isinstance(take_name, str) and take_name.strip() else f"Take {take.id[5:]}"
            new_notes = []
            for pitch, start, dur, vel, raw_start, raw_dur in played:
                w_start, w_dur = self._wrap(start, dur)
                r_start, r_dur = self._wrap(raw_start, raw_dur)
                new_notes.append(SessionNote(pitch, w_start, w_dur, vel, take.id, r_start, r_dur))

            if mode == "replace":
                track.notes = []
            elif mode == "punch":
                if punch_range is not None:
                    if len(punch_range) != 2:
                        raise ValueError("'punch_range' must be [start, end]")
                    p0 = self._to_ticks(punch_range[0], units, "punch start")
                    p1 = self._to_ticks(punch_range[1], units, "punch end")
                    if not (0 <= p0 < p1 <= self.loop_ticks):
                        raise ValueError(f"punch_range must satisfy 0 <= start < end <= loop length ({self.loop_ticks} ticks)")
                else:
                    p0 = min(n.start_tick for n in new_notes)
                    p1 = max(n.end_tick for n in new_notes)
                track.notes = [n for n in track.notes if not (p0 <= n.start_tick < p1)]

            track.takes.append(take)
            track.notes = self._normalize([*track.notes, *new_notes])  # new notes win (pitch, tick) ties
            self._refresh_takes(track)
        return take

    def set_notes(self, track_id: str, notes: Iterable[Any], units: str = "ticks") -> Take | None:
        """Replace a track's notes wholesale (the piano-roll editor's save), as one undo step.

        Notes may carry the ``take_id`` of an existing take on the track; notes without one are
        grouped into a single new "Edit" take. Returns that take, or ``None`` if none was needed.
        An empty list clears the track.
        """
        with self._mutation("Edit notes"):
            track = self.get_track(track_id)
            known = {t.id for t in track.takes}
            parsed = self._parse_note_list(notes, units, allow_take_id=True)
            if len(parsed) > MAX_NOTES_PER_TAKE:
                raise ValueError(f"A track edit holds at most {MAX_NOTES_PER_TAKE} notes")
            edit_take: Take | None = None
            rebuilt: list[SessionNote] = []
            for idx, (pitch, start, dur, vel, take_id, raw_start, raw_dur) in enumerate(parsed):
                if take_id is not None and take_id not in known:
                    raise ValueError(f"Note #{idx}: unknown take {take_id!r} on track {track_id!r}")
                if take_id is None:
                    if edit_take is None:
                        edit_take = Take(id=f"take_{self._next_take}", name="Edit", mode="edit")
                        self._next_take += 1
                    take_id = edit_take.id
                w_start, w_dur = self._wrap(start, dur)
                if raw_start is None and raw_dur is None:
                    r_start, r_dur = w_start, w_dur  # an edited/new note: its new position is its raw timing
                else:
                    r_start, r_dur = self._wrap(
                        start if raw_start is None else raw_start, dur if raw_dur is None else raw_dur
                    )
                rebuilt.append(SessionNote(pitch, w_start, w_dur, vel, take_id, r_start, r_dur))
            if edit_take is not None:
                track.takes.append(edit_take)
            track.notes = self._normalize(rebuilt)
            self._refresh_takes(track)
        return edit_take

    def clear_track(self, track_id: str) -> None:
        with self._mutation("Clear track"):
            track = self.get_track(track_id)
            track.notes = []
            track.takes = []

    def delete_take(self, track_id: str, take_id: str) -> None:
        with self._mutation("Delete take"):
            track = self.get_track(track_id)
            if not any(t.id == take_id for t in track.takes):
                raise KeyError(f"Unknown take {take_id!r} on track {track_id!r}")
            track.notes = [n for n in track.notes if n.take_id != take_id]
            self._refresh_takes(track)

    def quantize_track(self, track_id: str, settings: QuantizeSettings | Mapping[str, Any]) -> QuantizeReport:
        """Quantize a track non-destructively: notes are snapped *from their raw timing*.

        Re-quantizing with other settings never compounds (it always starts from the performance),
        and ``restore_timing`` undoes every quantize. Same-pitch notes that snap onto one tick
        merge (the survivor keeps its own raw timing); undo brings merged notes back.
        """
        settings = QuantizeSettings(**settings) if isinstance(settings, Mapping) else settings
        with self._mutation("Quantize track"):
            track = self.get_track(track_id)
            tmap = self.tempo_map()
            source = list(track.notes)
            as_midi = [
                MidiNote(
                    n.pitch,
                    n.velocity,
                    n.raw_start_tick,  # type: ignore[arg-type]
                    n.raw_start_tick + n.raw_duration_ticks,  # type: ignore[operator]
                    0.0,
                    0.0,
                    track.channel,
                    idx,
                )
                for idx, n in enumerate(source)
            ]
            quantized, report = quantize_notes(as_midi, tmap, settings)
            # quantize_notes sorts and may merge; recover each survivor's take via its original index
            rebuilt = []
            for q in quantized:
                src = source[q.track_index]
                start, dur = self._wrap(q.start_tick, max(1, q.duration_ticks))
                rebuilt.append(
                    SessionNote(q.pitch, start, dur, q.velocity, src.take_id, src.raw_start_tick, src.raw_duration_ticks)
                )
            track.notes = self._normalize(rebuilt)
            self._refresh_takes(track)
        return report

    def restore_timing(self, track_id: str) -> int:
        """Put every note of a track back on its raw (as-played) timing; returns notes moved."""
        with self._mutation("Restore timing"):
            track = self.get_track(track_id)
            moved = 0
            rebuilt = []
            for n in track.notes:
                if n.is_quantized:
                    moved += 1
                rebuilt.append(
                    SessionNote(n.pitch, n.raw_start_tick, n.raw_duration_ticks, n.velocity, n.take_id, n.raw_start_tick, n.raw_duration_ticks)  # type: ignore[arg-type]
                )
            track.notes = self._normalize(rebuilt)
            self._refresh_takes(track)
        return moved

    def add_loop_track(
        self,
        loop_id: str,
        transpose: int = 0,
        instrument: str | None = None,
        name: str | None = None,
        gain: float = 0.8,
        pan: float = 0.0,
        fit_loop: bool = True,
    ) -> SessionTrack:
        """Add a library riff/loop as a new track (one undo step).

        The riff plays on its own instrument unless ``instrument`` names another timbre. It is
        tiled across the loop; with ``fit_loop`` a riff longer than the loop extends it.
        """
        from rs_daw.library import load_library, riff_notes

        library = load_library()
        try:
            riff = library.get(loop_id)
        except KeyError as exc:
            raise ValueError(f"Unknown loop {loop_id!r}") from exc
        if riff["engine"] != "pattern":
            raise ValueError(f"{loop_id!r} is an instrument, not a loop")
        transpose = _require_int(transpose, "transpose", -24, 24)
        pattern = riff["pattern"]
        with self._mutation("Add loop"):
            riff_beats = float(pattern.get("bars", 1)) * float(pattern.get("beats", 4))
            if fit_loop:
                needed = max(1, math.ceil(riff_beats * self.ticks_per_beat / self.bar_ticks - 1e-9))
                if needed > MAX_LOOP_BARS:
                    raise ValueError(f"Loop is {needed} bars long; the maximum is {MAX_LOOP_BARS}")
                self.loop_bars = max(self.loop_bars, needed)
            track = self.add_track(
                name=name if name is not None else riff["name"],
                timbre=instrument or pattern["preset"],
                gain=gain,
                pan=pan,
            )
            notes = riff_notes(riff, self.loop_ticks / self.ticks_per_beat, transpose=transpose, beats_per_bar=self.beats_per_bar)
            if not notes:
                raise ValueError(f"Loop {loop_id!r} produced no playable notes")
            self.record(track.id, notes, units="beats", take_name=riff["name"])
        return track

    def import_midi(
        self,
        midi: MidiFile,
        timbres: Mapping[int, str] | None = None,
        tuning_ids: Mapping[int, str] | None = None,
        names: Mapping[int, str] | None = None,
        fit_loop: bool = True,
        take_name: str = "Import",
    ) -> list[SessionTrack]:
        """Create one track per note-bearing MIDI track (one undo step); ticks are rescaled."""
        with self._mutation("Import MIDI"):
            sources = [(i, midi.extract_notes(track_index=i)) for i in range(len(midi.tracks))]
            sources = [(i, notes) for i, notes in sources if notes]
            if not sources:
                raise ValueError("MIDI file contains no notes")
            scale = self.ticks_per_beat / midi.ticks_per_beat
            if fit_loop:
                end = max(round(n.end_tick * scale) for _, notes in sources for n in notes)
                needed = max(1, math.ceil(end / self.bar_ticks))
                if needed > MAX_LOOP_BARS:
                    raise ValueError(f"MIDI is {needed} bars long; the loop maximum is {MAX_LOOP_BARS}")
                self.loop_bars = max(self.loop_bars, needed)
            created: list[SessionTrack] = []
            for idx, notes in sources:
                src = midi.tracks[idx]
                default_timbre, _, _ = _preset_for_track(src.programs_used(), src.channels_used())
                timbre = (timbres or {}).get(idx, default_timbre)
                track = self.add_track(
                    name=(names or {}).get(idx, src.resolved_name(idx)),
                    timbre=timbre,
                    tuning_id=(tuning_ids or {}).get(idx),
                )
                payload = [(n.pitch, n.start_tick * scale, max(1.0, n.duration_ticks * scale), n.velocity) for n in notes]
                self.record(track.id, payload, mode="overdub", units="ticks", take_name=take_name)
                created.append(track)
        return created

    # -- export -------------------------------------------------------------------------
    def export_tracks(self, include_muted: bool = False) -> list[SessionTrack]:
        return list(self.tracks) if include_muted else self.audible_tracks()

    def to_midi(self, loops: int = 1, include_muted: bool = False) -> MidiFile:
        """SMF format 1: conductor (tempo, meter, one marker per loop pass) + one track per exported track."""
        loops = _require_int(loops, "loops", 1, 64)
        num, den = self.time_signature
        total = self.loop_ticks * loops
        conductor_events: list[Any] = [
            MetaEvent.track_name(0, self.title),
            MetaEvent.set_tempo(0, bpm=self.bpm),
            MetaEvent.make_time_signature(0, numerator=num, denominator=den),
        ]
        for k in range(loops):
            conductor_events.append(MetaEvent.marker(k * self.loop_ticks, f"Loop {k + 1}"))
        conductor_events.append(MetaEvent.end_of_track(total))  # file length == loop length x passes
        tracks = [MidiTrack(events=conductor_events, name="Conductor")]

        for track in self.export_tracks(include_muted):
            events: list[Any] = [MetaEvent.track_name(0, track.name)]
            if track.channel != DRUM_CHANNEL:
                events.append(ChannelEvent.program_change(0, track.channel, track.program))
            for k in range(loops):
                offset = k * self.loop_ticks
                for note in track.notes:
                    events.append(ChannelEvent.note_on(offset + note.start_tick, track.channel, note.pitch, note.velocity))
                    events.append(ChannelEvent.note_off(offset + note.end_tick, track.channel, note.pitch, 0))
            events.sort(key=lambda ev: ev.tick)
            tracks.append(MidiTrack(events=events, name=track.name))
        return MidiFile(format=1, ticks_per_beat=self.ticks_per_beat, tracks=tracks)

    def render_audio(
        self,
        loops: int = 1,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        include_muted: bool = False,
        seamless: bool = True,
        render_info: dict[str, Any] | None = None,
    ) -> AudioBuffer:
        """Render with each track's timbre, sound overrides, gain, and pan.

        ``seamless`` folds the release tail past the loop end back onto the start, so the WAV is
        exactly ``loops`` x loop length and loops without a click or gap. ``render_info`` receives
        which library tracks played real samples (see ``render_midi_to_audio``).
        """
        _require_int(sample_rate, "sample_rate", 8000, 96000)
        exported = self.export_tracks(include_muted)
        midi = self.to_midi(loops=loops, include_muted=include_muted)
        presets = {i + 1: t.timbre for i, t in enumerate(exported)}
        mix = {i + 1: (t.gain, t.pan) for i, t in enumerate(exported)}
        sound = {i + 1: t.sound for i, t in enumerate(exported) if t.sound}
        buf = render_midi_to_audio(
            midi,
            sample_rate=sample_rate,
            track_presets=presets,
            registry=self.registry,
            track_mix=mix,
            track_sound=sound,
            render_info=render_info,
        )
        length = int(round(self.loop_seconds * loops * sample_rate))
        if not buf.left:
            return AudioBuffer(sample_rate, [0.0] * length, [0.0] * length)
        if not seamless:
            return buf
        assert buf.right is not None
        out_l = buf.left[:length] + [0.0] * max(0, length - len(buf.left))
        out_r = buf.right[:length] + [0.0] * max(0, length - len(buf.right))
        for i in range(length, len(buf.left)):
            j = (i - length) % length
            out_l[j] = soft_limit(out_l[j] + buf.left[i])
            out_r[j] = soft_limit(out_r[j] + buf.right[i])
        return AudioBuffer(sample_rate, out_l, out_r)

    def tuning_overrides(self, include_muted: bool = False) -> dict[int, str]:
        return {
            i + 1: t.tuning_id
            for i, t in enumerate(self.export_tracks(include_muted))
            if t.tuning_id is not None and t.family in FAMILY_DEFAULT_TUNING and t.notes
        }

    def to_chart(self, loops: int = 1, include_muted: bool = False) -> SongChart:
        midi = self.to_midi(loops=loops, include_muted=include_muted)
        return compile_song_chart(
            midi,
            song_id=self.id,
            title=self.title,
            artist="RS Studio Session",
            description=f"{self.loop_bars}-bar loop at {self.bpm:g} BPM",
            tuning_overrides=self.tuning_overrides(include_muted),
            midi_filename=f"{self.id}.mid",
            wav_filename=f"{self.id}.wav",
        )

    def export(
        self,
        directory: str | Path,
        formats: Sequence[str] = ("mid", "wav", "chart"),
        loops: int = 1,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        include_muted: bool = False,
    ) -> dict[str, Path]:
        """Write ``<session_id>.mid`` / ``.wav`` / ``.chart.json`` into ``directory``."""
        unknown = set(formats) - {"mid", "wav", "chart"}
        if unknown or not formats:
            raise ValueError(f"formats must be a non-empty subset of ['mid', 'wav', 'chart'], got {list(formats)}")
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        written: dict[str, Path] = {}
        if "mid" in formats:
            written["mid"] = write_midi_file(self.to_midi(loops, include_muted), out / f"{self.id}.mid")
        if "wav" in formats:
            written["wav"] = write_wav(self.render_audio(loops, sample_rate, include_muted), out / f"{self.id}.wav")
        if "chart" in formats:
            written["chart"] = self.to_chart(loops, include_muted).save_json(out / f"{self.id}.chart.json")
        return written

    # -- serialization --------------------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "bpm": self.bpm,
            "time_signature": list(self.time_signature),
            "loop_bars": self.loop_bars,
            "track_count": len(self.tracks),
            "note_count": sum(len(t.notes) for t in self.tracks),
            "revision": self.revision,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": SESSION_FORMAT,
            "format_version": SESSION_FORMAT_VERSION,
            **self.summary(),
            "ticks_per_beat": self.ticks_per_beat,
            "beats_per_bar": self.beats_per_bar,
            "loop_ticks": self.loop_ticks,
            "loop_seconds": round(self.loop_seconds, 6),
            "next_track": self._next_track,
            "next_take": self._next_take,
            "history": {
                "can_undo": self.can_undo,
                "can_redo": self.can_redo,
                "undo_label": self._undo[-1][0] if self._undo else None,
                "redo_label": self._redo[-1][0] if self._redo else None,
            },
            "tracks": [t.to_dict() for t in self.tracks],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], registry: TimbreRegistry | None = None) -> LoopSession:
        if payload.get("format") != SESSION_FORMAT:
            raise ValueError("Not an RS Studio session document")
        if int(payload.get("format_version", 0)) > SESSION_FORMAT_VERSION:
            raise ValueError(f"Session format version {payload['format_version']} is newer than supported")
        session = cls(
            session_id=payload["id"],
            title=payload["title"],
            bpm=payload["bpm"],
            time_signature=payload["time_signature"],
            loop_bars=payload["loop_bars"],
            ticks_per_beat=payload.get("ticks_per_beat", 480),
            registry=registry,
        )
        session.tracks = [SessionTrack.from_dict(t) for t in payload.get("tracks", [])]
        session.revision = int(payload.get("revision", 0))
        session._next_track = int(payload.get("next_track", len(session.tracks) + 1))
        session._next_take = int(payload.get("next_take", 1))
        return session

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)  # atomic on POSIX and Windows
        return target

    @classmethod
    def load(cls, path: str | Path, registry: TimbreRegistry | None = None) -> LoopSession:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")), registry=registry)

    def clone(self) -> LoopSession:
        """Detached copy (without undo history) — safe to render outside the store lock."""
        return LoopSession.from_dict(self.to_dict(), registry=self.registry)


# ----------------------------------------------------------------------------------------
# Store (used by the HTTP server)
# ----------------------------------------------------------------------------------------
class SessionStore:
    """Thread-safe in-memory session registry with optional JSON persistence.

    Undo history lives in memory only; persisted files hold the current state.
    """

    def __init__(self, storage_dir: str | Path | None = None, registry: TimbreRegistry | None = None) -> None:
        self.registry = registry or default_timbre_registry()
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self.lock = threading.RLock()
        self._sessions: dict[str, LoopSession] = {}
        self._counter = 0
        if self.storage_dir is not None and self.storage_dir.is_dir():
            for path in sorted(self.storage_dir.glob("ses_*.json")):
                session = LoopSession.load(path, registry=self.registry)
                self._sessions[session.id] = session
                self._counter = max(self._counter, int(session.id[4:]))

    def _path(self, session_id: str) -> Path | None:
        return self.storage_dir / f"{session_id}.json" if self.storage_dir is not None else None

    def create_from_demo(self, demo_id: str) -> LoopSession:
        """A new session built from a demo song (its construction is not part of the undo history)."""
        from rs_daw.library import get_demo

        try:
            demo = get_demo(demo_id)
        except KeyError as exc:
            raise ValueError(f"Unknown demo song {demo_id!r}") from exc
        with self.lock:
            session = self.create(title=demo.title, bpm=demo.bpm, loop_bars=demo.bars)
            try:
                for part in demo.parts:
                    session.add_loop_track(part.riff, transpose=part.transpose, instrument=part.instrument, name=part.name, gain=part.gain, pan=part.pan)
            except Exception:
                self.delete(session.id)
                raise
            session._undo.clear()
            session._redo.clear()
            self.persist(session)
            return session

    def create(self, **kwargs: Any) -> LoopSession:
        with self.lock:
            self._counter += 1
            session = LoopSession(f"ses_{self._counter:04d}", registry=self.registry, **kwargs)
            self._sessions[session.id] = session
            self.persist(session)
            return session

    def get(self, session_id: str) -> LoopSession:
        with self.lock:
            if session_id not in self._sessions:
                raise KeyError(f"Unknown session {session_id!r}")
            return self._sessions[session_id]

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self._sessions[k].summary() for k in sorted(self._sessions)]

    def delete(self, session_id: str) -> None:
        with self.lock:
            self.get(session_id)
            del self._sessions[session_id]
            path = self._path(session_id)
            if path is not None:
                path.unlink(missing_ok=True)

    def persist(self, session: LoopSession) -> None:
        path = self._path(session.id)
        if path is not None:
            session.save(path)

    @contextmanager
    def edit(self, session_id: str, expected_revision: int | None = None) -> Iterator[LoopSession]:
        """Lock, optionally check the revision (optimistic concurrency), yield, then persist."""
        with self.lock:
            session = self.get(session_id)
            if expected_revision is not None and expected_revision != session.revision:
                raise RevisionConflict(session.revision, expected_revision)
            yield session
            self.persist(session)

    def timbre_in_use(self, timbre_id: str) -> list[str]:
        with self.lock:
            return sorted(s.id for s in self._sessions.values() if any(t.timbre == timbre_id for t in s.tracks))


class RevisionConflict(Exception):
    def __init__(self, current: int, expected: int) -> None:
        super().__init__(f"Session revision is {current}, but the request expected {expected}")
        self.current = current
        self.expected = expected
