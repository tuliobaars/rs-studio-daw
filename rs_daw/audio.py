"""Pure-Python PCM audio synthesis, multi-track stereo mixing, RMS/peak analysis, and WAV I/O."""

from __future__ import annotations

import io
import json
import math
import random
import re
import struct
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO

from rs_daw.effects import (
    FILTER_OPEN_HZ,
    REVERB_RETURN_GAIN,
    attack_ramp,
    biquad_lowpass,
    chorus,
    drive_shape,
    filter_q_db,
    reverb,
)
from rs_daw.instruments import GM_DRUM_MAP, lookup_gm_program, midi_to_freq
from rs_daw.midi import MidiFile

DEFAULT_SAMPLE_RATE = 22050
TWO_PI = 2.0 * math.pi


@dataclass(frozen=True)
class ADSREnvelope:
    """Linear attack/decay/release amplitude envelope."""

    attack_sec: float = 0.008
    decay_sec: float = 0.12
    sustain_level: float = 0.65
    release_sec: float = 0.10

    def gain_at(self, time_sec: float, note_duration_sec: float) -> float:
        if time_sec < 0.0:
            return 0.0
        if time_sec >= note_duration_sec:
            if self.release_sec <= 0.0:
                return 0.0
            rel_t = time_sec - note_duration_sec
            if rel_t >= self.release_sec:
                return 0.0
            # Compute release starting level
            start_level = self._pre_release_level(note_duration_sec)
            return start_level * (1.0 - rel_t / self.release_sec)
        return self._pre_release_level(time_sec)

    def _pre_release_level(self, time_sec: float) -> float:
        if self.attack_sec > 0.0 and time_sec < self.attack_sec:
            return time_sec / self.attack_sec
        t_after_attack = time_sec - self.attack_sec
        if self.decay_sec > 0.0 and t_after_attack < self.decay_sec:
            frac = t_after_attack / self.decay_sec
            return 1.0 - frac * (1.0 - self.sustain_level)
        return self.sustain_level

    def apply(self, samples: Sequence[float], sample_rate: int, note_duration_sec: float) -> list[float]:
        inv_sr = 1.0 / float(sample_rate)
        return [s * self.gain_at(i * inv_sr, note_duration_sec) for i, s in enumerate(samples)]


@dataclass
class AudioBuffer:
    """Floating-point PCM audio buffer normalized to [-1.0, 1.0]."""

    sample_rate: int
    left: list[float]
    right: list[float] | None = None

    @property
    def channels(self) -> int:
        return 2 if self.right is not None else 1

    @property
    def frame_count(self) -> int:
        return len(self.left)

    @property
    def duration_sec(self) -> float:
        if self.sample_rate <= 0:
            return 0.0
        return len(self.left) / float(self.sample_rate)

    def to_mono(self) -> AudioBuffer:
        if self.right is None:
            return AudioBuffer(self.sample_rate, list(self.left), None)
        mono = [0.5 * (l + r) for l, r in zip(self.left, self.right)]
        return AudioBuffer(self.sample_rate, mono, None)

    def to_stereo(self) -> AudioBuffer:
        if self.right is not None:
            return AudioBuffer(self.sample_rate, list(self.left), list(self.right))
        return AudioBuffer(self.sample_rate, list(self.left), list(self.left))

    def copy(self) -> AudioBuffer:
        return AudioBuffer(
            self.sample_rate,
            list(self.left),
            list(self.right) if self.right is not None else None,
        )


@dataclass(frozen=True)
class AudioStats:
    """Level and dynamic range metrics for an AudioBuffer."""

    duration_sec: float
    sample_rate: int
    channels: int
    frame_count: int
    peak: float
    rms: float
    peak_dbfs: float
    rms_dbfs: float
    crest_factor_db: float
    dc_offset: float
    clipping_samples: int

    def to_dict(self) -> dict[str, object]:
        return {
            "duration_sec": round(self.duration_sec, 4),
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "frame_count": self.frame_count,
            "peak": round(self.peak, 6),
            "rms": round(self.rms, 6),
            "peak_dbfs": round(self.peak_dbfs, 2),
            "rms_dbfs": round(self.rms_dbfs, 2),
            "crest_factor_db": round(self.crest_factor_db, 2),
            "dc_offset": round(self.dc_offset, 6),
            "clipping_samples": self.clipping_samples,
        }


@dataclass(frozen=True)
class MixerTrack:
    """Single channel strip feeding the multi-track stereo mixer."""

    name: str
    buffer: AudioBuffer
    gain: float = 1.0
    pan: float = 0.0  # -1.0 (hard left) to +1.0 (hard right)
    mute: bool = False


def one_pole_lowpass(samples: Sequence[float], cutoff_hz: float, sample_rate: int) -> list[float]:
    """Apply a first-order IIR low-pass filter to a mono sample list."""
    if not samples or cutoff_hz <= 0 or cutoff_hz >= sample_rate * 0.49:
        return list(samples)
    rc = 1.0 / (TWO_PI * cutoff_hz)
    dt = 1.0 / float(sample_rate)
    alpha = dt / (rc + dt)
    out: list[float] = [0.0] * len(samples)
    y = samples[0] * alpha
    out[0] = y
    for i in range(1, len(samples)):
        y = y + alpha * (samples[i] - y)
        out[i] = y
    return out


def soft_limit(sample: float, threshold: float = 0.92, ceiling: float = 0.998) -> float:
    """Transparent soft-knee limiter mapping arbitrary amplitudes into (-ceiling, ceiling)."""
    abs_s = abs(sample)
    if abs_s <= threshold:
        return sample
    sign = 1.0 if sample >= 0.0 else -1.0
    headroom = max(1e-6, ceiling - threshold)
    excess = (abs_s - threshold) / headroom
    return sign * (threshold + headroom * math.tanh(excess))


def synthesize_karplus_strong(
    freq_hz: float,
    duration_sec: float,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    decay: float = 0.996,
    brightness: float = 0.55,
    drive: float = 0.0,
    velocity: float = 0.85,
    seed: int = 0,
) -> list[float]:
    """Synthesize a plucked guitar/bass string using deterministic Karplus-Strong delay feedback."""
    if freq_hz <= 0 or duration_sec <= 0:
        return []
    total_samples = max(1, int(round(duration_sec * sample_rate)))
    period = max(2, int(round(sample_rate / freq_hz)))

    rng = random.Random(seed + int(freq_hz * 100))
    # Initialize delay line with zero-mean band-limited noise burst
    raw_noise = [rng.uniform(-1.0, 1.0) for _ in range(period)]
    mean_noise = sum(raw_noise) / period
    ring = [x - mean_noise for x in raw_noise]

    # Pre-smooth burst slightly according to brightness (0 = mellow/bass, 1 = bright/pick)
    b = max(0.05, min(0.98, brightness))
    if b < 0.95:
        smoothed = list(ring)
        for i in range(1, period):
            smoothed[i] = b * ring[i] + (1.0 - b) * smoothed[i - 1]
        ring = smoothed

    out = [0.0] * total_samples
    idx = 0
    prev_val = ring[-1]
    fade_len = min(total_samples, max(16, int(0.03 * sample_rate)))
    fade_start = total_samples - fade_len
    drive_gain = 1.0 + max(0.0, drive) * 4.5
    amp = max(0.0, min(1.0, velocity))

    for n in range(total_samples):
        curr = ring[idx]
        sample = curr
        if drive > 0.0:
            sample = math.tanh(sample * drive_gain) / math.tanh(drive_gain)
        if n >= fade_start:
            sample *= (total_samples - n) / float(fade_len)
        out[n] = sample * amp

        # Averaging low-pass feedback filter
        next_val = decay * (0.5 * (curr + prev_val))
        prev_val = curr
        ring[idx] = next_val
        idx += 1
        if idx == period:
            idx = 0
    return out


