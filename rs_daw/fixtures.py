"""Deterministic synthetic MIDI, WAV, and SongChart fixture generator."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Callable

from rs_daw.audio import DEFAULT_SAMPLE_RATE, render_midi_to_audio, write_wav
from rs_daw.chart import SongChart, compile_song_chart
from rs_daw.midi import MidiBuilder, MidiFile, write_midi_file


@dataclass(frozen=True)
class FixtureSpec:
    """Metadata and builder hook for a deterministic synthetic studio fixture."""

    id: str
    title: str
    artist: str
    bpm: float
    primary_tuning_id: str
    description: str
    builder: Callable[[], MidiFile]
    tuning_overrides: dict[int, str]


def _rock_drum_pattern(num_bars: int, beats_per_bar: int = 4, open_hat_last: bool = True) -> list[tuple[int, float, float, int]]:
    """Build a crisp synthetic rock/blues drum kit pattern on GM channel 9."""
    events: list[tuple[int, float, float, int]] = []
    for bar in range(num_bars):
        base = bar * beats_per_bar
        # Crash on bar 0 and every 4 bars
        if bar % 4 == 0:
            events.append((49, base, 0.5, 102))
        for beat in range(beats_per_bar):
            t = base + beat
            # Kick on 1 & 3 (+ syncopated 3.5 on even bars)
            if beat in (0, 2):
                events.append((36, t, 0.25, 108))
            if beat == 2 and bar % 2 == 1:
                events.append((36, t + 0.5, 0.2, 92))
            # Snare on 2 & 4
            if beat in (1, 3):
                events.append((38, t, 0.25, 104))
            # Eighth-note hi-hats
            events.append((42, t, 0.2, 76))
            hat_pitch = 46 if (open_hat_last and beat == beats_per_bar - 1) else 42
            events.append((hat_pitch, t + 0.5, 0.25, 70))
    return events


def build_blues_shuffle_midi() -> MidiFile:
    """Build an 8-bar E Standard guitar & bass blues-rock shuffle."""
    builder = MidiBuilder(bpm=108.0, time_signature=(4, 4), title="Studio Blues Shuffle")
    builder.add_marker(0.0, "Intro Riff")
    builder.add_marker(16.0, "IV-V Turnaround")
    builder.add_marker(24.0, "Pentatonic Lead")

    # Progression across 8 bars (32 beats): E - E - E - E - A - A - B - E
    bar_roots = [40, 40, 40, 40, 45, 45, 47, 40]
    guitar_notes: list[tuple[int, float, float, int]] = []
    bass_notes: list[tuple[int, float, float, int]] = []

    for bar, root in enumerate(bar_roots):
        b0 = bar * 4.0
        bass_root = root - 12  # Bass one octave below guitar
        # Shuffle boogie bass line
        for step_idx, interval in enumerate((0, 4, 7, 9, 10, 9, 7, 4)):
            bass_notes.append((bass_root + interval, b0 + step_idx * 0.5, 0.42, 94 if step_idx % 2 == 0 else 80))

        if bar < 6:
            # Classic power-chord & 6th shuffle riff
            for beat in range(4):
                t = b0 + beat
                fifth = root + (9 if beat % 2 == 1 else 7)
                guitar_notes.append((root, t, 0.42, 102))
                guitar_notes.append((fifth, t, 0.42, 98))
                guitar_notes.append((root, t + 0.5, 0.32, 86))
                guitar_notes.append((root + 7, t + 0.5, 0.32, 82))
        elif bar == 6:
            # B5 -> A5 turnaround + climbing pentatonic phrase
            guitar_notes.append((47, b0, 0.85, 108))
            guitar_notes.append((54, b0, 0.85, 104))
            guitar_notes.append((45, b0 + 1.0, 0.85, 106))
            guitar_notes.append((52, b0 + 1.0, 0.85, 102))
            for idx, p in enumerate((52, 55, 57, 59)):
                guitar_notes.append((p, b0 + 2.0 + idx * 0.5, 0.42, 98))
        else:
            # Final bar E minor pentatonic resolution to sustained E5
            for idx, p in enumerate((64, 62, 59, 57, 55, 52)):
                guitar_notes.append((p, b0 + idx * 0.5, 0.42, 100))
            guitar_notes.append((40, b0 + 3.0, 1.0, 112))
            guitar_notes.append((47, b0 + 3.0, 1.0, 108))
            guitar_notes.append((52, b0 + 3.0, 1.0, 104))

    builder.add_track("Lead Guitar (E Standard)", channel=0, program=27, notes=guitar_notes)
    builder.add_track("Bass (4-String)", channel=1, program=33, notes=bass_notes)
    builder.add_track("Studio Drums", channel=9, program=None, notes=_rock_drum_pattern(8))
    return builder.build(smf_format=1)


def build_drop_d_riff_midi() -> MidiFile:
    """Build an 8-bar Drop D overdrive rock riff with matching Drop D bass."""
    builder = MidiBuilder(bpm=124.0, time_signature=(4, 4), title="Drop D Engine Riff")
    builder.add_marker(0.0, "Main Riff")
    builder.add_marker(16.0, "Chorus Drive")

    guitar_notes: list[tuple[int, float, float, int]] = []
    bass_notes: list[tuple[int, float, float, int]] = []

    riff_pattern = [
        (38, 0.0, 0.45, 112),
        (45, 0.0, 0.45, 108),
        (38, 0.5, 0.35, 96),
        (50, 1.0, 0.45, 108),
        (48, 1.5, 0.40, 102),
        (45, 2.0, 0.45, 106),
        (43, 2.5, 0.40, 100),
        (41, 3.0, 0.45, 110),
        (48, 3.0, 0.45, 104),
        (43, 3.5, 0.45, 106),
        (50, 3.5, 0.45, 102),
    ]

    chorus_chords = [
        (38, 0.0, 1.8),  # D5
        (41, 2.0, 1.8),  # F5
        (43, 4.0, 1.8),  # G5
        (45, 6.0, 1.8),  # A5
    ]

    for bar in range(4):
        b0 = bar * 4.0
        for pitch, offset, dur, vel in riff_pattern:
            guitar_notes.append((pitch, b0 + offset, dur, vel))
        for step in range(8):
            bass_p = 26 if step in (0, 1, 2, 4, 5) else (29 if step == 6 else 31)
            bass_notes.append((bass_p, b0 + step * 0.5, 0.42, 100))

    for repeat in range(2):
        base = 16.0 + repeat * 8.0
        for root, offset, dur in chorus_chords:
            t = base + offset
            # One-finger Drop D power chord (root, 5th, octave)
            guitar_notes.append((root, t, dur, 114))
            guitar_notes.append((root + 7, t, dur, 110))
            guitar_notes.append((root + 12, t, dur, 106))
            for sub in range(4):
                bass_notes.append((root - 12, t + sub * 0.5, 0.42, 104))

    builder.add_track("Overdrive Guitar (Drop D)", channel=0, program=29, notes=guitar_notes)
    builder.add_track("Bass (Drop D)", channel=1, program=34, notes=bass_notes)
    builder.add_track("Studio Drums", channel=9, program=None, notes=_rock_drum_pattern(8))
    return builder.build(smf_format=1)


def build_open_g_arpeggio_midi() -> MidiFile:
    """Build a 6-bar Open G acoustic steel-string arpeggio with electric piano backing."""
    builder = MidiBuilder(bpm=96.0, time_signature=(4, 4), title="Open G Porch Arpeggio")
    builder.add_marker(0.0, "Fingerpick Intro")
    builder.add_marker(12.0, "Open Voicings")

    guitar_notes: list[tuple[int, float, float, int]] = []
    piano_notes: list[tuple[int, float, float, int]] = []

    # Open G strings: D2(38), G2(43), D3(50), G3(55), B3(59), D4(62)
    arpeggios = [
        [43, 50, 55, 59, 62, 59, 55, 50],  # G major
        [43, 52, 55, 60, 64, 60, 55, 52],  # C/G
        [38, 50, 57, 62, 66, 62, 57, 50],  # D major
        [43, 50, 55, 59, 62, 59, 55, 50],  # G major
    ]

    for bar, arp in enumerate(arpeggios):
        b0 = bar * 4.0
        for idx, p in enumerate(arp):
            guitar_notes.append((p, b0 + idx * 0.5, 0.65, 92 if idx == 0 else 80))
        # Soft electric piano pad on bar downbeat
        for p in arp[:3]:
            piano_notes.append((p + 12, b0, 3.6, 66))

    # Bars 5-6: Strummed open chords resolving to G
    chord_bars = [
        (16.0, (43, 50, 55, 59, 62)),
        (18.0, (45, 52, 57, 60, 64)),
        (20.0, (38, 50, 57, 62)),
        (22.0, (43, 50, 55, 59, 62)),
    ]
    for start_beat, pitches in chord_bars:
        for p in pitches:
            guitar_notes.append((p, start_beat, 1.8, 96))
        for p in pitches[:3]:
            piano_notes.append((p + 12, start_beat, 1.9, 68))

    # Subtle shaker/hi-hat pulse
    drums = [(42, i * 0.5, 0.15, 62 if i % 2 == 0 else 48) for i in range(48)]
    for bar in range(6):
        drums.append((36, bar * 4.0, 0.25, 84))
        drums.append((37, bar * 4.0 + 2.0, 0.2, 74))

    builder.add_track("Acoustic Guitar (Open G)", channel=0, program=25, notes=guitar_notes)
    builder.add_track("Electric Piano Pad", channel=2, program=4, notes=piano_notes)
    builder.add_track("Percussion", channel=9, program=None, notes=drums)
    return builder.build(smf_format=1)


def build_bass_groove_midi() -> MidiFile:
    """Build a 6-bar 4-string bass pocket study with clean chord stabs and drums."""
    builder = MidiBuilder(bpm=114.0, time_signature=(4, 4), title="Four-String Pocket Study")
    builder.add_marker(0.0, "Pocket Groove")
    builder.add_marker(16.0, "Octave Fill")

    bass_notes: list[tuple[int, float, float, int]] = []
    guitar_notes: list[tuple[int, float, float, int]] = []

    # A minor -> D minor -> E7 pocket
    bar_specs = [
        (33, (57, 60, 64)),  # Am
        (33, (57, 60, 64)),  # Am
        (38, (50, 53, 57)),  # Dm
        (38, (50, 53, 57)),  # Dm
        (40, (52, 56, 59)),  # E
        (33, (57, 60, 64)),  # Am
    ]

    for bar, (root, stab) in enumerate(bar_specs):
        b0 = bar * 4.0
        # Syncopated bass groove
        pattern = [
            (root, 0.0, 0.45, 108),
            (root, 0.75, 0.25, 92),
            (root + 7, 1.0, 0.40, 98),
            (root + 10, 1.5, 0.40, 96),
            (root + 12, 2.0, 0.45, 106),
            (root + 10, 2.75, 0.25, 90),
            (root + 7, 3.0, 0.40, 98),
            (root + 5, 3.5, 0.40, 94),
        ]
        for pitch, off, dur, vel in pattern:
            bass_notes.append((pitch, b0 + off, dur, vel))

        # Clean off-beat rhythm guitar stabs
        for beat_off in (1.0, 2.5, 3.0):
            for p in stab:
                guitar_notes.append((p, b0 + beat_off, 0.28, 84))

    builder.add_track("Lead Bass (4-String)", channel=1, program=33, notes=bass_notes)
    builder.add_track("Clean Rhythm Guitar", channel=0, program=27, notes=guitar_notes)
    builder.add_track("Studio Drums", channel=9, program=None, notes=_rock_drum_pattern(6))
    return builder.build(smf_format=1)


FIXTURE_SPECS: tuple[FixtureSpec, ...] = (
    FixtureSpec(
        id="blues_shuffle_e",
        title="Twelve-Bar Studio Shuffle",
        artist="Studio Session Band",
        bpm=108.0,
        primary_tuning_id="e_standard",
        description="E Standard clean electric guitar shuffle with walking bass and studio kit.",
        builder=build_blues_shuffle_midi,
        tuning_overrides={1: "e_standard", 2: "bass_4_standard"},
    ),
    FixtureSpec(
        id="drop_d_riff",
        title="Drop D Engine Riff",
        artist="Overdrive Lab",
        bpm=124.0,
        primary_tuning_id="drop_d",
        description="Drop D overdriven power-chord riff and chorus drive with Drop D bass.",
        builder=build_drop_d_riff_midi,
        tuning_overrides={1: "drop_d", 2: "bass_4_drop_d"},
    ),
    FixtureSpec(
        id="open_g_arpeggio",
        title="Open G Porch Arpeggio",
        artist="Acoustic Lab Ensemble",
        bpm=96.0,
        primary_tuning_id="open_g",
        description="Open G steel-string fingerpicking and strummed voicings over electric piano.",
        builder=build_open_g_arpeggio_midi,
        tuning_overrides={1: "open_g"},
    ),
    FixtureSpec(
        id="bass_groove_funk",
        title="Four-String Pocket Study",
        artist="Rhythm Section Collective",
        bpm=114.0,
        primary_tuning_id="bass_4_standard",
        description="Syncopated 4-string bass groove with octave fills and clean guitar stabs.",
        builder=build_bass_groove_midi,
        tuning_overrides={1: "bass_4_standard", 2: "e_standard"},
    ),
)


def get_fixture_spec(fixture_id: str) -> FixtureSpec:
    for spec in FIXTURE_SPECS:
        if spec.id == fixture_id:
            return spec
    raise KeyError(f"Unknown fixture '{fixture_id}'. Available: {[s.id for s in FIXTURE_SPECS]}")


def compile_fixture_chart(spec: FixtureSpec) -> tuple[MidiFile, SongChart]:
    """Build a fixture's MidiFile and compiled SongChart in memory."""
    midi = spec.builder()
    chart = compile_song_chart(
        midi=midi,
        song_id=spec.id,
        title=spec.title,
        artist=spec.artist,
        description=spec.description,
        tuning_overrides=spec.tuning_overrides,
        midi_filename=f"{spec.id}.mid",
        wav_filename=f"{spec.id}.wav",
    )
    return midi, chart


