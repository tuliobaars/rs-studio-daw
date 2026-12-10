"""Tests for the custom timbre engine in rs_daw.audio: patches, WAV samples, resampling, and the registry."""

from __future__ import annotations

import io
import math
from pathlib import Path
import struct
import wave

import pytest

from rs_daw.audio import (
    BUILTIN_PATCHES,
    ADSREnvelope,
    SampleData,
    SynthPatch,
    TimbreRegistry,
    decode_wav_bytes,
    encode_wav_bytes,
    load_wav_sample,
    read_wav,
    render_midi_to_audio,
    render_patch_note,
    render_sample_note,
    resample_linear,
    synthesize_drum,
    synthesize_karplus_strong,
    synthesize_waveform,
)
from rs_daw.fixtures import get_fixture_spec
from rs_daw.instruments import midi_to_freq
from rs_daw.midi import MidiBuilder


def make_wav(freq: float = 440.0, seconds: float = 0.5, rate: int = 44100, width: int = 2, channels: int = 1, amp: float = 0.5) -> bytes:
    """Deterministic sine WAV in any PCM width (1/2/3/4 bytes) and channel count."""
    full = (1 << (8 * width - 1)) - 1
    frames = bytearray()
    for i in range(int(seconds * rate)):
        value = int(round(amp * full * math.sin(2 * math.pi * freq * i / rate)))
        if width == 1:
            chunk = bytes([value + 128])
        else:
            chunk = value.to_bytes(width, "little", signed=True)
        frames += chunk * channels
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def measured_freq(samples: list[float], rate: int) -> float:
    ups = [i for i in range(1, len(samples)) if samples[i - 1] < 0 <= samples[i]]
    return (len(ups) - 1) / ((ups[-1] - ups[0]) / rate)


# -- WAV decoding ------------------------------------------------------------------------
@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("channels", [1, 2])
def test_decode_wav_all_pcm_widths(width: int, channels: int) -> None:
    buf = decode_wav_bytes(make_wav(width=width, channels=channels, seconds=0.1, rate=8000))
    assert buf.sample_rate == 8000 and buf.channels == channels and buf.frame_count == 800
    assert max(buf.left) == pytest.approx(0.5, abs=0.01)
    assert measured_freq(buf.left, 8000) == pytest.approx(440.0, rel=0.01)


def test_read_wav_still_matches_v1_16bit_semantics(tmp_path: Path) -> None:
    path = tmp_path / "x.wav"
    path.write_bytes(make_wav(seconds=0.05, rate=8000))
    assert read_wav(path).left == decode_wav_bytes(path.read_bytes()).left
    pcm = struct.unpack("<400h", wave.open(str(path)).readframes(400))
    assert read_wav(path).left[:5] == [v / 32767.0 for v in pcm[:5]]


def test_encode_wav_bytes_roundtrip() -> None:
    original = decode_wav_bytes(make_wav(seconds=0.05, rate=8000, channels=2))
    assert decode_wav_bytes(encode_wav_bytes(original)).left == original.left


@pytest.mark.parametrize("blob", [b"", b"RIFF1234WAVEjunk", b"not a wav at all"])
def test_decode_rejects_malformed_wav(blob: bytes) -> None:
    with pytest.raises(ValueError):
        decode_wav_bytes(blob)


def test_decode_rejects_float_wav() -> None:
    good = bytearray(make_wav(seconds=0.01, rate=8000))
    good[20:22] = (3).to_bytes(2, "little")  # WAVE_FORMAT_IEEE_FLOAT
    with pytest.raises(ValueError):
        decode_wav_bytes(bytes(good))


# -- samples & resampling ------------------------------------------------------------------
def test_load_wav_sample_downmixes_and_quantizes_to_16bit() -> None:
    sample = load_wav_sample(make_wav(width=3, channels=2, seconds=0.1, rate=16000), "s1", root_pitch=69)
    assert sample.sample_rate == 16000 and len(sample.frames) == 1600
    assert all(round(f * 32767) == f * 32767 for f in sample.frames[:50])
    again = load_wav_sample(sample.to_wav_bytes(), "s1", root_pitch=69)
    assert again.frames == sample.frames  # memory == disk, bit-exact


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "Bad Id"},
        {"frames": (0.0,) * 8},
        {"sample_rate": 1000},
        {"root_pitch": 200},
        {"loop_start": 10},
        {"loop_start": 50, "loop_end": 40},
        {"loop_start": 0, "loop_end": 5000},
    ],
)
def test_sample_data_validation(kwargs: dict) -> None:
    base = {"id": "ok", "name": "ok", "sample_rate": 8000, "frames": (0.0,) * 100}
    with pytest.raises(ValueError):
        SampleData(**{**base, **kwargs})