def synthesize_waveform(
    freq_hz: float,
    duration_sec: float,
    waveform: str = "sine",
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    velocity: float = 0.8,
    envelope: ADSREnvelope | None = None,
    cutoff_hz: float | None = None,
) -> list[float]:
    """Synthesize an additive/subtractive tone (sine, triangle, saw, square, epiano, bass_finger)."""
    if freq_hz <= 0 or duration_sec <= 0:
        return []
    env = envelope or ADSREnvelope()
    total_sec = duration_sec + env.release_sec
    total_samples = max(1, int(round(total_sec * sample_rate)))
    inv_sr = 1.0 / float(sample_rate)
    amp = max(0.0, min(1.0, velocity))
    samples = [0.0] * total_samples

    wf = waveform.lower()
    if wf == "sine":
        step = TWO_PI * freq_hz * inv_sr
        for i in range(total_samples):
            samples[i] = math.sin(step * i)
    elif wf == "triangle":
        for i in range(total_samples):
            phase = (freq_hz * i * inv_sr) % 1.0
            samples[i] = 4.0 * abs(phase - 0.5) - 1.0
    elif wf == "saw":
        for i in range(total_samples):
            phase = (freq_hz * i * inv_sr) % 1.0
            samples[i] = 2.0 * phase - 1.0
    elif wf == "square":
        for i in range(total_samples):
            phase = (freq_hz * i * inv_sr) % 1.0
            samples[i] = 1.0 if phase < 0.5 else -1.0
    elif wf == "epiano":
        w1 = TWO_PI * freq_hz * inv_sr
        for i in range(total_samples):
            t = i * inv_sr
            tine_decay = math.exp(-t * 7.5)
            s = (
                0.70 * math.sin(w1 * i)
                + 0.22 * math.sin(2.0 * w1 * i) * math.exp(-t * 2.5)
                + 0.14 * math.sin(3.0 * w1 * i) * tine_decay
                + 0.08 * math.sin(7.0 * w1 * i) * tine_decay
            )
            samples[i] = s
    elif wf == "bass_finger":
        w1 = TWO_PI * freq_hz * inv_sr
        for i in range(total_samples):
            t = i * inv_sr
            harm_decay = math.exp(-t * 6.0)
            samples[i] = (
                0.78 * math.sin(w1 * i)
                + 0.28 * math.sin(2.0 * w1 * i) * harm_decay
                + 0.10 * math.sin(3.0 * w1 * i) * harm_decay
            )
    else:
        raise ValueError(f"Unsupported waveform: {waveform!r}")

    if cutoff_hz is not None:
        samples = one_pole_lowpass(samples, cutoff_hz=cutoff_hz, sample_rate=sample_rate)

    shaped = env.apply(samples, sample_rate=sample_rate, note_duration_sec=duration_sec)
    return [s * amp for s in shaped]


def synthesize_drum(
    drum_type: str,
    velocity: float = 0.9,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 0,
) -> list[float]:
    """Synthesize a single percussion hit (kick, snare, hihat_closed, hihat_open, crash, tom_*)."""
    rng = random.Random(seed + sum(ord(ch) for ch in drum_type))
    amp = max(0.0, min(1.0, velocity))
    inv_sr = 1.0 / float(sample_rate)

    if drum_type == "kick":
        n_samples = int(0.32 * sample_rate)
        out = [0.0] * n_samples
        phase = 0.0
        for i in range(n_samples):
            t = i * inv_sr
            freq = 48.0 + 112.0 * math.exp(-t * 32.0)
            phase += TWO_PI * freq * inv_sr
            body = math.sin(phase) * math.exp(-t * 11.5)
            click = math.sin(TWO_PI * 1400.0 * t) * math.exp(-t * 140.0) * 0.25
            out[i] = (body + click) * amp
        return out

    if drum_type in ("snare", "rimshot", "clap"):
        n_samples = int(0.24 * sample_rate)
        out = [0.0] * n_samples
        prev_noise = 0.0
        for i in range(n_samples):
            t = i * inv_sr
            raw_n = rng.uniform(-1.0, 1.0)
            hp_noise = raw_n - 0.7 * prev_noise
            prev_noise = raw_n
            body_freq = 185.0 if drum_type == "snare" else 340.0
            body = math.sin(TWO_PI * body_freq * t) * math.exp(-t * 24.0) * (0.45 if drum_type == "snare" else 0.3)
            snap = hp_noise * math.exp(-t * (18.0 if drum_type == "snare" else 28.0)) * 0.75
            out[i] = (body + snap) * amp
        return out

    if drum_type in ("hihat_closed", "hihat_open", "crash", "ride"):
        dur = 0.09 if drum_type == "hihat_closed" else (0.34 if drum_type == "hihat_open" else 0.65)
        decay_rate = 48.0 if drum_type == "hihat_closed" else (9.5 if drum_type == "hihat_open" else 4.2)
        n_samples = int(dur * sample_rate)
        out = [0.0] * n_samples
        prev = 0.0
        metal_freqs = (317.0, 463.0, 619.0, 811.0)
        for i in range(n_samples):
            t = i * inv_sr
            raw_n = rng.uniform(-1.0, 1.0)
            hp = raw_n - 0.85 * prev
            prev = raw_n
            metallic = sum(1.0 if math.sin(TWO_PI * f * t) >= 0 else -1.0 for f in metal_freqs) * 0.12
            env = math.exp(-t * decay_rate)
            out[i] = (0.75 * hp + 0.25 * metallic) * env * amp * 0.75
        return out

    # Toms (low / mid / high)
    base_freq = {"tom_low": 88.0, "tom_mid": 124.0, "tom_high": 168.0}.get(drum_type, 110.0)
    n_samples = int(0.30 * sample_rate)
    out = [0.0] * n_samples
    phase = 0.0
    for i in range(n_samples):
        t = i * inv_sr
        freq = base_freq + base_freq * 0.45 * math.exp(-t * 18.0)
        phase += TWO_PI * freq * inv_sr
        out[i] = math.sin(phase) * math.exp(-t * 10.0) * amp
    return out


def mix_tracks(
    tracks: Sequence[MixerTrack],
    master_gain: float = 0.9,
    limit_threshold: float = 0.92,
) -> AudioBuffer:
    """Mix mono or stereo tracks into a stereo AudioBuffer with constant-power panning and soft limiting."""
    active = [t for t in tracks if not t.mute and t.buffer.frame_count > 0]
    if not active:
        sr = tracks[0].buffer.sample_rate if tracks else DEFAULT_SAMPLE_RATE
        return AudioBuffer(sample_rate=sr, left=[], right=[])

    sample_rate = active[0].buffer.sample_rate
    for track in active:
        if track.buffer.sample_rate != sample_rate:
            raise ValueError(
                f"Sample rate mismatch in mixer: expected {sample_rate}, got {track.buffer.sample_rate} on {track.name}"
            )

    max_len = max(t.buffer.frame_count for t in active)
    mix_l = [0.0] * max_len
    mix_r = [0.0] * max_len

    for track in active:
        pan = max(-1.0, min(1.0, track.pan))
        angle = (pan + 1.0) * 0.25 * math.pi  # 0..pi/2
        gain_l = math.cos(angle) * track.gain
        gain_r = math.sin(angle) * track.gain
        src_l = track.buffer.left
        src_r = track.buffer.right if track.buffer.right is not None else src_l
        for i in range(len(src_l)):
            mix_l[i] += src_l[i] * gain_l
            mix_r[i] += src_r[i] * gain_r

    out_l = [soft_limit(s * master_gain, threshold=limit_threshold) for s in mix_l]
    out_r = [soft_limit(s * master_gain, threshold=limit_threshold) for s in mix_r]
    return AudioBuffer(sample_rate=sample_rate, left=out_l, right=out_r)


