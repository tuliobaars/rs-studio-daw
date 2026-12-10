"""Offline multi-zone sampler: renders the preset library's *real* samples in pure Python.

This is the server-side twin of ``web/studio/sampler.js``: the same zone choice (key range +
velocity layer, nearest root as fallback), drum-kit pads with choke groups, tuning, sustain loops,
linear attack/release envelope, velocity sensitivity, Web-Audio-compatible low-pass filter and
tanh drive. Sample packs (``web/presets/samples/<pack>.js``, MP3 data URIs) are decoded with the
pure-Python MP3 decoder (``rs_daw.mp3``), downmixed to mono, quantized to 16 bits (so cached and
fresh decodes are bit-identical) and cached in memory and optionally on disk.
"""

from __future__ import annotations

from array import array
import base64
import hashlib
import math
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rs_daw.audio import AudioBuffer, decode_wav_bytes, encode_wav_bytes
from rs_daw.effects import FILTER_OPEN_HZ, biquad_lowpass, drive_shape, filter_q_db
from rs_daw.mp3 import decode_mp3

__all__ = [
    "DEFAULT_CONTROLS",
    "PackSample",
    "SamplePackStore",
    "kit_pad",
    "pick_zone",
    "render_library_note",
    "velocity_gain",
    "zone_rate",
]

_URI_RE = re.compile(r'"data:audio/mpeg;base64,([A-Za-z0-9+/=]+)"')
DEFAULT_CONTROLS: dict[str, float] = {
    "attack": 0.0,
    "release": 0.2,
    "cutoff": 20000.0,
    "resonance": 0.0,
    "drive": 0.0,
    "chorus": 0.0,
    "reverb": 0.0,
    "velocity": 0.6,
    "volume": 0.0,
    "tune": 0.0,
    "octave": 0,
}
VOICE_LEVEL = 0.5  # sampler.js: amp = 0.5 * velocityGain(...)
CHOKE_TIME_CONSTANT_SEC = 0.008
CHOKE_STOP_SEC = 0.05


# -- zone math (identical to sampler.js) -------------------------------------------------------
def pick_zone(sampler: Mapping[str, Any], pitch: int, vel01: float) -> Mapping[str, Any] | None:
    zones = sampler.get("zones") or []
    if not zones:
        return None
    v = max(0.0, min(1.0, vel01))
    fallback = None
    fallback_dist = math.inf
    for z in zones:
        in_keys = z["lo"] <= pitch <= z["hi"]
        layer = z.get("vel") or [0, 1]
        in_vel = v >= layer[0] and (v < layer[1] or (layer[1] >= 1 and v <= 1))
        if in_keys and in_vel:
            return z
        dist = abs(z["root"] - pitch) + (0 if in_vel else 0.5)
        if dist < fallback_dist:
            fallback_dist = dist
            fallback = z
    return fallback


def kit_pad(sampler: Mapping[str, Any], pitch: int) -> Mapping[str, Any] | None:
    kit = sampler.get("kit")
    return kit.get(str(pitch)) if kit else None


def zone_rate(zone: Mapping[str, Any], pitch: int, controls: Mapping[str, Any]) -> float:
    semis = pitch - zone["root"] + 12 * (controls.get("octave") or 0) + ((zone.get("tune") or 0) + 100 * (controls.get("tune") or 0)) / 100.0
    return 2.0 ** (semis / 12.0)


def velocity_gain(vel01: float, controls: Mapping[str, Any], gain_db: float) -> float:
    sens = controls.get("velocity", 0.6)
    curve = 1 - sens + sens * max(0.0, min(1.0, vel01))
    return curve * 10.0 ** (((gain_db or 0) + (controls.get("volume") or 0)) / 20.0)


# -- sample packs ------------------------------------------------------------------------------
@dataclass(frozen=True)
class PackSample:
    sample_rate: int
    frames: array  # array('d'): mono, 16-bit precision (compact: 8 bytes per frame)

    @property
    def duration_sec(self) -> float:
        return len(self.frames) / float(self.sample_rate)