def generate_all_fixtures(
    output_dir: str | Path,
    render_audio: bool = True,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> list[dict[str, object]]:
    """Generate deterministic .mid, .chart.json, optional .wav, and catalog.json in output_dir."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    catalog: list[dict[str, object]] = []

    for spec in FIXTURE_SPECS:
        midi, chart = compile_fixture_chart(spec)
        mid_path = write_midi_file(midi, out / f"{spec.id}.mid")
        chart_path = chart.save_json(out / f"{spec.id}.chart.json")

        wav_size = 0
        if render_audio:
            audio_buf = render_midi_to_audio(midi, sample_rate=sample_rate)
            wav_path = write_wav(audio_buf, out / f"{spec.id}.wav")
            wav_size = wav_path.stat().st_size

        primary_arr = chart.arrangements[0] if chart.arrangements else None
        catalog.append(
            {
                "id": spec.id,
                "title": spec.title,
                "artist": spec.artist,
                "description": spec.description,
                "bpm": chart.bpm,
                "time_signature": list(chart.time_signature),
                "duration_sec": round(chart.duration_sec, 3),
                "primary_tuning_id": spec.primary_tuning_id,
                "midi_file": mid_path.name,
                "chart_file": chart_path.name,
                "wav_file": f"{spec.id}.wav" if render_audio else "",
                "wav_bytes": wav_size,
                "arrangements": [
                    {
                        "id": arr.id,
                        "name": arr.name,
                        "family": arr.instrument_family,
                        "tuning_id": arr.tuning.id,
                        "tuning_name": arr.tuning.name,
                        "note_count": len(arr.notes),
                        "difficulty": arr.difficulty.to_dict(),
                    }
                    for arr in chart.arrangements
                ],
                "difficulty_tier": primary_arr.difficulty.tier if primary_arr else "Beginner",
            }
        )

    (out / "catalog.json").write_text(json.dumps({"songs": catalog}, indent=2) + "\n", encoding="utf-8")
    return catalog
