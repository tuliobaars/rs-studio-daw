"""Pure-Python Standard MIDI File (SMF format 0 & 1) binary parser, writer, and tempo engine.

Implements variable-length quantity (VLQ) encoding/decoding, MThd/MTrk chunk I/O,
running status support, meta and channel events, piecewise-linear tempo maps,
note on/off pairing, track extraction, and a deterministic synthetic MIDI builder.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
import struct
from typing import Iterable, Sequence

DEFAULT_TICKS_PER_BEAT = 480
DEFAULT_TEMPO_US = 500_000  # 120.0 BPM
MAX_VLQ_VALUE = 0x0FFFFFFF

# Channel status high nibbles
STATUS_NOTE_OFF = 0x80
STATUS_NOTE_ON = 0x90
STATUS_POLY_PRESSURE = 0xA0
STATUS_CONTROL_CHANGE = 0xB0
STATUS_PROGRAM_CHANGE = 0xC0
STATUS_CHANNEL_PRESSURE = 0xD0
STATUS_PITCH_BEND = 0xE0

# Meta event types
META_SEQUENCE_NUMBER = 0x00
META_TEXT = 0x01
META_COPYRIGHT = 0x02
META_TRACK_NAME = 0x03
META_INSTRUMENT_NAME = 0x04
META_LYRIC = 0x05
META_MARKER = 0x06
META_CUE_POINT = 0x07
META_CHANNEL_PREFIX = 0x20
META_END_OF_TRACK = 0x2F
META_SET_TEMPO = 0x51
META_SMPTE_OFFSET = 0x54
META_TIME_SIGNATURE = 0x58
META_KEY_SIGNATURE = 0x59
META_SEQUENCER_SPECIFIC = 0x7F

CHANNEL_EVENT_NAMES = {
    STATUS_NOTE_OFF: "note_off",
    STATUS_NOTE_ON: "note_on",
    STATUS_POLY_PRESSURE: "poly_pressure",
    STATUS_CONTROL_CHANGE: "control_change",
    STATUS_PROGRAM_CHANGE: "program_change",
    STATUS_CHANNEL_PRESSURE: "channel_pressure",
    STATUS_PITCH_BEND: "pitch_bend",
}

EVENT_NAME_TO_STATUS = {v: k for k, v in CHANNEL_EVENT_NAMES.items()}

META_EVENT_NAMES = {
    META_SEQUENCE_NUMBER: "sequence_number",
    META_TEXT: "text",
    META_COPYRIGHT: "copyright",
    META_TRACK_NAME: "track_name",
    META_INSTRUMENT_NAME: "instrument_name",
    META_LYRIC: "lyric",
    META_MARKER: "marker",
    META_CUE_POINT: "cue_point",
    META_CHANNEL_PREFIX: "channel_prefix",
    META_END_OF_TRACK: "end_of_track",
    META_SET_TEMPO: "set_tempo",
    META_SMPTE_OFFSET: "smpte_offset",
    META_TIME_SIGNATURE: "time_signature",
    META_KEY_SIGNATURE: "key_signature",
    META_SEQUENCER_SPECIFIC: "sequencer_specific",
}


class MidiFormatError(ValueError):
    """Raised when binary MIDI data is malformed or uses unsupported features."""


def encode_vlq(value: int) -> bytes:
    """Encode a non-negative integer as a MIDI variable-length quantity (1-4 bytes)."""
    if not isinstance(value, int) or value < 0 or value > MAX_VLQ_VALUE:
        raise ValueError(f"VLQ value out of range [0, {MAX_VLQ_VALUE}]: {value!r}")
    if value == 0:
        return b"\x00"
    chunks: list[int] = [value & 0x7F]
    value >>= 7
    while value > 0:
        chunks.append((value & 0x7F) | 0x80)
        value >>= 7
    chunks.reverse()
    return bytes(chunks)


def decode_vlq(data: bytes | memoryview, offset: int = 0) -> tuple[int, int]:
    """Decode a MIDI variable-length quantity starting at offset.

    Returns (decoded_value, next_offset).
    """
    value = 0
    length = len(data)
    for count in range(4):
        if offset >= length:
            raise MidiFormatError("Unexpected end of stream while decoding VLQ")
        byte = data[offset]
        offset += 1
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            return value, offset
        if count == 3:
            raise MidiFormatError("VLQ exceeds maximum 4-byte length")
    raise MidiFormatError("Invalid VLQ encoding")


def bpm_to_tempo_us(bpm: float) -> int:
    """Convert beats-per-minute (quarter notes per minute) to microseconds per beat."""
    if bpm <= 0:
        raise ValueError(f"BPM must be positive, got {bpm}")
    return max(1, int(round(60_000_000.0 / bpm)))


def tempo_us_to_bpm(tempo_us: int) -> float:
    """Convert microseconds per quarter note to BPM."""
    if tempo_us <= 0:
        raise ValueError(f"Tempo microseconds must be positive, got {tempo_us}")
    return 60_000_000.0 / float(tempo_us)


@dataclass(frozen=True)
class MetaEvent:
    """Standard MIDI File meta event (0xFF <type> <len> <data>)."""

    tick: int
    meta_type: int
    data: bytes = b""

    @property
    def kind(self) -> str:
        return META_EVENT_NAMES.get(self.meta_type, f"meta_0x{self.meta_type:02x}")

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")

    @property
    def tempo_us(self) -> int | None:
        if self.meta_type == META_SET_TEMPO and len(self.data) == 3:
            return (self.data[0] << 16) | (self.data[1] << 8) | self.data[2]
        return None

    @property
    def time_signature(self) -> tuple[int, int, int, int] | None:
        if self.meta_type == META_TIME_SIGNATURE and len(self.data) == 4:
            num = self.data[0]
            den = 1 << self.data[1]
            return (num, den, self.data[2], self.data[3])
        return None

    def to_bytes(self) -> bytes:
        return bytes([0xFF, self.meta_type]) + encode_vlq(len(self.data)) + self.data

    @classmethod
    def track_name(cls, tick: int, name: str) -> MetaEvent:
        return cls(tick=tick, meta_type=META_TRACK_NAME, data=name.encode("utf-8"))

    @classmethod
    def marker(cls, tick: int, label: str) -> MetaEvent:
        return cls(tick=tick, meta_type=META_MARKER, data=label.encode("utf-8"))

    @classmethod
    def set_tempo(cls, tick: int, bpm: float | None = None, tempo_us: int | None = None) -> MetaEvent:
        if tempo_us is None:
            if bpm is None:
                tempo_us = DEFAULT_TEMPO_US
            else:
                tempo_us = bpm_to_tempo_us(bpm)
        if not (1 <= tempo_us <= 0xFFFFFF):
            raise ValueError(f"tempo_us out of 24-bit range: {tempo_us}")
        payload = bytes([(tempo_us >> 16) & 0xFF, (tempo_us >> 8) & 0xFF, tempo_us & 0xFF])
        return cls(tick=tick, meta_type=META_SET_TEMPO, data=payload)

    @classmethod
    def make_time_signature(
        cls,
        tick: int,
        numerator: int = 4,
        denominator: int = 4,
        clocks_per_click: int = 24,
        thirty_seconds_per_quarter: int = 8,
    ) -> MetaEvent:
        if denominator <= 0 or (denominator & (denominator - 1)) != 0:
            raise ValueError(f"Time signature denominator must be a power of 2, got {denominator}")
        den_pow = denominator.bit_length() - 1
        payload = bytes([numerator & 0xFF, den_pow & 0xFF, clocks_per_click & 0xFF, thirty_seconds_per_quarter & 0xFF])
        return cls(tick=tick, meta_type=META_TIME_SIGNATURE, data=payload)

    @classmethod
    def end_of_track(cls, tick: int) -> MetaEvent:
        return cls(tick=tick, meta_type=META_END_OF_TRACK, data=b"")


@dataclass(frozen=True)
class ChannelEvent:
    """MIDI channel voice message (0x80..0xEF)."""

    tick: int
    status: int
    channel: int
    data1: int
    data2: int = 0

    def __post_init__(self) -> None:
        if self.status not in CHANNEL_EVENT_NAMES:
            raise ValueError(f"Unsupported channel status: 0x{self.status:02x}")
        if not (0 <= self.channel <= 15):
            raise ValueError(f"MIDI channel must be 0..15, got {self.channel}")
        if not (0 <= self.data1 <= 127) or not (0 <= self.data2 <= 127):
            raise ValueError(f"MIDI data bytes must be 0..127, got ({self.data1}, {self.data2})")

    @property
    def kind(self) -> str:
        return CHANNEL_EVENT_NAMES[self.status]

    @property
    def pitch_bend_value(self) -> int:
        """Signed 14-bit pitch bend value in [-8192, 8191]."""
        return ((self.data2 << 7) | self.data1) - 8192

    def to_bytes(self) -> bytes:
        status_byte = self.status | (self.channel & 0x0F)
        if self.status in (STATUS_PROGRAM_CHANGE, STATUS_CHANNEL_PRESSURE):
            return bytes([status_byte, self.data1 & 0x7F])
        return bytes([status_byte, self.data1 & 0x7F, self.data2 & 0x7F])

    @classmethod
    def note_on(cls, tick: int, channel: int, pitch: int, velocity: int = 96) -> ChannelEvent:
        return cls(tick=tick, status=STATUS_NOTE_ON, channel=channel, data1=pitch, data2=velocity)

    @classmethod
    def note_off(cls, tick: int, channel: int, pitch: int, velocity: int = 0) -> ChannelEvent:
        return cls(tick=tick, status=STATUS_NOTE_OFF, channel=channel, data1=pitch, data2=velocity)

    @classmethod
    def program_change(cls, tick: int, channel: int, program: int) -> ChannelEvent:
        return cls(tick=tick, status=STATUS_PROGRAM_CHANGE, channel=channel, data1=program, data2=0)

    @classmethod
    def control_change(cls, tick: int, channel: int, controller: int, value: int) -> ChannelEvent:
        return cls(tick=tick, status=STATUS_CONTROL_CHANGE, channel=channel, data1=controller, data2=value)

    @classmethod
    def pitch_bend(cls, tick: int, channel: int, value: int) -> ChannelEvent:
        shifted = max(0, min(16383, value + 8192))
        return cls(tick=tick, status=STATUS_PITCH_BEND, channel=channel, data1=shifted & 0x7F, data2=(shifted >> 7) & 0x7F)


@dataclass(frozen=True)
class SysexEvent:
    """System Exclusive event (0xF0 or 0xF7)."""

    tick: int
    status: int
    data: bytes = b""

    @property
    def kind(self) -> str:
        return "sysex"

    def to_bytes(self) -> bytes:
        return bytes([self.status]) + encode_vlq(len(self.data)) + self.data


MidiEvent = MetaEvent | ChannelEvent | SysexEvent


@dataclass(frozen=True)
class TempoChange:
    """Resolved tempo event on the timeline."""

    tick: int
    tempo_us: int
    time_sec: float

    @property
    def bpm(self) -> float:
        return tempo_us_to_bpm(self.tempo_us)


@dataclass(frozen=True)
class TimeSignature:
    """Time signature event on the timeline."""

    tick: int
    numerator: int = 4
    denominator: int = 4
    clocks_per_click: int = 24
    thirty_seconds_per_quarter: int = 8

    @property
    def beats_per_measure(self) -> float:
        return self.numerator * (4.0 / self.denominator)


@dataclass(frozen=True)
class MidiNote:
    """Paired MIDI note with both tick and wall-clock second timings."""

    pitch: int
    velocity: int
    start_tick: int
    end_tick: int
    start_sec: float
    end_sec: float
    channel: int = 0
    track_index: int = 0

    @property
    def duration_ticks(self) -> int:
        return max(0, self.end_tick - self.start_tick)

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


class TempoMap:
    """Piecewise-linear tick-to-seconds and seconds-to-ticks converter."""

    def __init__(
        self,
        ticks_per_beat: int,
        tempo_events: Sequence[tuple[int, int]] | None = None,
        time_signatures: Sequence[TimeSignature] | None = None,
    ) -> None:
        if ticks_per_beat <= 0:
            raise ValueError(f"ticks_per_beat must be positive, got {ticks_per_beat}")
        self.ticks_per_beat = ticks_per_beat
        raw = sorted(tempo_events or [], key=lambda item: item[0])

        # Deduplicate tempo events on identical ticks (last one wins per SMF convention)
        dedup: dict[int, int] = {}
        for tick, tempo_us in raw:
            if tick < 0 or tempo_us <= 0:
                continue
            dedup[tick] = tempo_us

        if 0 not in dedup:
            dedup[0] = DEFAULT_TEMPO_US

        changes: list[TempoChange] = []
        current_time = 0.0
        prev_tick = 0
        prev_tempo = dedup[0]
        for tick in sorted(dedup):
            if tick > prev_tick:
                delta_beats = (tick - prev_tick) / float(self.ticks_per_beat)
                current_time += delta_beats * (prev_tempo / 1_000_000.0)
            tempo_us = dedup[tick]
            changes.append(TempoChange(tick=tick, tempo_us=tempo_us, time_sec=current_time))
            prev_tick = tick
            prev_tempo = tempo_us
        self.changes: tuple[TempoChange, ...] = tuple(changes)

        ts_list = sorted(time_signatures or [], key=lambda ts: ts.tick)
        if not ts_list or ts_list[0].tick > 0:
            ts_list.insert(0, TimeSignature(tick=0, numerator=4, denominator=4))
        self.time_signatures: tuple[TimeSignature, ...] = tuple(ts_list)

    def tick_to_seconds(self, tick: int) -> float:
        """Convert an absolute MIDI tick into seconds."""
        if tick <= 0:
            return 0.0
        active = self.changes[0]
        for change in self.changes:
            if change.tick <= tick:
                active = change
            else:
                break
        delta_ticks = tick - active.tick
        return active.time_sec + (delta_ticks / float(self.ticks_per_beat)) * (active.tempo_us / 1_000_000.0)

    def seconds_to_tick(self, seconds: float) -> int:
        """Convert a timestamp in seconds to the nearest MIDI tick."""
        if seconds <= 0.0:
            return 0
        active = self.changes[0]
        for change in self.changes:
            if change.time_sec <= seconds:
                active = change
            else:
                break
        delta_sec = seconds - active.time_sec
        delta_ticks = delta_sec * 1_000_000.0 * self.ticks_per_beat / float(active.tempo_us)
        return active.tick + int(round(delta_ticks))

    def bpm_at_tick(self, tick: int) -> float:
        """Return the active BPM at a given tick."""
        active = self.changes[0]
        for change in self.changes:
            if change.tick <= tick:
                active = change
            else:
                break
        return active.bpm

    def time_signature_at_tick(self, tick: int) -> TimeSignature:
        """Return the active time signature at a given tick."""
        active = self.time_signatures[0]
        for ts in self.time_signatures:
            if ts.tick <= tick:
                active = ts
            else:
                break
        return active

    def initial_bpm(self) -> float:
        return self.changes[0].bpm


@dataclass
class MidiTrack:
    """Single SMF track containing absolute-tick events."""

    events: list[MidiEvent] = field(default_factory=list)
    name: str = ""

    def resolved_name(self, fallback_index: int = 0) -> str:
        if self.name:
            return self.name
        for event in self.events:
            if isinstance(event, MetaEvent) and event.meta_type == META_TRACK_NAME:
                return event.text
        return f"Track {fallback_index + 1}"

    def channels_used(self) -> list[int]:
        channels = {ev.channel for ev in self.events if isinstance(ev, ChannelEvent)}
        return sorted(channels)

    def programs_used(self) -> dict[int, int]:
        programs: dict[int, int] = {}
        for ev in self.events:
            if isinstance(ev, ChannelEvent) and ev.status == STATUS_PROGRAM_CHANGE:
                programs[ev.channel] = ev.data1
        return programs

    def max_tick(self) -> int:
        if not self.events:
            return 0
        return max(ev.tick for ev in self.events)


@dataclass
class MidiFile:
    """In-memory representation of a Standard MIDI File (format 0 or 1)."""

    format: int = 1
    ticks_per_beat: int = DEFAULT_TICKS_PER_BEAT
    tracks: list[MidiTrack] = field(default_factory=list)

    def tempo_map(self) -> TempoMap:
        tempos: list[tuple[int, int]] = []
        time_sigs: list[TimeSignature] = []
        for track in self.tracks:
            for ev in track.events:
                if isinstance(ev, MetaEvent):
                    if ev.meta_type == META_SET_TEMPO and ev.tempo_us is not None:
                        tempos.append((ev.tick, ev.tempo_us))
                    elif ev.meta_type == META_TIME_SIGNATURE and ev.time_signature is not None:
                        num, den, cpc, tspq = ev.time_signature
                        time_sigs.append(
                            TimeSignature(
                                tick=ev.tick,
                                numerator=num,
                                denominator=den,
                                clocks_per_click=cpc,
                                thirty_seconds_per_quarter=tspq,
                            )
                        )
        return TempoMap(self.ticks_per_beat, tempos, time_sigs)

    def markers(self) -> list[tuple[int, float, str]]:
        tmap = self.tempo_map()
        found: list[tuple[int, float, str]] = []
        for track in self.tracks:
            for ev in track.events:
                if isinstance(ev, MetaEvent) and ev.meta_type == META_MARKER:
                    found.append((ev.tick, tmap.tick_to_seconds(ev.tick), ev.text))
        found.sort(key=lambda item: item[0])
        return found

    def duration_ticks(self) -> int:
        if not self.tracks:
            return 0
        return max(track.max_tick() for track in self.tracks)

    def duration_seconds(self) -> float:
        return self.tempo_map().tick_to_seconds(self.duration_ticks())

    def extract_notes(
        self,
        track_index: int | None = None,
        channel: int | None = None,
    ) -> list[MidiNote]:
        """Pair note_on/note_off events into MidiNote instances sorted by start_tick."""
        tmap = self.tempo_map()
        notes: list[MidiNote] = []

        indices = [track_index] if track_index is not None else list(range(len(self.tracks)))
        for idx in indices:
            if idx < 0 or idx >= len(self.tracks):
                raise IndexError(f"Track index out of range: {idx}")
            track = self.tracks[idx]
            active: dict[tuple[int, int], deque[tuple[int, int]]] = defaultdict(deque)
            last_tick = 0
            for ev in sorted(track.events, key=lambda item: item.tick):
                last_tick = max(last_tick, ev.tick)
                if not isinstance(ev, ChannelEvent):
                    continue
                if channel is not None and ev.channel != channel:
                    continue
                key = (ev.channel, ev.data1)
                if ev.status == STATUS_NOTE_ON and ev.data2 > 0:
                    active[key].append((ev.tick, ev.data2))
                elif ev.status == STATUS_NOTE_OFF or (ev.status == STATUS_NOTE_ON and ev.data2 == 0):
                    if active[key]:
                        start_tick, vel = active[key].popleft()
                        end_tick = max(start_tick, ev.tick)
                        notes.append(
                            MidiNote(
                                pitch=ev.data1,
                                velocity=vel,
                                start_tick=start_tick,
                                end_tick=end_tick,
                                start_sec=tmap.tick_to_seconds(start_tick),
                                end_sec=tmap.tick_to_seconds(end_tick),
                                channel=ev.channel,
                                track_index=idx,
                            )
                        )
            # Close any dangling notes at end of track
            for (ch, pitch), queue in active.items():
                while queue:
                    start_tick, vel = queue.popleft()
                    end_tick = max(start_tick + self.ticks_per_beat // 4, last_tick)
                    notes.append(
                        MidiNote(
                            pitch=pitch,
                            velocity=vel,
                            start_tick=start_tick,
                            end_tick=end_tick,
                            start_sec=tmap.tick_to_seconds(start_tick),
                            end_sec=tmap.tick_to_seconds(end_tick),
                            channel=ch,
                            track_index=idx,
                        )
                    )
        notes.sort(key=lambda n: (n.start_tick, n.pitch, n.channel, n.track_index))
        return notes

    def track_summaries(self) -> list[dict[str, object]]:
        """Summarize each track's name, channels, programs, and note statistics."""
        summaries: list[dict[str, object]] = []
        for idx, track in enumerate(self.tracks):
            notes = self.extract_notes(track_index=idx)
            min_pitch = min((n.pitch for n in notes), default=None)
            max_pitch = max((n.pitch for n in notes), default=None)
            summaries.append(
                {
                    "index": idx,
                    "name": track.resolved_name(idx),
                    "channels": track.channels_used(),
                    "programs": track.programs_used(),
                    "note_count": len(notes),
                    "min_pitch": min_pitch,
                    "max_pitch": max_pitch,
                    "is_percussion": 9 in track.channels_used(),
                }
            )
        return summaries

    def merge_to_format0(self) -> MidiFile:
        """Merge all tracks into a single format-0 SMF track."""
        combined: list[MidiEvent] = []
        for track in self.tracks:
            for ev in track.events:
                if isinstance(ev, MetaEvent) and ev.meta_type == META_END_OF_TRACK:
                    continue
                combined.append(ev)
        combined.sort(key=lambda ev: ev.tick)
        end_tick = combined[-1].tick if combined else 0
        combined.append(MetaEvent.end_of_track(end_tick))
        return MidiFile(
            format=0,
            ticks_per_beat=self.ticks_per_beat,
            tracks=[MidiTrack(events=combined, name="Merged")],
        )

    def to_bytes(self) -> bytes:
        return serialize_midi(self)

    def save(self, path: str | Path) -> Path:
        return write_midi_file(self, path)