def analyze_audio(buffer: AudioBuffer) -> AudioStats:
    """Compute peak, RMS, dBFS, crest factor, DC offset, and clipping count."""
    samples = list(buffer.left)
    if buffer.right is not None:
        samples.extend(buffer.right)

    if not samples:
        return AudioStats(
            duration_sec=0.0,
            sample_rate=buffer.sample_rate,
            channels=buffer.channels,
            frame_count=0,
            peak=0.0,
            rms=0.0,
            peak_dbfs=-120.0,
            rms_dbfs=-120.0,
            crest_factor_db=0.0,
            dc_offset=0.0,
            clipping_samples=0,
        )

    peak = 0.0
    sq_sum = 0.0
    val_sum = 0.0
    clip_count = 0
    for s in samples:
        a = abs(s)
        peak = max(peak, a)
        if a >= 0.999:
            clip_count += 1
        sq_sum += s * s
        val_sum += s

    n = len(samples)
    rms = math.sqrt(sq_sum / n)
    dc = val_sum / n
    peak_db = 20.0 * math.log10(peak) if peak > 1e-9 else -120.0
    rms_db = 20.0 * math.log10(rms) if rms > 1e-9 else -120.0
    crest = max(0.0, peak_db - rms_db)

    return AudioStats(
        duration_sec=buffer.duration_sec,
        sample_rate=buffer.sample_rate,
        channels=buffer.channels,
        frame_count=buffer.frame_count,
        peak=peak,
        rms=rms,
        peak_dbfs=peak_db,
        rms_dbfs=rms_db,
        crest_factor_db=crest,
        dc_offset=dc,
        clipping_samples=clip_count,
    )


def _write_wav_stream(buffer: AudioBuffer, stream: BinaryIO) -> None:
    n_frames = buffer.frame_count
    if buffer.channels == 1:
        pcm = [max(-32768, min(32767, int(round(s * 32767.0)))) for s in buffer.left]
        raw = struct.pack(f"<{len(pcm)}h", *pcm) if pcm else b""
    else:
        assert buffer.right is not None
        interleaved: list[int] = [0] * (n_frames * 2)
        for i in range(n_frames):
            interleaved[2 * i] = max(-32768, min(32767, int(round(buffer.left[i] * 32767.0))))
            interleaved[2 * i + 1] = max(-32768, min(32767, int(round(buffer.right[i] * 32767.0))))
        raw = struct.pack(f"<{len(interleaved)}h", *interleaved) if interleaved else b""

    with wave.open(stream, "wb") as wf:
        wf.setnchannels(buffer.channels)
        wf.setsampwidth(2)
        wf.setframerate(buffer.sample_rate)
        wf.writeframes(raw)


def write_wav(buffer: AudioBuffer, path: str | Path) -> Path:
    """Write an AudioBuffer to a 16-bit signed PCM WAV file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as fh:
        _write_wav_stream(buffer, fh)
    return target


def _validate_pcm_wav_format(data: bytes) -> None:
    """Ensure the RIFF/WAVE header contains a `fmt ` chunk with wFormatTag == 1 (PCM)."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("Unsupported or malformed WAV data: missing RIFF/WAVE header")
    offset = 12
    data_len = len(data)
    while offset + 8 <= data_len:
        chunk_id = data[offset : offset + 4]
        (chunk_size,) = struct.unpack_from("<I", data, offset + 4)
        payload_start = offset + 8
        if chunk_id == b"fmt ":
            if chunk_size < 2 or payload_start + 2 > data_len:
                raise ValueError("Unsupported or malformed WAV data: truncated fmt chunk")
            (format_tag,) = struct.unpack_from("<H", data, payload_start)
            if format_tag != 1:
                raise ValueError(f"Unsupported WAV format tag {format_tag}: only integer PCM (1) is supported")
            return
        offset = payload_start + chunk_size + (chunk_size & 1)
    raise ValueError("Unsupported or malformed WAV data: missing fmt chunk")


def decode_wav_bytes(data: bytes) -> AudioBuffer:
    """Decode uncompressed 8/16/24/32-bit integer PCM WAV bytes (mono or stereo) into an AudioBuffer."""
    _validate_pcm_wav_format(data)
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            n_frames = wf.getnframes()
            raw = wf.readframes(n_frames)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Unsupported or malformed WAV data: {exc}") from exc

    if channels not in (1, 2):
        raise ValueError(f"Only mono or stereo WAV files are supported, got {channels} channels")
    n_frames = len(raw) // (sampwidth * channels)  # tolerate truncated data chunks
    total = n_frames * channels

    if sampwidth == 2:
        ints: Sequence[int] = struct.unpack(f"<{total}h", raw[: total * 2]) if total else ()
        scale = 1.0 / 32767.0
    elif sampwidth == 1:  # 8-bit WAV is unsigned with a 128 midpoint
        ints = [b - 128 for b in raw[:total]]
        scale = 1.0 / 127.0
    elif sampwidth == 3:
        ints = [int.from_bytes(raw[3 * i : 3 * i + 3], "little", signed=True) for i in range(total)]
        scale = 1.0 / 8388607.0
    elif sampwidth == 4:
        ints = struct.unpack(f"<{total}i", raw[: total * 4]) if total else ()
        scale = 1.0 / 2147483647.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth * 8}-bit")

    if channels == 1:
        left = [max(-1.0, min(1.0, v * scale)) for v in ints]
        return AudioBuffer(sample_rate=sample_rate, left=left, right=None)
    left = [max(-1.0, min(1.0, ints[2 * i] * scale)) for i in range(n_frames)]
    right = [max(-1.0, min(1.0, ints[2 * i + 1] * scale)) for i in range(n_frames)]
    return AudioBuffer(sample_rate=sample_rate, left=left, right=right)


def read_wav(path: str | Path) -> AudioBuffer:
    """Read an uncompressed integer-PCM WAV file (8/16/24/32-bit, mono or stereo) into an AudioBuffer."""
    return decode_wav_bytes(Path(path).read_bytes())


def encode_wav_bytes(buffer: AudioBuffer) -> bytes:
    """Serialize an AudioBuffer to 16-bit PCM WAV bytes (in memory)."""
    target = io.BytesIO()
    _write_wav_stream(buffer, target)
    return target.getvalue()


# ----------------------------------------------------------------------------------------
# Custom timbre engine: JSON synth patches, WAV samples, and the timbre registry
# ----------------------------------------------------------------------------------------
TIMBRE_ENGINES = ("karplus", "waveform", "sample", "drum_kit", "library")
USER_ENGINES = ("karplus", "waveform", "sample", "drum_kit")  # "library" patches come from the preset catalog
TIMBRE_FAMILIES = ("guitar", "bass", "keyboard", "drums", "custom")
WAVEFORMS = ("sine", "triangle", "saw", "square", "epiano", "bass_finger")
TIMBRE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
MAX_SAMPLE_SECONDS = 30.0
MAX_NOTE_SECONDS = 2.5  # v1 renderer caps held notes at 2.5 s
LIBRARY_MAX_NOTE_SECONDS = 16.0  # sampled library voices may hold (looped) notes longer
REFERENCE_VELOCITY = 100 / 127  # the fixed level used when velocity sensitivity is 0


def validate_timbre_id(value: object, what: str = "timbre id") -> str:
    if not isinstance(value, str) or not TIMBRE_ID_RE.match(value):
        raise ValueError(f"Invalid {what} {value!r}: use 1-48 chars of a-z, 0-9, '_' or '-' (starting alphanumeric)")
    return value