def test_sample_length_limit() -> None:
    with pytest.raises(ValueError):
        SampleData(id="long", name="long", sample_rate=4000, frames=(0.0,) * (4000 * 31))


def test_resample_linear() -> None:
    ramp = [float(i) for i in range(101)]
    assert resample_linear(ramp, 100, 100) == ramp
    down = resample_linear(ramp, 100, 50)
    assert len(down) == 51 and down[:3] == [0.0, 2.0, 4.0] and down[-1] == 100.0
    up = resample_linear(ramp, 100, 200)
    assert len(up) == 202 and up[1] == 0.5
    assert resample_linear([], 100, 200) == []
    with pytest.raises(ValueError):
        resample_linear(ramp, 0, 100)


@pytest.mark.parametrize(("pitch", "out_rate"), [(69, 22050), (81, 22050), (57, 16000), (76, 8000), (45, 11025)])
def test_sample_playback_pitch_and_rate_conversion(pitch: int, out_rate: int) -> None:
    sample = load_wav_sample(make_wav(440.0, seconds=0.5, rate=44100), "a4", root_pitch=69, loop_start=0, loop_end=10022)
    rendered = render_sample_note(sample, pitch, 1.0, out_rate, velocity=1.0)
    assert measured_freq(rendered, out_rate) == pytest.approx(midi_to_freq(pitch), rel=0.002)


def test_looped_sample_sustains_and_one_shot_stops() -> None:
    data = make_wav(440.0, seconds=0.25, rate=16000)
    env = ADSREnvelope(0.0, 0.0, 1.0, 0.1)
    looped = load_wav_sample(data, "looped", 69, loop_start=0, loop_end=3600)
    one_shot = load_wav_sample(data, "oneshot", 69)
    assert len(render_sample_note(looped, 69, 2.0, 8000, envelope=env)) == 8000 * 2.1
    assert len(render_sample_note(one_shot, 69, 2.0, 8000, envelope=env)) == pytest.approx(0.25 * 8000, abs=2)
    # An octave down plays the one-shot at half speed: twice as long.
    assert len(render_sample_note(one_shot, 57, 2.0, 8000, envelope=env)) == pytest.approx(0.5 * 8000, abs=2)


def test_pitch_tracking_off_plays_at_root() -> None:
    sample = load_wav_sample(make_wav(440.0, seconds=0.3, rate=8000), "hit", 69)
    flat = render_sample_note(sample, 30, 0.2, 8000, velocity=1.0, pitch_tracking=False)
    assert measured_freq(flat, 8000) == pytest.approx(440.0, rel=0.01)


# -- patches -------------------------------------------------------------------------------
def test_builtin_patches_are_bit_exact_with_v1_synth_calls() -> None:
    by_id = {p.id: p for p in BUILTIN_PATCHES}
    sr, dur, vel, seed = 8000, 0.3, 0.7, 5
    f = midi_to_freq(52)
    expected = {
        "plucked_clean": synthesize_karplus_strong(f, dur + 0.18, sr, 0.996, 0.62, 0.0, vel, seed),
        "plucked_drive": synthesize_karplus_strong(f, dur + 0.22, sr, 0.9975, 0.78, 0.65, vel, seed),
        "plucked_acoustic": synthesize_karplus_strong(f, dur + 0.25, sr, 0.9955, 0.72, 0.0, vel, seed),
        "bass_finger": synthesize_waveform(f, dur, "bass_finger", sr, vel, ADSREnvelope(0.005, 0.10, 0.72, 0.08), 720.0),
        "saw_lead": synthesize_waveform(f, dur, "saw", sr, vel * 0.8, ADSREnvelope(0.01, 0.12, 0.65, 0.12), 1800.0),
        "epiano": synthesize_waveform(f, dur, "epiano", sr, vel * 0.85, ADSREnvelope(0.004, 0.18, 0.45, 0.18)),
        "drum_kit": synthesize_drum("snare", vel, sr, seed),
    }
    for patch_id, reference in expected.items():
        pitch = 38 if patch_id == "drum_kit" else 52
        assert render_patch_note(by_id[patch_id], pitch, dur, vel, sr, seed=seed) == reference, patch_id