def _parse_track_chunk(chunk_data: bytes) -> MidiTrack:
    events: list[MidiEvent] = []
    offset = 0
    length = len(chunk_data)
    current_tick = 0
    running_status: int | None = None
    track_name = ""

    while offset < length:
        delta, offset = decode_vlq(chunk_data, offset)
        current_tick += delta
        if offset >= length:
            raise MidiFormatError("Unexpected end of MTrk after delta time")

        status_byte = chunk_data[offset]
        if status_byte < 0x80:
            if running_status is None:
                raise MidiFormatError(f"Data byte 0x{status_byte:02x} without running status at offset {offset}")
            status_byte = running_status
        else:
            offset += 1
            if 0x80 <= status_byte <= 0xEF:
                running_status = status_byte
            elif status_byte >= 0xF0:
                running_status = None

        if status_byte == 0xFF:
            if offset >= length:
                raise MidiFormatError("Unexpected end of MTrk in meta event")
            meta_type = chunk_data[offset]
            offset += 1
            meta_len, offset = decode_vlq(chunk_data, offset)
            if offset + meta_len > length:
                raise MidiFormatError("Meta event payload exceeds track chunk boundary")
            payload = chunk_data[offset : offset + meta_len]
            offset += meta_len
            ev = MetaEvent(tick=current_tick, meta_type=meta_type, data=payload)
            if meta_type == META_TRACK_NAME and not track_name:
                track_name = ev.text
            events.append(ev)
        elif status_byte in (0xF0, 0xF7):
            sysex_len, offset = decode_vlq(chunk_data, offset)
            if offset + sysex_len > length:
                raise MidiFormatError("Sysex payload exceeds track chunk boundary")
            payload = chunk_data[offset : offset + sysex_len]
            offset += sysex_len
            events.append(SysexEvent(tick=current_tick, status=status_byte, data=payload))
        elif 0x80 <= status_byte <= 0xEF:
            msg_type = status_byte & 0xF0
            channel = status_byte & 0x0F
            if msg_type in (STATUS_PROGRAM_CHANGE, STATUS_CHANNEL_PRESSURE):
                if offset >= length:
                    raise MidiFormatError("Unexpected end of MTrk in 1-byte channel event")
                d1 = chunk_data[offset] & 0x7F
                offset += 1
                events.append(ChannelEvent(tick=current_tick, status=msg_type, channel=channel, data1=d1, data2=0))
            else:
                if offset + 2 > length:
                    raise MidiFormatError("Unexpected end of MTrk in 2-byte channel event")
                d1 = chunk_data[offset] & 0x7F
                d2 = chunk_data[offset + 1] & 0x7F
                offset += 2
                events.append(ChannelEvent(tick=current_tick, status=msg_type, channel=channel, data1=d1, data2=d2))
        else:
            raise MidiFormatError(f"Unsupported MIDI status byte: 0x{status_byte:02x}")

    return MidiTrack(events=events, name=track_name)


