"""Tests for rs_daw.audio: ADSR, Karplus-Strong, synth waveforms, drums, mixer, analysis, WAV I/O."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from rs_daw.audio import (
    ADSREnvelope,
    AudioBuffer,
    MixerTrack,
    analyze_audio,
    mix_tracks,
    one_pole_lowpass,
    read_wav,
    render_midi_to_audio,
    soft_limit,
    synthesize_drum,
    synthesize_karplus_strong,
    synthesize_waveform,
    write_wav,
)
from rs_daw.midi import MidiBuilder


def test_adsr_envelope_shape() -> None:
    env = ADSREnvelope(attack_sec=0.1, decay_sec=0.2, sustain_level=0.5, release_sec=0.1)
    assert env.gain_at(0.0, 0.5) == pytest.approx(0.0)
    assert env.gain_at(0.05, 0.5) == pytest.approx(0.5)
    assert env.gain_at(0.1, 0.5) == pytest.approx(1.0)
    assert env.gain_at(0.2, 0.5) == pytest.approx(0.75)
    assert env.gain_at(0.4, 0.5) == pytest.approx(0.5)
    assert env.gain_at(0.55, 0.5) == pytest.approx(0.25)
    assert env.gain_at(0.65, 0.5) == pytest.approx(0.0)


def test_karplus_strong_deterministic_and_decaying() -> None:
    s1 = synthesize_karplus_strong(110.0, 0.5, sample_rate=16000, seed=42)
    s2 = synthesize_karplus_strong(110.0, 0.5, sample_rate=16000, seed=42)
    assert s1 == s2
    assert len(s1) == 8000

    early_rms = math.sqrt(sum(x * x for x in s1[:1600]) / 1600)
    late_rms = math.sqrt(sum(x * x for x in s1[-1600:]) / 1600)
    assert early_rms > 0.05
    assert late_rms < early_rms

    driven = synthesize_karplus_strong(110.0, 0.25, sample_rate=16000, drive=0.8, seed=42)
    assert max(abs(x) for x in driven) <= 1.0


@pytest.mark.parametrize("waveform", ["sine", "triangle", "saw", "square", "epiano", "bass_finger"])
def test_waveform_synthesis_all_modes(waveform: str) -> None:
    samples = synthesize_waveform(220.0, 0.2, waveform=waveform, sample_rate=16000, cutoff_hz=2000.0)
    assert len(samples) > 3200
    peak = max(abs(s) for s in samples)
    assert 0.05 < peak <= 1.05


def test_waveform_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        synthesize_waveform(440.0, 0.1, waveform="unknown_wave")


def test_lowpass_attenuates_high_frequency_signal() -> None:
    sr = 16000
    high_sine = [math.sin(2.0 * math.pi * 5500.0 * i / sr) for i in range(1600)]
    filtered = one_pole_lowpass(high_sine, cutoff_hz=400.0, sample_rate=sr)
    in_peak = max(abs(x) for x in high_sine)
    out_peak = max(abs(x) for x in filtered[100:])
    assert out_peak < in_peak * 0.25


@pytest.mark.parametrize("drum", ["kick", "snare", "hihat_closed", "hihat_open", "crash", "tom_low", "rimshot"])
def test_drum_synthesis_produces_audible_transients(drum: str) -> None:
    samples = synthesize_drum(drum, velocity=0.9, sample_rate=16000, seed=7)
    assert len(samples) > 500
    assert max(abs(x) for x in samples) > 0.15


def test_mixer_constant_power_panning_and_soft_limiter() -> None:
    sr = 8000
    tone = [0.6 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(800)]
    left_track = MixerTrack("L", AudioBuffer(sr, tone), gain=1.0, pan=-1.0)
    right_track = MixerTrack("R", AudioBuffer(sr, tone), gain=1.0, pan=1.0)
    muted = MixerTrack("M", AudioBuffer(sr, tone), gain=1.0, pan=0.0, mute=True)

    mixed_left = mix_tracks([left_track, muted], master_gain=1.0)
    assert max(abs(x) for x in mixed_left.left) > 0.5
    assert max(abs(x) for x in (mixed_left.right or [])) < 1e-6

    mixed_both = mix_tracks([left_track, right_track], master_gain=3.0, limit_threshold=0.9)
    assert max(abs(x) for x in mixed_both.left) < 1.0
    assert max(abs(x) for x in (mixed_both.right or [])) < 1.0
    assert soft_limit(5.0, threshold=0.9) < 1.0


def test_audio_analysis_and_wav_roundtrip(tmp_path: Path) -> None:
    sr = 16000
    left = [0.5 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(sr // 2)]
    right = [0.25 * math.sin(2.0 * math.pi * 660.0 * i / sr) for i in range(sr // 2)]
    buf = AudioBuffer(sample_rate=sr, left=left, right=right)

    wav_path = write_wav(buf, tmp_path / "stereo_test.wav")
    loaded = read_wav(wav_path)

    assert loaded.sample_rate == sr
    assert loaded.channels == 2
    assert loaded.frame_count == buf.frame_count
    assert loaded.left[100] == pytest.approx(buf.left[100], abs=1e-3)
    assert (loaded.right or [])[100] == pytest.approx(buf.right[100], abs=1e-3)

    stats = analyze_audio(loaded)
    assert stats.peak == pytest.approx(0.5, abs=0.01)
    assert -15.0 < stats.rms_dbfs < -6.0
    assert stats.clipping_samples == 0
    assert abs(stats.dc_offset) < 0.01


def test_render_midi_to_audio_pipeline() -> None:
    builder = MidiBuilder(bpm=120.0, title="Quick Render")
    builder.add_track("Guitar", channel=0, program=27, notes=[(52, 0.0, 0.5, 100), (55, 0.5, 0.5, 96)])
    builder.add_track("Bass", channel=1, program=33, notes=[(40, 0.0, 1.0, 100)])
    builder.add_track("Drums", channel=9, notes=[(36, 0.0, 0.2, 110), (38, 0.5, 0.2, 105)])
    midi = builder.build()

    buf = render_midi_to_audio(midi, sample_rate=12000)
    stats = analyze_audio(buf)
    assert buf.channels == 2
    assert stats.duration_sec > 0.9
    assert stats.peak > 0.15
    assert stats.peak < 1.0
