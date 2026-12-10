"""Deterministic DSP effects shared by the offline renderer (mirrors of the Studio's Web Audio graph).

* ``biquad_lowpass`` — the Web Audio ``BiquadFilterNode`` low-pass (RBJ cookbook with the Q given in
  dB, as the Web Audio spec defines it for low-pass filters), so cutoff + resonance sound the same
  in the browser and in server exports.
* ``drive_shape`` — the sampler's ``tanh`` wave-shaper drive.
* ``chorus`` — one modulated delay line (the Studio's per-track chorus insert).
* ``reverb`` — a small Schroeder reverb for the per-track reverb sends (the browser convolves with
  a generated impulse response; this is a cheaper approximation with a similar decay).
* ``attack_ramp`` — a linear fade-in, used to give fixed synth voices an adjustable attack.

Track "sound" parameters (``SOUND_FIELDS``) are validated here too: they are per-track overrides
of the instrument's attack, release, filter, drive, chorus, reverb and velocity response.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

__all__ = [
    "CHORUS_BASE_DELAY_SEC",
    "CHORUS_DEPTH_SEC",
    "CHORUS_RATE_HZ",
    "REVERB_RETURN_GAIN",
    "SOUND_FIELDS",
    "attack_ramp",
    "biquad_lowpass",
    "chorus",
    "drive_shape",
    "filter_q_db",
    "reverb",
    "validate_sound",
]

# name -> (minimum, maximum, unit/help)
SOUND_FIELDS: dict[str, tuple[float, float, str]] = {
    "attack": (0.0, 4.0, "seconds"),
    "release": (0.0, 8.0, "seconds"),
    "cutoff": (40.0, 20000.0, "Hz (20000 = open)"),
    "resonance": (0.0, 1.0, "0..1"),
    "drive": (0.0, 1.0, "0..1"),
    "chorus": (0.0, 1.0, "0..1 mix"),
    "reverb": (0.0, 1.0, "0..1 send"),
    "velocity": (0.0, 1.0, "velocity sensitivity 0..1"),
}
CHORUS_BASE_DELAY_SEC = 0.018
CHORUS_DEPTH_SEC = 0.004
CHORUS_RATE_HZ = 0.9
REVERB_RETURN_GAIN = 0.55
FILTER_OPEN_HZ = 19000.0


def validate_sound(value: Any) -> dict[str, float]:
    """Validate a track's sound overrides ({} or None clears them)."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("'sound' must be an object like {\"cutoff\": 1200, \"reverb\": 0.3}")
    unknown = set(value) - set(SOUND_FIELDS)
    if unknown:
        raise ValueError(f"Unknown sound field(s): {sorted(unknown)} (allowed: {sorted(SOUND_FIELDS)})")
    out: dict[str, float] = {}
    for key, raw in value.items():
        lo, hi, unit = SOUND_FIELDS[key]
        if raw is None:
            continue  # null removes the override
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            raise ValueError(f"sound.{key} must be a number ({unit})")
        if not (lo <= raw <= hi):
            raise ValueError(f"sound.{key} must be within [{lo}, {hi}] ({unit}), got {raw}")
        out[key] = float(raw)
    return dict(sorted(out.items()))


def filter_q_db(resonance: float) -> float:
    """Sampler resonance (0..1) -> Web Audio low-pass Q in dB."""
    return 0.7 + max(0.0, min(1.0, resonance)) * 12.0


def biquad_lowpass(samples: Sequence[float], cutoff_hz: float, q_db: float, sample_rate: int) -> list[float]:
    """Web Audio low-pass biquad (direct form I), zero initial state."""
    nyquist = sample_rate / 2.0
    f0 = max(10.0, min(cutoff_hz, nyquist * 0.999))
    w0 = 2.0 * math.pi * f0 / sample_rate
    alpha = math.sin(w0) / (2.0 * 10.0 ** (q_db / 20.0))
    cos_w0 = math.cos(w0)
    a0 = 1.0 + alpha
    b0 = (1.0 - cos_w0) / 2.0 / a0
    b1 = (1.0 - cos_w0) / a0
    b2 = b0
    a1 = -2.0 * cos_w0 / a0
    a2 = (1.0 - alpha) / a0
    out = [0.0] * len(samples)
    x1 = x2 = y1 = y2 = 0.0
    for i, x in enumerate(samples):
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1 = x1, x
        y2, y1 = y1, y
        out[i] = y
    return out


