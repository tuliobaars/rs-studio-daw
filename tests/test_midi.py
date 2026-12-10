"""Tests for rs_daw.midi: SMF binary codec, VLQ, running status, tempo map, and note pairing."""

from __future__ import annotations

from pathlib import Path
import struct

import pytest

from rs_daw.midi import (
    ChannelEvent,
    META_END_OF_TRACK,
    META_TRACK_NAME,
    MetaEvent,
    MidiBuilder,
    MidiFile,
    MidiFormatError,
    MidiTrack,
    SysexEvent,
    TempoMap,
    TimeSignature,
    bpm_to_tempo_us,
    decode_vlq,
    encode_vlq,
    parse_midi_bytes,
    read_midi_file,
    serialize_midi,
    tempo_us_to_bpm,
    write_midi_file,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, b"\x00"),
        (0x40, b"\x40"),
        (0x7F, b"\x7f"),
        (0x80, b"\x81\x00"),
        (0x2000, b"\xc0\x00"),
        (0x3FFF, b"\xff\x7f"),
        (0x4000, b"\x81\x80\x00"),
        (0x1FFFFF, b"\xff\xff\x7f"),
        (0x0FFFFFFF, b"\xff\xff\xff\x7f"),
    ],
)
def test_vlq_roundtrip_known_vectors(value: int, expected: bytes) -> None:
    encoded = encode_vlq(value)
    assert encoded == expected
    decoded, next_offset = decode_vlq(encoded, 0)
    assert decoded == value
    assert next_offset == len(encoded)


def test_vlq_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        encode_vlq(-1)
    with pytest.raises(ValueError):
        encode_vlq(0x10000000)
    with pytest.raises(MidiFormatError):
        decode_vlq(b"\x81\x80\x80\x80\x00", 0)
    with pytest.raises(MidiFormatError):
        decode_vlq(b"\x81", 0)


def test_bpm_tempo_conversion_roundtrip() -> None:
    assert bpm_to_tempo_us(120.0) == 500_000
    assert tempo_us_to_bpm(500_000) == pytest.approx(120.0)
    assert tempo_us_to_bpm(bpm_to_tempo_us(96.0)) == pytest.approx(96.0, rel=1e-4)
    with pytest.raises(ValueError):
        bpm_to_tempo_us(0)
    with pytest.raises(ValueError):
        tempo_us_to_bpm(0)


def test_smf_format1_binary_roundtrip(tmp_path: Path) -> None:
    builder = MidiBuilder(bpm=120.0, time_signature=(3, 4), ticks_per_beat=480, title="Waltz Study")
    builder.add_marker(0.0, "Intro")
    builder.add_marker(6.0, "Bridge")
    builder.add_tempo_change(6.0, 90.0)
    builder.add_track(
        "Lead",
        channel=0,
        program=27,
        notes=[(60, 0.0, 1.0, 100), (64, 1.0, 0.5, 90), (67, 1.5, 1.5, 110)],
    )
    builder.add_track(
        "Drums",
        channel=9,
        notes=[(36, 0.0, 0.25, 110), (38, 1.0, 0.25, 100)],
    )
    original = builder.build(smf_format=1)

    path = write_midi_file(original, tmp_path / "waltz.mid")
    parsed = read_midi_file(path)

    assert parsed.format == 1
    assert parsed.ticks_per_beat == 480
    assert len(parsed.tracks) == 3

    lead_notes = parsed.extract_notes(track_index=1)
    assert [(n.pitch, n.start_tick, n.duration_ticks, n.velocity) for n in lead_notes] == [
        (60, 0, 480, 100),
        (64, 480, 240, 90),
        (67, 720, 720, 110),
    ]
    assert parsed.markers() == [(0, 0.0, "Intro"), (2880, 3.0, "Bridge")]


def test_smf_format0_merge_and_roundtrip() -> None:
    builder = MidiBuilder(bpm=100.0, ticks_per_beat=240, title="Format Zero")
    builder.add_track("Guitar", channel=0, program=25, notes=[(40, 0.0, 1.0, 96)])
    builder.add_track("Bass", channel=1, program=33, notes=[(28, 0.0, 2.0, 102)])
    fmt0 = builder.build(smf_format=0)

    assert fmt0.format == 0
    assert len(fmt0.tracks) == 1

    raw = serialize_midi(fmt0)
    reparsed = parse_midi_bytes(raw)
    assert reparsed.format == 0
    assert len(reparsed.tracks) == 1
    ch0 = reparsed.extract_notes(channel=0)
    ch1 = reparsed.extract_notes(channel=1)
    assert len(ch0) == 1 and ch0[0].pitch == 40
    assert len(ch1) == 1 and ch1[0].pitch == 28