def _num(payload: Mapping[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"'{key}' must be a number, got {value!r}")
    if not (lo <= value <= hi):
        raise ValueError(f"'{key}' must be within [{lo}, {hi}], got {value}")
    return float(value)


def envelope_from_dict(payload: Mapping[str, Any] | None, default: ADSREnvelope | None = None) -> ADSREnvelope:
    base = default or ADSREnvelope()
    if payload is None:
        return base
    if not isinstance(payload, Mapping):
        raise ValueError("'envelope' must be an object")
    unknown = set(payload) - {"attack_sec", "decay_sec", "sustain_level", "release_sec"}
    if unknown:
        raise ValueError(f"Unknown envelope field(s): {sorted(unknown)}")
    return ADSREnvelope(
        attack_sec=_num(payload, "attack_sec", base.attack_sec, 0.0, 10.0),
        decay_sec=_num(payload, "decay_sec", base.decay_sec, 0.0, 10.0),
        sustain_level=_num(payload, "sustain_level", base.sustain_level, 0.0, 1.0),
        release_sec=_num(payload, "release_sec", base.release_sec, 0.0, 10.0),
    )


def envelope_to_dict(env: ADSREnvelope) -> dict[str, float]:
    return {
        "attack_sec": env.attack_sec,
        "decay_sec": env.decay_sec,
        "sustain_level": env.sustain_level,
        "release_sec": env.release_sec,
    }


@dataclass(frozen=True)
class SynthPatch:
    """A named, JSON-serializable instrument voice rendered by one of the timbre engines.

    * ``karplus``  — plucked string (``decay``, ``brightness``, ``drive``, ``tail_sec`` ring-out)
    * ``waveform`` — additive/subtractive oscillator (``waveform``, ``envelope``, ``cutoff_hz``)
    * ``sample``   — resampled WAV sample (``sample_id``, ``envelope``, ``pitch_tracking``)
    * ``drum_kit`` — GM percussion map (pitch selects kick/snare/hat/...)
    * ``library``  — a RockShiny multi-sample preset (rs_daw.library). Both the browser and the
      pure-Python renderer (``rs_daw.sampler``) play the real samples; if a sample pack cannot
      be decoded the renderer falls back to a stand-in voice shaped by the preset's controls.

    ``one_shot`` (sample engine) plays the whole sample whatever the note length (drum hits).
    ``resonance`` (0..1) turns the ``cutoff_hz`` low-pass into a resonant Web-Audio-style biquad;
    ``drive`` also saturates ``waveform``/``sample`` voices; ``velocity_sensitivity`` (0..1) blends
    between a fixed level (0) and full velocity response (1, the default).
    """

    id: str
    name: str
    engine: str
    family: str = "custom"
    description: str = ""
    gain: float = 1.0
    velocity_scale: float = 1.0
    decay: float = 0.996
    brightness: float = 0.62
    drive: float = 0.0
    tail_sec: float = 0.18
    waveform: str = "sine"
    envelope: ADSREnvelope = ADSREnvelope()
    cutoff_hz: float | None = None
    sample_id: str | None = None
    pitch_tracking: bool = True
    builtin: bool = False
    library_id: str | None = None
    gm_program: int | None = None
    info: Mapping[str, Any] | None = None
    resonance: float = 0.0
    velocity_sensitivity: float = 1.0
    one_shot: bool = False

    @property
    def source(self) -> str:
        if self.library_id is not None:
            return "library"
        return "builtin" if self.builtin else "custom"

    _FIELDS = (
        "id", "name", "engine", "family", "description", "gain", "velocity_scale", "decay", "brightness",
        "drive", "tail_sec", "waveform", "envelope", "cutoff_hz", "sample_id", "pitch_tracking",
        "resonance", "velocity_sensitivity", "one_shot",
    )  # fmt: skip

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SynthPatch:
        """Validate and build a patch from JSON; unknown keys are rejected to catch typos."""
        if not isinstance(payload, Mapping):
            raise ValueError("Patch must be a JSON object")
        unknown = set(payload) - set(cls._FIELDS) - {"builtin", "source"}  # output-only fields
        if unknown:
            raise ValueError(f"Unknown patch field(s): {sorted(unknown)}")
        patch_id = validate_timbre_id(payload.get("id"))
        engine = payload.get("engine")
        if engine not in USER_ENGINES:
            raise ValueError(f"'engine' must be one of {list(USER_ENGINES)}, got {engine!r}")
        family = payload.get("family", "drums" if engine == "drum_kit" else "custom")
        if family not in TIMBRE_FAMILIES:
            raise ValueError(f"'family' must be one of {list(TIMBRE_FAMILIES)}, got {family!r}")
        name = payload.get("name", patch_id)
        description = payload.get("description", "")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("'name' must be a non-empty string of at most 80 characters")
        if not isinstance(description, str) or len(description) > 400:
            raise ValueError("'description' must be a string of at most 400 characters")
        waveform = payload.get("waveform", "sine")
        if waveform not in WAVEFORMS:
            raise ValueError(f"'waveform' must be one of {list(WAVEFORMS)}, got {waveform!r}")
        cutoff = payload.get("cutoff_hz")
        if cutoff is not None:
            cutoff = _num(payload, "cutoff_hz", 0.0, 20.0, 20000.0)
        sample_id = payload.get("sample_id")
        if engine == "sample":
            validate_timbre_id(sample_id, "sample_id")
        elif sample_id is not None:
            raise ValueError("'sample_id' is only valid for the 'sample' engine")
        pitch_tracking = payload.get("pitch_tracking", True)
        if not isinstance(pitch_tracking, bool):
            raise ValueError("'pitch_tracking' must be true or false")
        one_shot = payload.get("one_shot", False)
        if not isinstance(one_shot, bool):
            raise ValueError("'one_shot' must be true or false")
        if one_shot and engine != "sample":
            raise ValueError("'one_shot' is only valid for the 'sample' engine")
        default_env = ADSREnvelope(0.002, 0.0, 1.0, 0.08) if engine == "sample" else ADSREnvelope()
        return cls(
            id=patch_id,
            name=name.strip(),
            engine=engine,
            family=family,
            description=description,
            gain=_num(payload, "gain", 1.0, 0.0, 4.0),
            velocity_scale=_num(payload, "velocity_scale", 1.0, 0.0, 2.0),
            decay=_num(payload, "decay", 0.996, 0.9, 0.99999),
            brightness=_num(payload, "brightness", 0.62, 0.0, 1.0),
            drive=_num(payload, "drive", 0.0, 0.0, 4.0),
            tail_sec=_num(payload, "tail_sec", 0.18, 0.0, 5.0),
            waveform=waveform,
            envelope=envelope_from_dict(payload.get("envelope"), default_env),
            cutoff_hz=cutoff,
            sample_id=sample_id,
            pitch_tracking=pitch_tracking,
            builtin=False,
            resonance=_num(payload, "resonance", 0.0, 0.0, 1.0),
            velocity_sensitivity=_num(payload, "velocity_sensitivity", 1.0, 0.0, 1.0),
            one_shot=one_shot,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "engine": self.engine,
            "family": self.family,
            "description": self.description,
            "gain": self.gain,
            "velocity_scale": self.velocity_scale,
            "builtin": self.builtin,
            "source": self.source,
        }
        if self.engine == "library":
            out["library"] = dict(self.info or {})
            out["gm_program"] = self.gm_program
            return out
        if self.engine == "karplus":
            out.update(decay=self.decay, brightness=self.brightness, drive=self.drive, tail_sec=self.tail_sec)
        elif self.engine == "waveform":
            out.update(waveform=self.waveform, envelope=envelope_to_dict(self.envelope), cutoff_hz=self.cutoff_hz)
        elif self.engine == "sample":
            out.update(
                sample_id=self.sample_id,
                envelope=envelope_to_dict(self.envelope),
                cutoff_hz=self.cutoff_hz,
                pitch_tracking=self.pitch_tracking,
                one_shot=self.one_shot,
            )
        if self.engine in ("waveform", "sample"):
            out.update(resonance=self.resonance, drive=self.drive, velocity_sensitivity=self.velocity_sensitivity)
        elif self.velocity_sensitivity != 1.0:
            out["velocity_sensitivity"] = self.velocity_sensitivity
        return out


BUILTIN_PATCHES: tuple[SynthPatch, ...] = (
    SynthPatch(
        id="plucked_clean", name="Clean Electric Guitar", engine="karplus", family="guitar",
        description="Balanced clean Karplus-Strong string.", decay=0.996, brightness=0.62, tail_sec=0.18, builtin=True,
    ),
    SynthPatch(
        id="plucked_drive", name="Overdrive Guitar", engine="karplus", family="guitar",
        description="Saturated, soft-clipped rock string.", decay=0.9975, brightness=0.78, drive=0.65,
        tail_sec=0.22, builtin=True,
    ),
    SynthPatch(
        id="plucked_acoustic", name="Acoustic Steel Guitar", engine="karplus", family="guitar",
        description="Bright acoustic steel string with body decay.", decay=0.9955, brightness=0.72,
        tail_sec=0.25, builtin=True,
    ),
    SynthPatch(
        id="bass_finger", name="Finger Bass", engine="waveform", family="bass",
        description="Warm fingerstyle bass with reinforced fundamental.", waveform="bass_finger",
        envelope=ADSREnvelope(0.005, 0.10, 0.72, 0.08), cutoff_hz=720.0, builtin=True,
    ),
    SynthPatch(
        id="saw_lead", name="Analog Saw Lead", engine="waveform", family="keyboard",
        description="Low-passed sawtooth synth.", waveform="saw", velocity_scale=0.8,
        envelope=ADSREnvelope(0.01, 0.12, 0.65, 0.12), cutoff_hz=1800.0, builtin=True,
    ),
    SynthPatch(
        id="epiano", name="Electric Piano", engine="waveform", family="keyboard",
        description="Additive bell-tine electric piano.", waveform="epiano", velocity_scale=0.85,
        envelope=ADSREnvelope(0.004, 0.18, 0.45, 0.18), builtin=True,
    ),
    SynthPatch(
        id="drum_kit", name="Studio Drum Kit", engine="drum_kit", family="drums",
        description="Synthesized GM channel-10 percussion kit.", builtin=True,
    ),
)  # fmt: skip


@dataclass(frozen=True)
class SampleData:
    """A mono PCM sample (16-bit precision) with a root pitch and optional sustain loop (frame indices)."""

    id: str
    name: str
    sample_rate: int
    frames: tuple[float, ...]
    root_pitch: int = 60
    loop_start: int | None = None
    loop_end: int | None = None

    def __post_init__(self) -> None:
        validate_timbre_id(self.id, "sample id")
        if not (4000 <= self.sample_rate <= 192000):
            raise ValueError(f"Sample rate must be within 4000..192000 Hz, got {self.sample_rate}")
        if len(self.frames) < 16:
            raise ValueError("Sample must contain at least 16 frames")
        if len(self.frames) > MAX_SAMPLE_SECONDS * self.sample_rate:
            raise ValueError(f"Sample exceeds the {MAX_SAMPLE_SECONDS:.0f} s limit")
        if not (0 <= self.root_pitch <= 127):
            raise ValueError(f"root_pitch must be 0..127, got {self.root_pitch}")
        if (self.loop_start is None) != (self.loop_end is None):
            raise ValueError("loop_start and loop_end must be given together")
        if self.loop_start is not None and self.loop_end is not None:
            if not (0 <= self.loop_start < self.loop_end <= len(self.frames)) or self.loop_end - self.loop_start < 2:
                raise ValueError(f"Invalid loop [{self.loop_start}, {self.loop_end}) for {len(self.frames)} frames")

    @property
    def duration_sec(self) -> float:
        return len(self.frames) / float(self.sample_rate)

    @property
    def is_looped(self) -> bool:
        return self.loop_start is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "sample_rate": self.sample_rate,
            "frame_count": len(self.frames),
            "duration_sec": round(self.duration_sec, 4),
            "root_pitch": self.root_pitch,
            "loop_start": self.loop_start,
            "loop_end": self.loop_end,
        }

    def to_wav_bytes(self) -> bytes:
        return encode_wav_bytes(AudioBuffer(self.sample_rate, list(self.frames), None))