def drive_shape(samples: Sequence[float], drive: float) -> list[float]:
    """The sampler's drive: tanh(k·x)/tanh(k) with k = 1 + 8·drive, input clamped to [-1, 1]."""
    if drive <= 0.0:
        return list(samples)
    k = 1.0 + drive * 8.0
    norm = 1.0 / math.tanh(k)
    tanh = math.tanh
    return [tanh(k * (1.0 if x > 1.0 else max(x, -1.0))) * norm for x in samples]


def attack_ramp(samples: Sequence[float], attack_sec: float, sample_rate: int) -> list[float]:
    """Multiply the first ``attack_sec`` by a linear 0 -> 1 ramp."""
    n = min(len(samples), int(round(attack_sec * sample_rate)))
    out = list(samples)
    for i in range(n):
        out[i] *= i / n
    return out


def chorus(samples: Sequence[float], amount: float, sample_rate: int, start_time: float = 0.0) -> list[float]:
    """Mono chorus: dry·(1 − 0.3a) + delayed·0.7a, delay = 18 ms ± 4 ms at 0.9 Hz (linear interp)."""
    if amount <= 0.0 or not samples:
        return list(samples)
    dry_gain = 1.0 - 0.3 * amount
    wet_gain = 0.7 * amount
    base = CHORUS_BASE_DELAY_SEC * sample_rate
    depth = CHORUS_DEPTH_SEC * sample_rate
    step = 2.0 * math.pi * CHORUS_RATE_HZ / sample_rate
    phase0 = 2.0 * math.pi * CHORUS_RATE_HZ * start_time
    sin = math.sin
    n = len(samples)
    out = [0.0] * n
    for i in range(n):
        pos = i - (base + depth * sin(phase0 + step * i))
        j = int(pos) if pos >= 0 else -1
        if j >= 0:
            frac = pos - j
            a = samples[j]
            b = samples[j + 1] if j + 1 < n else 0.0
            wet = a + (b - a) * frac
        else:
            wet = 0.0
        out[i] = samples[i] * dry_gain + wet * wet_gain
    return out


_COMB_SEC = (0.0297, 0.0371, 0.0411, 0.0437)
_ALLPASS_L_SEC = (0.0050, 0.0017)
_ALLPASS_R_SEC = (0.0056, 0.0021)


def _allpass(x: list[float], delay: int, g: float) -> list[float]:
    buf = [0.0] * delay
    out = [0.0] * len(x)
    idx = 0
    for i, v in enumerate(x):
        d = buf[idx]
        y = -g * v + d
        buf[idx] = v + g * y
        out[i] = y
        idx += 1
        if idx == delay:
            idx = 0
    return out


def reverb(samples: Sequence[float], sample_rate: int, decay: float = 0.8, damping: float = 0.25) -> tuple[list[float], list[float]]:
    """Schroeder reverb (4 damped combs in parallel, then 2 all-passes per side) -> (left, right).

    The input is the summed reverb send of all tracks; the output is wet only. Feedback 0.8 with
    these comb lengths gives an RT60 of roughly 1.5-2 s, close to the Studio's 1.9 s impulse.
    """
    n = len(samples)
    if n == 0:
        return [], []
    acc = [0.0] * n
    for sec in _COMB_SEC:
        delay = max(1, int(round(sec * sample_rate)))
        buf = [0.0] * delay
        idx = 0
        store = 0.0
        for i in range(n):
            y = buf[idx]
            store = y * (1.0 - damping) + store * damping
            buf[idx] = samples[i] + store * decay
            acc[i] += y
            idx += 1
            if idx == delay:
                idx = 0
    scale = 0.25
    acc = [v * scale for v in acc]
    left = acc
    for sec in _ALLPASS_L_SEC:
        left = _allpass(left, max(1, int(round(sec * sample_rate))), 0.7)
    right = acc
    for sec in _ALLPASS_R_SEC:
        right = _allpass(right, max(1, int(round(sec * sample_rate))), 0.7)
    return left, right