def parse_midi_bytes(data: bytes) -> MidiFile:
    """Parse raw Standard MIDI File bytes into a MidiFile instance."""
    if len(data) < 14:
        raise MidiFormatError("MIDI file is shorter than 14-byte header")
    if data[:4] != b"MThd":
        raise MidiFormatError(f"Invalid MIDI header tag: {data[:4]!r}")

    header_len = struct.unpack(">I", data[4:8])[0]
    if header_len < 6 or 8 + header_len > len(data):
        raise MidiFormatError(f"Invalid MThd header length: {header_len}")

    fmt, num_tracks, division = struct.unpack(">HHH", data[8:14])
    if fmt not in (0, 1):
        raise MidiFormatError(f"Unsupported SMF format {fmt}; only format 0 and 1 are supported")
    if division & 0x8000:
        raise MidiFormatError("SMPTE timecode division is not supported")
    if division == 0:
        raise MidiFormatError("ticks_per_beat division cannot be zero")

    offset = 8 + header_len
    tracks: list[MidiTrack] = []

    while offset + 8 <= len(data) and len(tracks) < num_tracks:
        chunk_id = data[offset : offset + 4]
        chunk_len = struct.unpack(">I", data[offset + 4 : offset + 8])[0]
        offset += 8
        if offset + chunk_len > len(data):
            raise MidiFormatError(f"Chunk {chunk_id!r} length {chunk_len} exceeds file size")
        chunk_body = data[offset : offset + chunk_len]
        offset += chunk_len
        if chunk_id == b"MTrk":
            tracks.append(_parse_track_chunk(chunk_body))

    if len(tracks) != num_tracks:
        raise MidiFormatError(f"Header declared {num_tracks} tracks, but parsed {len(tracks)}")

    return MidiFile(format=fmt, ticks_per_beat=division, tracks=tracks)