def test_registry_render_reproduces_committed_fixture_audio(project_root: Path) -> None:
    """Golden regression: the registry-based renderer matches the committed v1 fixture WAV byte-for-byte."""
    from rs_daw.fixtures import compile_fixture_chart

    midi, _ = compile_fixture_chart(get_fixture_spec("bass_groove_funk"))
    rendered = encode_wav_bytes(render_midi_to_audio(midi, sample_rate=16000))
    assert rendered == (project_root / "fixtures" / "bass_groove_funk.wav").read_bytes()


def test_patch_from_dict_defaults_and_roundtrip() -> None:
    patch = SynthPatch.from_dict({"id": "warm-pad", "engine": "waveform", "waveform": "saw", "cutoff_hz": 900, "envelope": {"attack_sec": 0.3}})
    assert patch.name == "warm-pad" and patch.family == "custom" and not patch.builtin
    assert patch.envelope.attack_sec == 0.3 and patch.envelope.release_sec == ADSREnvelope().release_sec
    assert SynthPatch.from_dict(patch.to_dict()) == patch
    drums = SynthPatch.from_dict({"id": "kit2", "engine": "drum_kit"})
    assert drums.family == "drums"


@pytest.mark.parametrize(
    "payload",
    [
        {"id": "x", "engine": "fm"},
        {"id": "Bad ID", "engine": "waveform"},
        {"id": "x", "engine": "waveform", "wavefrom": "saw"},
        {"id": "x", "engine": "waveform", "waveform": "noise"},
        {"id": "x", "engine": "waveform", "gain": 9},
        {"id": "x", "engine": "waveform", "gain": True},
        {"id": "x", "engine": "waveform", "cutoff_hz": 5},
        {"id": "x", "engine": "karplus", "decay": 1.5},
        {"id": "x", "engine": "waveform", "envelope": {"attack": 1}},
        {"id": "x", "engine": "waveform", "envelope": {"sustain_level": 2}},
        {"id": "x", "engine": "sample"},
        {"id": "x", "engine": "waveform", "sample_id": "s"},
        {"id": "x", "engine": "waveform", "family": "brass"},
        {"id": "x", "engine": "waveform", "name": ""},
        {"id": "x", "engine": "sample", "sample_id": "s", "pitch_tracking": "yes"},
        ["not", "an", "object"],
    ],
)
def test_patch_validation_rejects_bad_json(payload) -> None:
    with pytest.raises(ValueError):
        SynthPatch.from_dict(payload)


def test_patch_gain_and_sample_cutoff_are_applied() -> None:
    sample = load_wav_sample(make_wav(2000.0, seconds=0.2, rate=16000, amp=0.9), "bright", 60)
    plain = SynthPatch.from_dict({"id": "p", "engine": "sample", "sample_id": "bright", "envelope": {"attack_sec": 0}})
    quiet = SynthPatch.from_dict({"id": "q", "engine": "sample", "sample_id": "bright", "gain": 0.5, "envelope": {"attack_sec": 0}})
    dark = SynthPatch.from_dict({"id": "d", "engine": "sample", "sample_id": "bright", "cutoff_hz": 200, "envelope": {"attack_sec": 0}})
    a = render_patch_note(plain, 60, 0.1, 1.0, 16000, sample=sample)
    assert render_patch_note(quiet, 60, 0.1, 1.0, 16000, sample=sample) == [s * 0.5 for s in a]
    assert max(map(abs, render_patch_note(dark, 60, 0.1, 1.0, 16000, sample=sample))) < 0.3 * max(map(abs, a))
    with pytest.raises(ValueError):
        render_patch_note(plain, 60, 0.1, 1.0, 16000, sample=None)


# -- registry ------------------------------------------------------------------------------
def test_registry_builtins_are_protected() -> None:
    reg = TimbreRegistry()
    assert [p.id for p in reg.patches()][:7] == sorted(p.id for p in BUILTIN_PATCHES)
    with pytest.raises(ValueError):
        reg.register_patch({"id": "epiano", "engine": "waveform"}, overwrite=True)
    with pytest.raises(ValueError):
        reg.remove_patch("drum_kit")
    with pytest.raises(KeyError):
        reg.get_patch("missing")