def load_wav_sample(
    source: bytes | str | Path,
    sample_id: str,
    root_pitch: int = 60,
    name: str | None = None,
    loop_start: int | None = None,
    loop_end: int | None = None,
) -> SampleData:
    """Decode a local WAV (bytes or path), downmix to mono, and quantize to 16-bit precision.

    Quantizing up front makes the in-memory sample identical to what is persisted to disk, so
    renders stay bit-exact across server restarts.
    """
    data = source if isinstance(source, bytes) else Path(source).read_bytes()
    buf = decode_wav_bytes(data).to_mono()
    frames = tuple(max(-32768, min(32767, int(round(s * 32767.0)))) / 32767.0 for s in buf.left)
    return SampleData(
        id=sample_id,
        name=name or sample_id,
        sample_rate=buf.sample_rate,
        frames=frames,
        root_pitch=root_pitch,
        loop_start=loop_start,
        loop_end=loop_end,
    )


def resample_linear(samples: Sequence[float], src_rate: int, dst_rate: int) -> list[float]:
    """Duration-preserving sample-rate conversion with linear interpolation.

    The output holds ``len * dst / src`` frames (rounded half-up); reads past the final source
    frame hold its value.
    """
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("Sample rates must be positive")
    if not samples:
        return []
    if src_rate == dst_rate:
        return list(samples)
    n_out = max(1, int(len(samples) * dst_rate / float(src_rate) + 0.5))
    step = src_rate / float(dst_rate)
    last = len(samples) - 1
    out = [0.0] * n_out
    for i in range(n_out):
        pos = i * step
        idx = int(pos)
        if idx >= last:
            out[i] = samples[last]
        else:
            frac = pos - idx
            out[i] = samples[idx] + (samples[idx + 1] - samples[idx]) * frac
    return out


def render_sample_note(
    sample: SampleData,
    pitch: int,
    duration_sec: float,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    velocity: float = 0.8,
    envelope: ADSREnvelope | None = None,
    pitch_tracking: bool = True,
) -> list[float]:
    """Play a sample at ``pitch``: one linear-interpolation pass does pitch shift + rate conversion.

    Looped samples sustain through their loop region while the note is held (and through the
    release); one-shot samples stop when the source runs out.
    """
    if duration_sec <= 0:
        return []
    env = envelope or ADSREnvelope(0.002, 0.0, 1.0, 0.08)
    semitones = (pitch - sample.root_pitch) if pitch_tracking else 0
    step = (2.0 ** (semitones / 12.0)) * sample.sample_rate / float(sample_rate)
    total = max(1, int(round((duration_sec + env.release_sec) * sample_rate)))
    src = sample.frames
    last = len(src) - 1
    looped = sample.loop_start is not None and sample.loop_end is not None
    loop_start = float(sample.loop_start or 0)
    loop_end = float(sample.loop_end or 0)
    loop_len = loop_end - loop_start

    out: list[float] = []
    pos = 0.0
    for _ in range(total):
        if looped and pos >= loop_end:
            pos = loop_start + math.fmod(pos - loop_start, loop_len)
        idx = int(pos)
        if idx >= last:
            break  # one-shot sample exhausted
        frac = pos - idx
        out.append(src[idx] + (src[idx + 1] - src[idx]) * frac)
        pos += step
    amp = max(0.0, min(1.0, velocity))
    shaped = env.apply(out, sample_rate=sample_rate, note_duration_sec=duration_sec)
    return [s * amp for s in shaped]