def test_running_status_and_note_on_vel_zero_parsing() -> None:
    # Hand-crafted MTrk chunk using running status 0x90 and velocity=0 as note-off
    track_bytes = bytearray()
    track_bytes.extend(b"\x00\x90\x3c\x64")  # tick 0: note_on ch0 C4 vel 100
    track_bytes.extend(encode_vlq(240) + b"\x3c\x00")  # tick 240: running status note_on vel 0 -> note_off
    track_bytes.extend(encode_vlq(0) + b"\x40\x5a")  # tick 240: running status note_on E4 vel 90
    track_bytes.extend(encode_vlq(240) + b"\x40\x00")  # tick 480: note_off E4
    track_bytes.extend(b"\x00\xff\x2f\x00")  # end_of_track

    smf = b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480) + b"MTrk" + struct.pack(">I", len(track_bytes)) + bytes(track_bytes)
    parsed = parse_midi_bytes(smf)
    notes = parsed.extract_notes()
    assert len(notes) == 2
    assert notes[0].pitch == 60 and notes[0].start_tick == 0 and notes[0].end_tick == 240
    assert notes[1].pitch == 64 and notes[1].start_tick == 240 and notes[1].end_tick == 480


def test_tempo_map_piecewise_conversion() -> None:
    # 120 BPM (0.5s/beat) for first 4 beats (ticks 0..1920), then 60 BPM (1.0s/beat)
    tmap = TempoMap(
        ticks_per_beat=480,
        tempo_events=[(0, 500_000), (1920, 1_000_000)],
        time_signatures=[TimeSignature(0, 4, 4), TimeSignature(1920, 3, 4)],
    )
    assert tmap.tick_to_seconds(0) == 0.0
    assert tmap.tick_to_seconds(960) == pytest.approx(1.0)
    assert tmap.tick_to_seconds(1920) == pytest.approx(2.0)
    assert tmap.tick_to_seconds(2400) == pytest.approx(3.0)  # 1 beat at 60 BPM = 1.0s
    assert tmap.seconds_to_tick(2.0) == 1920
    assert tmap.seconds_to_tick(3.0) == 2400
    assert tmap.bpm_at_tick(1000) == pytest.approx(120.0)
    assert tmap.bpm_at_tick(2000) == pytest.approx(60.0)
    assert tmap.time_signature_at_tick(0).numerator == 4
    assert tmap.time_signature_at_tick(2000).numerator == 3


def test_overlapping_same_pitch_and_dangling_notes() -> None:
    track = MidiTrack(
        events=[
            MetaEvent.track_name(0, "Overlap"),
            ChannelEvent.note_on(0, 0, 60, 80),
            ChannelEvent.note_on(120, 0, 60, 100),
            ChannelEvent.note_off(240, 0, 60, 0),
            ChannelEvent.note_off(480, 0, 60, 0),
            ChannelEvent.note_on(480, 0, 64, 90),  # dangling note without explicit off
            MetaEvent.end_of_track(600),
        ]
    )
    midi = MidiFile(format=1, ticks_per_beat=480, tracks=[track])
    notes = midi.extract_notes()
    assert len(notes) == 3
    assert (notes[0].start_tick, notes[0].end_tick, notes[0].velocity) == (0, 240, 80)
    assert (notes[1].start_tick, notes[1].end_tick, notes[1].velocity) == (120, 480, 100)
    assert notes[2].pitch == 64 and notes[2].end_tick >= 600


def test_channel_events_and_sysex_serialization() -> None:
    bend = ChannelEvent.pitch_bend(100, 0, 2048)
    assert bend.pitch_bend_value == 2048
    cc = ChannelEvent.control_change(50, 0, 7, 110)
    sysex = SysexEvent(tick=20, status=0xF0, data=b"\x7e\x7f\x09\x01\xf7")
    midi = MidiFile(
        format=1,
        ticks_per_beat=480,
        tracks=[MidiTrack(events=[MetaEvent(0, META_TRACK_NAME, b"FX"), sysex, cc, bend, MetaEvent(200, META_END_OF_TRACK)])],
    )
    reparsed = parse_midi_bytes(serialize_midi(midi))
    events = reparsed.tracks[0].events
    assert any(isinstance(e, SysexEvent) and e.data == b"\x7e\x7f\x09\x01\xf7" for e in events)
    assert any(isinstance(e, ChannelEvent) and e.kind == "pitch_bend" and e.pitch_bend_value == 2048 for e in events)


def test_parse_midi_rejects_corrupt_headers() -> None:
    with pytest.raises(MidiFormatError):
        parse_midi_bytes(b"short")
    with pytest.raises(MidiFormatError):
        parse_midi_bytes(b"XXXX\x00\x00\x00\x06\x00\x01\x00\x01\x01\xe0")
    # Unsupported format 2
    bad_fmt = b"MThd" + struct.pack(">IHHH", 6, 2, 1, 480)
    with pytest.raises(MidiFormatError):
        parse_midi_bytes(bad_fmt)
    # SMPTE timecode division (bit 15 set)
    smpte = b"MThd" + struct.pack(">IHHH", 6, 1, 1, 0xE728)
    with pytest.raises(MidiFormatError):
        parse_midi_bytes(smpte)
    # Declared track count mismatch
    truncated = b"MThd" + struct.pack(">IHHH", 6, 1, 2, 480)
    with pytest.raises(MidiFormatError):
        parse_midi_bytes(truncated)


def test_track_summaries_report_channels_and_pitch_bounds(blues_midi: MidiFile) -> None:
    summaries = blues_midi.track_summaries()
    assert len(summaries) == 4  # Conductor + Guitar + Bass + Drums
    assert summaries[1]["note_count"] > 20
    assert summaries[1]["is_percussion"] is False
    assert summaries[3]["is_percussion"] is True