_SHARED: dict[tuple[str, str, int, str], PackSample] = {}
_SHARED_LOCK = threading.Lock()
SHARED_CACHE_BYTES = 256 * 1024 * 1024  # decoded samples kept in memory by the whole process


def _shared_get(key: tuple[str, str, int, str]) -> PackSample | None:
    with _SHARED_LOCK:
        return _SHARED.get(key)


def _shared_put(key: tuple[str, str, int, str], sample: PackSample) -> None:
    with _SHARED_LOCK:
        _SHARED[key] = sample
        total = sum(len(v.frames) * 8 for v in _SHARED.values())
        while total > SHARED_CACHE_BYTES and len(_SHARED) > 1:
            oldest = next(iter(_SHARED))
            total -= len(_SHARED.pop(oldest).frames) * 8


class SamplePackStore:
    """Decodes library sample packs on demand; thread-safe.

    Decoded samples are cached in this store, in a process-wide memory cache shared by all
    stores (bounded, oldest first out), and optionally as 16-bit WAVs in ``cache_dir``.
    """

    def __init__(self, library_dir: str | Path | None = None, cache_dir: str | Path | None = None) -> None:
        from rs_daw.library import default_library_dir

        self.library_dir = Path(library_dir) if library_dir else default_library_dir()
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._uris: dict[str, list[str]] = {}
        self._samples: dict[tuple[str, int], PackSample] = {}
        self._lock = threading.Lock()

    def _pack_uris(self, pack: str) -> list[str]:
        if pack not in self._uris:
            path = self.library_dir / "samples" / f"{pack}.js"
            if not path.is_file():
                raise FileNotFoundError(f"Sample pack {pack!r} is missing ({path})")
            self._uris[pack] = _URI_RE.findall(path.read_text(encoding="utf-8"))
        return self._uris[pack]

    def sample(self, pack: str, index: int) -> PackSample:
        key = (pack, index)
        with self._lock:
            cached = self._samples.get(key)
            if cached is not None:
                return cached
            uris = self._pack_uris(pack)
            if not (0 <= index < len(uris)):
                raise IndexError(f"Sample pack {pack!r} has no sample #{index}")
            b64 = uris[index]
            digest = hashlib.sha1(b64.encode("ascii")).hexdigest()[:12]
            shared_key = (str(self.library_dir), pack, index, digest)
            disk = self.cache_dir / f"{pack}-{index}-{digest}.wav" if self.cache_dir else None
            sample = _shared_get(shared_key)
            if sample is None and disk is not None and disk.is_file():
                try:
                    buf = decode_wav_bytes(disk.read_bytes())
                    sample = PackSample(buf.sample_rate, array("d", (round(v * 32767.0) / 32767.0 for v in buf.to_mono().left)))
                except (OSError, ValueError):
                    sample = None
            if sample is None:
                decoded = decode_mp3(base64.b64decode(b64))
                chans = decoded.channels
                if len(chans) == 1:
                    mono = chans[0]
                else:
                    mono = [(a + b) * 0.5 for a, b in zip(chans[0], chans[1])]
                frames = array("d", (max(-32767, min(32767, round(s * 32767.0))) / 32767.0 for s in mono))
                sample = PackSample(decoded.sample_rate, frames)
            if disk is not None and not disk.is_file():
                try:
                    disk.parent.mkdir(parents=True, exist_ok=True)
                    tmp = disk.with_suffix(".tmp")
                    tmp.write_bytes(encode_wav_bytes(AudioBuffer(sample.sample_rate, list(sample.frames), None)))
                    tmp.replace(disk)
                except OSError:
                    pass
            _shared_put(shared_key, sample)
            self._samples[key] = sample
            return sample


def pack_name(preset: Mapping[str, Any]) -> str:
    path = str((preset.get("sampler") or {}).get("samples") or "")
    return path.rsplit("/", 1)[-1].removesuffix(".js")