def render_patch_note(
    patch: SynthPatch,
    pitch: int,
    duration_sec: float,
    velocity: float,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 0,
    sample: SampleData | None = None,
) -> list[float]:
    """Render one note with a patch. Built-in patches reproduce the v1 presets bit-for-bit.

    ``library`` patches render their stand-in voice here; ``render_midi_to_audio`` plays the
    real samples through ``rs_daw.sampler`` and only falls back to this.
    """
    if patch.engine == "library":
        return render_patch_note(library_standin(patch), pitch, duration_sec, velocity, sample_rate, seed=seed)
    if patch.velocity_sensitivity != 1.0:
        s = patch.velocity_sensitivity
        velocity = (1.0 - s) * REFERENCE_VELOCITY + s * velocity
    vel = velocity * patch.velocity_scale
    resonant = patch.resonance > 0.0 and patch.cutoff_hz is not None
    if patch.engine == "drum_kit":
        rendered = synthesize_drum(GM_DRUM_MAP.get(pitch, "hihat_closed"), velocity=vel, sample_rate=sample_rate, seed=seed)
    elif patch.engine == "karplus":
        rendered = synthesize_karplus_strong(
            midi_to_freq(pitch),
            duration_sec=duration_sec + patch.tail_sec,
            sample_rate=sample_rate,
            decay=patch.decay,
            brightness=patch.brightness,
            drive=patch.drive,
            velocity=vel,
            seed=seed,
        )
    elif patch.engine == "waveform":
        rendered = synthesize_waveform(
            midi_to_freq(pitch),
            duration_sec=duration_sec,
            waveform=patch.waveform,
            sample_rate=sample_rate,
            velocity=vel,
            envelope=patch.envelope,
            cutoff_hz=None if resonant else patch.cutoff_hz,
        )
        if resonant:
            rendered = biquad_lowpass(rendered, patch.cutoff_hz, filter_q_db(patch.resonance), sample_rate)  # type: ignore[arg-type]
    elif patch.engine == "sample":
        if sample is None or sample.id != patch.sample_id:
            raise ValueError(f"Patch {patch.id!r} requires sample {patch.sample_id!r}")
        if patch.one_shot:
            # one-shot: the whole sample plays whatever the note length (drum hits, effects)
            ratio = 2.0 ** (((pitch - sample.root_pitch) if patch.pitch_tracking else 0) / 12.0)
            duration_sec = max(0.01, sample.duration_sec / ratio)
        rendered = render_sample_note(
            sample, pitch, duration_sec, sample_rate, velocity=vel, envelope=patch.envelope, pitch_tracking=patch.pitch_tracking
        )
        if resonant:
            rendered = biquad_lowpass(rendered, patch.cutoff_hz, filter_q_db(patch.resonance), sample_rate)  # type: ignore[arg-type]
        elif patch.cutoff_hz is not None:
            rendered = one_pole_lowpass(rendered, patch.cutoff_hz, sample_rate)
    else:  # pragma: no cover - guarded by SynthPatch validation
        raise ValueError(f"Unknown engine {patch.engine!r}")
    if patch.engine in ("waveform", "sample") and patch.drive > 0.0:
        rendered = drive_shape(rendered, patch.drive)
    if patch.gain != 1.0:
        rendered = [s * patch.gain for s in rendered]
    return rendered


_STANDINS: dict[str, SynthPatch] = {}


def library_standin(patch: SynthPatch) -> SynthPatch:
    """The built-in-engine voice that approximates a library preset in pure-Python renders."""
    key = patch.library_id or patch.id
    if key not in _STANDINS:
        from rs_daw.library import load_library, standin_patch_fields

        fields = standin_patch_fields(load_library().get(key))
        env = fields.pop("envelope", None)
        _STANDINS[key] = SynthPatch(
            id=patch.id,
            name=patch.name,
            family=patch.family,
            gain=patch.gain,
            envelope=envelope_from_dict(env) if env is not None else ADSREnvelope(),
            builtin=True,
            **fields,
        )
    return _STANDINS[key]


def library_patches() -> list[SynthPatch]:
    """Read-only timbres for every instrument preset in the imported RockShiny library."""
    from rs_daw.library import load_library

    patches = []
    for preset in load_library().instruments:
        sampler = preset.get("sampler") or {}
        kit = sampler.get("kit") or {}
        info = {
            "family": preset["family"],
            "instrument": preset.get("instrument", ""),
            "category": preset.get("category", ""),
            "tags": preset.get("tags", []),
            "song": preset.get("song"),
            "zones": len(sampler.get("zones") or []),
            "kit": {str(k): v.get("name", "") for k, v in sorted(kit.items(), key=lambda kv: int(kv[0]))} or None,
            "samples": sampler.get("samples"),
        }
        patches.append(
            SynthPatch(
                id=preset["id"],
                name=preset["name"],
                engine="library",
                family=preset["track_family"] if preset["track_family"] != "keyboard" else "keyboard",
                description=preset.get("description", "")[:400],
                builtin=True,
                library_id=preset["id"],
                gm_program=preset.get("gm_program"),
                info=info,
            )
        )
    return patches