def test_registry_custom_patch_lifecycle() -> None:
    reg = TimbreRegistry()
    reg.register_patch({"id": "pad", "engine": "waveform", "waveform": "triangle"})
    with pytest.raises(ValueError):
        reg.register_patch({"id": "pad", "engine": "waveform"})
    updated = reg.register_patch({"id": "pad", "engine": "waveform", "waveform": "square"}, overwrite=True)
    assert reg.get_patch("pad") == updated
    with pytest.raises(ValueError):
        reg.register_patch({"id": "smp", "engine": "sample", "sample_id": "nope"})
    reg.add_sample(load_wav_sample(make_wav(seconds=0.1, rate=8000), "nope", 69))
    reg.register_patch({"id": "smp", "engine": "sample", "sample_id": "nope"})
    with pytest.raises(ValueError):
        reg.remove_sample("nope")  # still referenced by 'smp'
    reg.remove_patch("smp")
    reg.remove_sample("nope")
    reg.remove_patch("pad")
    assert not reg.has_patch("pad") and reg.samples() == []


def test_registry_persistence_roundtrip(tmp_path: Path) -> None:
    reg = TimbreRegistry(storage_dir=tmp_path)
    reg.add_sample(load_wav_sample(make_wav(330.0, seconds=0.2, rate=22050, width=3), "pluck", 64, loop_start=100, loop_end=2000))
    reg.register_patch({"id": "pluck-keys", "name": "Pluck Keys", "engine": "sample", "sample_id": "pluck", "family": "keyboard"})
    reg.register_patch({"id": "buzz", "engine": "waveform", "waveform": "saw", "cutoff_hz": 1200})
    assert sorted(p.name for p in (tmp_path / "timbres").iterdir()) == ["buzz.json", "pluck-keys.json"]

    reloaded = TimbreRegistry(storage_dir=tmp_path)
    assert reloaded.get_patch("pluck-keys") == reg.get_patch("pluck-keys")
    assert reloaded.get_sample("pluck") == reg.get_sample("pluck")
    assert reloaded.render_note("pluck-keys", 60, 0.3, sample_rate=8000) == reg.render_note("pluck-keys", 60, 0.3, sample_rate=8000)

    reloaded.remove_patch("buzz")
    assert not (tmp_path / "timbres" / "buzz.json").exists()


def test_render_midi_with_custom_timbre_mix_and_explicit_drum_override() -> None:
    reg = TimbreRegistry()
    reg.add_sample(load_wav_sample(make_wav(220.0, seconds=0.3, rate=8000), "tone", 57))
    reg.register_patch({"id": "tone-kit", "engine": "sample", "sample_id": "tone", "family": "drums", "pitch_tracking": False})
    builder = MidiBuilder(bpm=120)
    builder.add_track("Keys", channel=0, program=4, notes=[(60, 0.0, 1.0, 100)])
    builder.add_track("Drums", channel=9, notes=[(36, 0.0, 0.5, 100)])
    midi = builder.build()

    default = render_midi_to_audio(midi, sample_rate=8000, registry=reg)
    custom = render_midi_to_audio(midi, sample_rate=8000, registry=reg, track_presets={2: "tone-kit"})
    assert default.left != custom.left  # explicit timbre beats the channel-10 drum default

    silent = render_midi_to_audio(midi, sample_rate=8000, track_mix={1: (0.0, 0.0), 2: (0.0, 0.0)})
    assert max(map(abs, silent.left)) == 0.0
    with pytest.raises(KeyError):
        render_midi_to_audio(midi, sample_rate=8000, track_presets={1: "not-a-timbre"})


def test_render_preview_validation() -> None:
    reg = TimbreRegistry()
    buf = reg.render_preview("epiano", pitch=72, duration_sec=0.2, sample_rate=8000)
    assert buf.channels == 1 and buf.frame_count > 0.2 * 8000
    for kwargs in ({"pitch": 128}, {"duration_sec": 0.0}, {"duration_sec": 11.0}):
        with pytest.raises(ValueError):
            reg.render_preview("epiano", **kwargs)