# -- rendering ---------------------------------------------------------------------------------
def render_library_note(
    preset: Mapping[str, Any],
    store: SamplePackStore,
    pitch: int,
    duration_sec: float,
    velocity: int,
    sample_rate: int,
    controls: Mapping[str, Any] | None = None,
) -> tuple[list[float], str | None]:
    """Render one note exactly as ``LibrarySampler.play`` schedules it -> (mono frames, choke group).

    ``velocity`` is MIDI 1..127; ``controls`` overrides the preset's controls (track sound).
    A key with no kit pad renders silence (an empty list).
    """
    sampler = preset.get("sampler") or {}
    c = dict(DEFAULT_CONTROLS)
    c.update(preset.get("controls") or {})
    if controls:
        c.update(controls)
    vel01 = max(0.0, min(1.0, (velocity or 100) / 127.0))
    loop = None
    one_shot = bool(sampler.get("oneShot"))
    rate = 1.0
    group = None
    if sampler.get("kit"):
        pad = kit_pad(sampler, pitch)
        if pad is None:
            return [], None
        index = pad["sample"]
        gain_db = pad.get("gain") or 0.0
        group = pad.get("group") or None
        one_shot = True
    else:
        zone = pick_zone(sampler, pitch, vel01)
        if zone is None:
            return [], None
        index = zone["sample"]
        rate = zone_rate(zone, pitch, c)
        loop = zone.get("loop")
        gain_db = zone.get("gain") or 0.0
    src = store.sample(pack_name(preset), index)
    frames = src.frames
    n_src = len(frames)
    step = rate * src.sample_rate / float(sample_rate)
    natural = src.duration_sec / rate
    looped = bool(loop) and loop[1] > loop[0] and not one_shot
    attack = max(0.002, float(c.get("attack") or 0.0))
    release = max(0.02, float(c.get("release", 0.2)))
    if one_shot:
        stop_at = natural + 0.01
        rel_start = math.inf
    else:
        note_end = max(0.03, duration_sec or 0.3)
        rel_start = max(attack, note_end)
        stop_at = min(rel_start + release + 0.02, math.inf if looped else natural + 0.02)
    total = max(0, int(math.ceil(stop_at * sample_rate)))
    amp = VOICE_LEVEL * velocity_gain(vel01, c, gain_db)
    loop_start = loop_end = loop_len = 0.0
    if looped:
        loop_start = loop[0] * src.sample_rate
        loop_end = min(loop[1] * src.sample_rate, float(n_src - 1))
        loop_len = loop_end - loop_start
        looped = loop_len > 1
    out: list[float] = []
    pos = 0.0
    last = n_src - 1
    for _ in range(total):
        if looped and pos >= loop_end:
            pos = loop_start + math.fmod(pos - loop_start, loop_len)
        idx = int(pos)
        if idx >= last:
            break
        a = frames[idx]
        out.append(a + (frames[idx + 1] - a) * (pos - idx))
        pos += step
    cutoff = float(c.get("cutoff") or 20000.0)
    if cutoff < FILTER_OPEN_HZ:
        out = biquad_lowpass(out, cutoff, filter_q_db(float(c.get("resonance") or 0.0)), sample_rate)
    drive = float(c.get("drive") or 0.0)
    if drive > 0:
        out = drive_shape(out, drive)
    # envelope: 0 -> amp over the attack, hold, linear release from rel_start
    att_n = attack * sample_rate
    rel0 = rel_start * sample_rate
    rel_n = release * sample_rate
    for i in range(len(out)):
        if i < att_n:
            g = amp * (i / att_n)
        elif i < rel0:
            g = amp
        else:
            k = (i - rel0) / rel_n
            g = amp * (1.0 - k) if k < 1.0 else 0.0
        out[i] *= g
    return out, group


def choke(voice: list[float], at_frame: int, sample_rate: int) -> None:
    """Cut a ringing voice from ``at_frame`` like sampler.js (8 ms exponential fade, stop at 50 ms)."""
    if at_frame >= len(voice):
        return
    tau = CHOKE_TIME_CONSTANT_SEC * sample_rate
    stop = int(round(CHOKE_STOP_SEC * sample_rate))
    for j in range(max(0, len(voice) - at_frame)):
        i = at_frame + j
        voice[i] = voice[i] * math.exp(-j / tau) if j < stop else 0.0