class TimbreRegistry:
    """Built-in + custom synth patches and WAV samples, optionally persisted to a directory.

    Storage layout (when ``storage_dir`` is set)::

        <storage_dir>/timbres/<patch_id>.json
        <storage_dir>/samples/<sample_id>.wav   (16-bit mono)
        <storage_dir>/samples/<sample_id>.json  (name, root pitch, loop points)
    """

    def __init__(
        self,
        include_builtins: bool = True,
        storage_dir: str | Path | None = None,
        include_library: bool = True,
    ) -> None:
        self._patches: dict[str, SynthPatch] = {}
        self._samples: dict[str, SampleData] = {}
        if include_builtins:
            for patch in BUILTIN_PATCHES:
                self._patches[patch.id] = patch
        if include_library:
            for patch in library_patches():
                self._patches.setdefault(patch.id, patch)
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self._pack_store: Any = None
        if self.storage_dir is not None:
            self._load_storage()

    @property
    def pack_store(self) -> Any:
        """Decoder/cache for library sample packs (on disk under ``<storage_dir>/cache``)."""
        if self._pack_store is None:
            if self.storage_dir is None:
                self._pack_store = default_pack_store()
            else:
                from rs_daw.sampler import SamplePackStore

                self._pack_store = SamplePackStore(cache_dir=self.storage_dir / "cache" / "library-samples")
        return self._pack_store

    # -- queries ------------------------------------------------------------------------
    def has_patch(self, patch_id: str) -> bool:
        return patch_id in self._patches

    def get_patch(self, patch_id: str) -> SynthPatch:
        if patch_id not in self._patches:
            raise KeyError(f"Unknown timbre {patch_id!r}. Available: {sorted(self._patches)}")
        return self._patches[patch_id]

    def patches(self) -> list[SynthPatch]:
        """Built-ins first, then the preset library (catalog order), then custom patches by id."""
        rank = {"builtin": 0, "library": 1, "custom": 2}
        order = {pid: i for i, pid in enumerate(self._patches)}
        return sorted(
            self._patches.values(),
            key=lambda p: (rank[p.source], order[p.id] if p.source == "library" else 0, p.id),
        )

    def get_sample(self, sample_id: str) -> SampleData:
        if sample_id not in self._samples:
            raise KeyError(f"Unknown sample {sample_id!r}")
        return self._samples[sample_id]

    def samples(self) -> list[SampleData]:
        return [self._samples[k] for k in sorted(self._samples)]

    # -- mutation -----------------------------------------------------------------------
    def register_patch(self, patch: SynthPatch | Mapping[str, Any], overwrite: bool = False) -> SynthPatch:
        obj = patch if isinstance(patch, SynthPatch) else SynthPatch.from_dict(patch)
        existing = self._patches.get(obj.id)
        if existing is not None and existing.builtin:
            raise ValueError(f"{existing.source.title()} timbre {obj.id!r} cannot be replaced")
        if existing is not None and not overwrite:
            raise ValueError(f"Timbre {obj.id!r} already exists (pass overwrite to replace it)")
        if obj.engine == "sample" and obj.sample_id not in self._samples:
            raise ValueError(f"Timbre {obj.id!r} references unknown sample {obj.sample_id!r}")
        self._patches[obj.id] = obj
        if self.storage_dir is not None:
            target = self.storage_dir / "timbres" / f"{obj.id}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(obj.to_dict(), indent=2) + "\n", encoding="utf-8")
        return obj

    def remove_patch(self, patch_id: str) -> None:
        patch = self.get_patch(patch_id)
        if patch.builtin:
            raise ValueError(f"{patch.source.title()} timbre {patch_id!r} cannot be removed")
        del self._patches[patch_id]
        if self.storage_dir is not None:
            (self.storage_dir / "timbres" / f"{patch_id}.json").unlink(missing_ok=True)

    def add_sample(self, sample: SampleData, overwrite: bool = False) -> SampleData:
        if sample.id in self._samples and not overwrite:
            raise ValueError(f"Sample {sample.id!r} already exists (pass overwrite to replace it)")
        self._samples[sample.id] = sample
        if self.storage_dir is not None:
            folder = self.storage_dir / "samples"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{sample.id}.wav").write_bytes(sample.to_wav_bytes())
            meta = {k: v for k, v in sample.to_dict().items() if k in ("id", "name", "root_pitch", "loop_start", "loop_end")}
            (folder / f"{sample.id}.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return sample

    def remove_sample(self, sample_id: str) -> None:
        self.get_sample(sample_id)
        users = [p.id for p in self._patches.values() if p.sample_id == sample_id]
        if users:
            raise ValueError(f"Sample {sample_id!r} is used by timbre(s) {users}")
        del self._samples[sample_id]
        if self.storage_dir is not None:
            for ext in (".wav", ".json"):
                (self.storage_dir / "samples" / f"{sample_id}{ext}").unlink(missing_ok=True)

    def _load_storage(self) -> None:
        assert self.storage_dir is not None
        sample_dir = self.storage_dir / "samples"
        for meta_path in sorted(sample_dir.glob("*.json")) if sample_dir.is_dir() else []:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sample = load_wav_sample(
                meta_path.with_suffix(".wav"),
                sample_id=meta["id"],
                root_pitch=int(meta.get("root_pitch", 60)),
                name=meta.get("name"),
                loop_start=meta.get("loop_start"),
                loop_end=meta.get("loop_end"),
            )
            self._samples[sample.id] = sample
        timbre_dir = self.storage_dir / "timbres"
        for patch_path in sorted(timbre_dir.glob("*.json")) if timbre_dir.is_dir() else []:
            patch = SynthPatch.from_dict(json.loads(patch_path.read_text(encoding="utf-8")))
            if patch.id not in self._patches:
                self._patches[patch.id] = patch

    # -- rendering ----------------------------------------------------------------------
    def render_note(
        self,
        patch_id: str,
        pitch: int,
        duration_sec: float,
        velocity: float = 0.8,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        seed: int = 0,
    ) -> list[float]:
        patch = self.get_patch(patch_id)
        if patch.engine == "library":
            try:
                from rs_daw.library import load_library
                from rs_daw.sampler import render_library_note

                preset = load_library().get(patch.library_id or patch.id)
                midi_vel = max(1, min(127, int(round(velocity * 127))))
                frames, _ = render_library_note(preset, self.pack_store, pitch, duration_sec, midi_vel, sample_rate)
                return frames
            except Exception:  # noqa: BLE001 - missing/undecodable pack: stand-in voice
                pass
        sample = self.get_sample(patch.sample_id) if patch.sample_id else None
        return render_patch_note(patch, pitch, duration_sec, velocity, sample_rate, seed=seed, sample=sample)

    def render_preview(
        self,
        patch_id: str,
        pitch: int = 60,
        duration_sec: float = 1.0,
        velocity: float = 0.8,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
    ) -> AudioBuffer:
        """Audition a timbre: one note, limited and normalized into a mono buffer."""
        if not (0 <= pitch <= 127):
            raise ValueError(f"pitch must be 0..127, got {pitch}")
        if not (0.05 <= duration_sec <= 10.0):
            raise ValueError(f"duration must be within 0.05..10 s, got {duration_sec}")
        frames = self.render_note(patch_id, pitch, duration_sec, velocity=velocity, sample_rate=sample_rate)
        return AudioBuffer(sample_rate=sample_rate, left=[soft_limit(s) for s in frames], right=None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timbres": [p.to_dict() for p in self.patches()],
            "samples": [s.to_dict() for s in self.samples()],
        }


_BUILTIN_REGISTRY = TimbreRegistry(include_builtins=True, include_library=False)


def default_timbre_registry() -> TimbreRegistry:
    """A fresh registry with the built-in patches and the imported preset library."""
    return TimbreRegistry(include_builtins=True)


def uses_library_timbres(registry: TimbreRegistry, timbre_ids: Sequence[str]) -> bool:
    """True when a render will use stand-in voices for sampled library presets."""
    return any(registry.has_patch(t) and registry.get_patch(t).engine == "library" for t in timbre_ids)


def _preset_for_track(programs: Mapping[int, int], channels: Sequence[int]) -> tuple[str, float, float]:
    """Choose (synth_preset, gain, pan) for a MIDI track."""
    if 9 in channels:
        return ("drum_kit", 0.72, 0.0)
    program = next(iter(programs.values()), 27)
    _, family = lookup_gm_program(program)
    if family == "bass":
        return ("bass_finger", 0.78, -0.05)
    if family == "guitar":
        if program in (29, 30):
            return ("plucked_drive", 0.65, 0.22)
        if program in (24, 25):
            return ("plucked_acoustic", 0.68, -0.18)
        return ("plucked_clean", 0.65, 0.18)
    if program in (80, 81):
        return ("saw_lead", 0.55, -0.25)
    return ("epiano", 0.60, -0.22)


def sound_patch(patch: SynthPatch, sound: Mapping[str, float]) -> tuple[SynthPatch, dict[str, float]]:
    """Apply a track's sound overrides to a (non-library) patch.

    ``waveform``/``sample`` patches take attack, release, cutoff, resonance, drive and velocity
    directly. Other engines (Karplus strings, drum kits) get the rest as a per-voice post chain,
    returned as the second value: ``attack`` (fade-in), ``cutoff``/``resonance`` (low-pass) and
    ``drive``; their velocity response is set on the patch.
    """
    post: dict[str, float] = {}
    if not sound:
        return patch, post
    fields: dict[str, Any] = {}
    if "velocity" in sound:
        fields["velocity_sensitivity"] = sound["velocity"]
    if patch.engine in ("waveform", "sample"):
        env = patch.envelope
        if "attack" in sound or "release" in sound:
            env = ADSREnvelope(
                sound.get("attack", env.attack_sec), env.decay_sec, env.sustain_level, sound.get("release", env.release_sec)
            )
            fields["envelope"] = env
        if "cutoff" in sound:
            fields["cutoff_hz"] = sound["cutoff"] if sound["cutoff"] < FILTER_OPEN_HZ else None
        if "resonance" in sound:
            fields["resonance"] = sound["resonance"]
        if "drive" in sound:
            fields["drive"] = sound["drive"]
    else:
        post = {k: sound[k] for k in ("attack", "cutoff", "resonance", "drive") if k in sound}
    return (replace(patch, **fields) if fields else patch), post


def _post_chain(samples: list[float], post: Mapping[str, float], sample_rate: int) -> list[float]:
    if not post or not samples:
        return samples
    if post.get("attack", 0.0) > 0.0:
        samples = attack_ramp(samples, post["attack"], sample_rate)
    cutoff = post.get("cutoff", 20000.0)
    if cutoff < FILTER_OPEN_HZ:
        samples = biquad_lowpass(samples, cutoff, filter_q_db(post.get("resonance", 0.0)), sample_rate)
    if post.get("drive", 0.0) > 0.0:
        samples = drive_shape(samples, post["drive"])
    return samples


_PACK_STORE: Any = None


def default_pack_store() -> Any:
    """The process-wide in-memory sample pack store (``rs_daw.sampler.SamplePackStore``)."""
    global _PACK_STORE
    if _PACK_STORE is None:
        from rs_daw.sampler import SamplePackStore

        _PACK_STORE = SamplePackStore()
    return _PACK_STORE


def render_midi_to_audio(
    midi: MidiFile,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    track_presets: Mapping[int, str] | None = None,
    max_duration_sec: float | None = None,
    registry: TimbreRegistry | None = None,
    track_mix: Mapping[int, tuple[float, float]] | None = None,
    tail_sec: float = 0.6,
    track_sound: Mapping[int, Mapping[str, float]] | None = None,
    render_info: dict[str, Any] | None = None,
) -> AudioBuffer:
    """Render all note tracks of a MidiFile into a stereo AudioBuffer.

    ``track_presets`` maps track index -> timbre id (built-in or custom from ``registry``).
    Explicitly assigned timbres win; otherwise channel-10 tracks use the drum kit and melodic
    tracks get a GM-program-based default. ``track_mix`` overrides (gain, pan) per track index.

    Library timbres play their real samples (``rs_daw.sampler``), with the preset's chorus and
    reverb send. ``track_sound`` gives per-track sound overrides (see ``rs_daw.effects.SOUND_FIELDS``).
    ``render_info`` (if given) receives ``{"sampled": [...], "standin": [...]}`` track indices of
    library tracks rendered from samples / with stand-in voices.
    """
    reg = registry or _BUILTIN_REGISTRY
    store = getattr(reg, "pack_store", None) or default_pack_store()
    base_duration = midi.duration_seconds()
    if max_duration_sec is not None:
        base_duration = min(base_duration, max_duration_sec)
    total_sec = max(0.5, base_duration + tail_sec)
    total_frames = int(round(total_sec * sample_rate))
    info = render_info if render_info is not None else {}
    info.setdefault("sampled", [])
    info.setdefault("standin", [])

    mixer_tracks: list[MixerTrack] = []
    send_bus: list[float] | None = None
    for idx, track in enumerate(midi.tracks):
        notes = midi.extract_notes(track_index=idx)
        if not notes:
            continue
        default_preset, gain, pan = _preset_for_track(track.programs_used(), track.channels_used())
        explicit = (track_presets or {}).get(idx)
        patch = reg.get_patch(explicit or default_preset)
        drum_patch = reg.get_patch("drum_kit")
        if track_mix is not None and idx in track_mix:
            gain, pan = track_mix[idx]
        sound = dict((track_sound or {}).get(idx) or {})
        sample = reg.get_sample(patch.sample_id) if patch.sample_id else None
        buf = [0.0] * total_frames

        preset = None
        if patch.engine == "library":
            from rs_daw.library import load_library

            try:
                preset = load_library().get(patch.library_id or patch.id)
            except KeyError:
                preset = None
        controls = dict((preset or {}).get("controls") or {})
        lib_controls = {k: v for k, v in sound.items() if k in ("attack", "release", "cutoff", "resonance", "drive", "velocity")}
        sampled = preset is not None
        voice_patch, post = sound_patch(patch, sound) if patch.engine != "library" else (patch, {})
        chokes: dict[str, tuple[int, list[float]]] = {}

        def add(start_frame: int, rendered: Sequence[float], buf: list[float] = buf) -> None:
            end_frame = min(total_frames, start_frame + len(rendered))
            for k in range(end_frame - start_frame):
                buf[start_frame + k] += rendered[k]

        for note_idx, note in enumerate(notes):
            if max_duration_sec is not None and note.start_sec >= max_duration_sec:
                continue
            start_frame = int(round(note.start_sec * sample_rate))
            if start_frame >= total_frames:
                continue
            vel = max(0.1, min(1.0, note.velocity / 127.0))
            # GM channel 10 is percussion unless a timbre was explicitly assigned to the track.
            use_drums = note.channel == 9 and explicit is None
            if sampled and not use_drums:
                dur = max(0.06, min(LIBRARY_MAX_NOTE_SECONDS, note.duration_sec))
                try:
                    from rs_daw.sampler import choke, render_library_note

                    rendered, group = render_library_note(
                        preset, store, note.pitch, dur, note.velocity, sample_rate, controls=lib_controls  # type: ignore[arg-type]
                    )
                except Exception:  # noqa: BLE001 - undecodable/missing pack: fall back to the stand-in voice
                    sampled = False
                else:
                    if group is not None:
                        prev = chokes.get(group)
                        if prev is not None:
                            choke(prev[1], start_frame - prev[0], sample_rate)
                            add(*prev)
                        chokes[group] = (start_frame, rendered)
                    else:
                        add(start_frame, rendered)
                    continue
            dur = max(0.06, min(MAX_NOTE_SECONDS, note.duration_sec))
            voice = drum_patch if use_drums else voice_patch
            rendered = render_patch_note(voice, note.pitch, dur, vel, sample_rate, seed=note_idx, sample=sample)
            if not use_drums:
                rendered = _post_chain(rendered, post, sample_rate)
            add(start_frame, rendered)
        for pending in chokes.values():
            add(*pending)
        if patch.engine == "library":
            info["sampled" if sampled else "standin"].append(idx)

        chorus_amt = sound.get("chorus", float(controls.get("chorus", 0.0)))
        reverb_amt = sound.get("reverb", float(controls.get("reverb", 0.0)))
        if chorus_amt > 0.0:
            buf = chorus(buf, chorus_amt, sample_rate)
        if reverb_amt > 0.0 and gain > 0.0:
            if send_bus is None:
                send_bus = [0.0] * total_frames
            level = reverb_amt * gain
            for k, v in enumerate(buf):
                if v:
                    send_bus[k] += v * level
        mixer_tracks.append(
            MixerTrack(
                name=track.resolved_name(idx),
                buffer=AudioBuffer(sample_rate=sample_rate, left=buf, right=None),
                gain=gain,
                pan=pan,
            )
        )

    if send_bus is not None and any(send_bus):
        wet_l, wet_r = reverb(send_bus, sample_rate)
        # constant-power centre pan scales by cos(pi/4); undo it so the return gain is exact
        mixer_tracks.append(
            MixerTrack(
                name="Reverb",
                buffer=AudioBuffer(sample_rate=sample_rate, left=wet_l, right=wet_r),
                gain=REVERB_RETURN_GAIN / math.cos(math.pi / 4),
                pan=0.0,
            )
        )
    return mix_tracks(mixer_tracks, master_gain=0.88, limit_threshold=0.92)