def read_midi_file(path: str | Path) -> MidiFile:
    """Read and parse a .mid file from disk."""
    raw = Path(path).read_bytes()
    return parse_midi_bytes(raw)


def _event_sort_priority(ev: MidiEvent) -> int:
    """Order events sharing the same tick deterministically."""
    if isinstance(ev, MetaEvent):
        if ev.meta_type == META_END_OF_TRACK:
            return 99
        if ev.meta_type in (META_TRACK_NAME, META_SET_TEMPO, META_TIME_SIGNATURE):
            return 0
        return 1
    if isinstance(ev, ChannelEvent):
        if ev.status == STATUS_PROGRAM_CHANGE:
            return 2
        if ev.status == STATUS_CONTROL_CHANGE:
            return 3
        if ev.status == STATUS_NOTE_OFF or (ev.status == STATUS_NOTE_ON and ev.data2 == 0):
            return 4
        return 5
    return 6


def serialize_midi(midi: MidiFile) -> bytes:
    """Serialize a MidiFile to Standard MIDI File binary bytes."""
    if midi.format not in (0, 1):
        raise MidiFormatError(f"Cannot serialize unsupported SMF format {midi.format}")
    if midi.format == 0 and len(midi.tracks) > 1:
        midi = midi.merge_to_format0()
    if not (1 <= midi.ticks_per_beat <= 0x7FFF):
        raise MidiFormatError(f"Invalid ticks_per_beat: {midi.ticks_per_beat}")

    out = bytearray()
    out.extend(b"MThd")
    out.extend(struct.pack(">IHHH", 6, midi.format, len(midi.tracks), midi.ticks_per_beat))

    for track in midi.tracks:
        events = list(track.events)
        if track.name and not any(
            isinstance(ev, MetaEvent) and ev.meta_type == META_TRACK_NAME for ev in events
        ):
            events.insert(0, MetaEvent.track_name(0, track.name))

        non_eot = [
            ev for ev in events if not (isinstance(ev, MetaEvent) and ev.meta_type == META_END_OF_TRACK)
        ]
        non_eot.sort(key=lambda ev: (ev.tick, _event_sort_priority(ev)))
        end_tick = max((ev.tick for ev in events), default=0)
        ordered: list[MidiEvent] = [*non_eot, MetaEvent.end_of_track(end_tick)]

        track_buf = bytearray()
        prev_tick = 0
        for ev in ordered:
            delta = max(0, ev.tick - prev_tick)
            prev_tick = ev.tick
            track_buf.extend(encode_vlq(delta))
            track_buf.extend(ev.to_bytes())

        out.extend(b"MTrk")
        out.extend(struct.pack(">I", len(track_buf)))
        out.extend(track_buf)

    return bytes(out)


def write_midi_file(midi: MidiFile, path: str | Path) -> Path:
    """Serialize and write a MidiFile to disk."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(serialize_midi(midi))
    return target


class MidiBuilder:
    """Fluent builder for constructing deterministic synthetic SMF format 1 files."""

    def __init__(
        self,
        bpm: float = 120.0,
        time_signature: tuple[int, int] = (4, 4),
        ticks_per_beat: int = DEFAULT_TICKS_PER_BEAT,
        title: str = "Untitled Session",
    ) -> None:
        self.ticks_per_beat = ticks_per_beat
        self._meta_events: list[MidiEvent] = [
            MetaEvent.track_name(0, title),
            MetaEvent.set_tempo(0, bpm=bpm),
            MetaEvent.make_time_signature(0, numerator=time_signature[0], denominator=time_signature[1]),
        ]
        self._tracks: list[MidiTrack] = []

    def beats_to_ticks(self, beats: float) -> int:
        return int(round(beats * self.ticks_per_beat))

    def add_tempo_change(self, beat: float, bpm: float) -> MidiBuilder:
        self._meta_events.append(MetaEvent.set_tempo(self.beats_to_ticks(beat), bpm=bpm))
        return self

    def add_time_signature(self, beat: float, numerator: int, denominator: int) -> MidiBuilder:
        self._meta_events.append(
            MetaEvent.make_time_signature(self.beats_to_ticks(beat), numerator=numerator, denominator=denominator)
        )
        return self

    def add_marker(self, beat: float, label: str) -> MidiBuilder:
        self._meta_events.append(MetaEvent.marker(self.beats_to_ticks(beat), label))
        return self

    def add_track(
        self,
        name: str,
        channel: int = 0,
        program: int | None = None,
        notes: Iterable[tuple[int, float, float, int]] = (),
    ) -> MidiTrack:
        """Add an instrument track from (pitch, start_beat, duration_beats, velocity) tuples."""
        events: list[MidiEvent] = [MetaEvent.track_name(0, name)]
        if program is not None and channel != 9:
            events.append(ChannelEvent.program_change(0, channel, program))
        for pitch, start_beat, dur_beats, velocity in notes:
            start_tick = self.beats_to_ticks(start_beat)
            end_tick = max(start_tick + 1, self.beats_to_ticks(start_beat + dur_beats))
            events.append(ChannelEvent.note_on(start_tick, channel, pitch, velocity))
            events.append(ChannelEvent.note_off(end_tick, channel, pitch, 0))
        track = MidiTrack(events=events, name=name)
        self._tracks.append(track)
        return track

    def build(self, smf_format: int = 1) -> MidiFile:
        conductor = MidiTrack(events=list(self._meta_events), name="Conductor")
        midi = MidiFile(format=1, ticks_per_beat=self.ticks_per_beat, tracks=[conductor, *self._tracks])
        if smf_format == 0:
            return midi.merge_to_format0()
        return midi
