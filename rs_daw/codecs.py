"""Audio file decoding for the server: WAV and MP3 natively, M4A/AAC/OGG/FLAC via a system tool.

* **WAV** (8/16/24/32-bit PCM, 32-bit float) — ``rs_daw.audio.decode_wav_bytes``.
* **MP3** (MPEG-1/2/2.5 Layer III) — the pure-Python decoder in ``rs_daw.mp3``; deterministic and
  dependency-free, with LAME/Xing gapless trimming.
* **M4A/AAC, OGG, FLAC** — decoded by a system decoder when one is installed (``ffmpeg``, or
  ``afconvert`` on macOS). Without one, ``CodecUnavailable`` explains how to proceed: the Studio's
  timbre importer decodes these formats in the browser and uploads a WAV instead.

All decoders return an ``AudioBuffer`` of floats in [-1, 1].
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from rs_daw.audio import AudioBuffer, decode_wav_bytes
from rs_daw.mp3 import Mp3Error, decode_mp3, is_mp3

__all__ = [
    "SUPPORTED_UPLOAD_TYPES",
    "CodecError",
    "CodecUnavailable",
    "decode_audio_bytes",
    "sniff_format",
    "system_decoder",
]

SYSTEM_DECODER_TIMEOUT_SEC = 60
SUPPORTED_UPLOAD_TYPES = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "m4a",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "application/octet-stream": None,  # sniffed
}


class CodecError(ValueError):
    """The bytes are not a decodable audio file."""


class CodecUnavailable(CodecError):
    """The format is recognized but this machine has no decoder for it."""


def sniff_format(data: bytes) -> str | None:
    """Identify an audio container from its first bytes: wav, mp3, m4a, ogg, flac, or None."""
    head = bytes(data[:64])
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if is_mp3(bytes(data[:20000])):
        return "mp3"
    return None


def system_decoder() -> str | None:
    """Name of the installed system decoder (``ffmpeg`` or ``afconvert``), or None."""
    override = os.environ.get("RS_DAW_NO_SYSTEM_DECODER")
    if override:
        return None
    for tool in ("ffmpeg", "afconvert"):
        if shutil.which(tool):
            return tool
    return None


def _decode_with_system_tool(data: bytes, fmt: str) -> AudioBuffer:
    tool = system_decoder()
    if tool is None:
        raise CodecUnavailable(
            f"Decoding {fmt.upper()} needs ffmpeg (or afconvert on macOS), which is not installed. "
            "Convert the file to WAV or MP3 first, or import it in the Studio's timbre editor "
            "(the browser decodes it and uploads a WAV)."
        )
    with tempfile.TemporaryDirectory(prefix="rs-daw-decode-") as tmp:
        src = Path(tmp) / f"input.{fmt}"
        dst = Path(tmp) / "output.wav"
        src.write_bytes(data)
        if tool == "ffmpeg":
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-vn", "-acodec", "pcm_s16le", "-f", "wav", str(dst)]
        else:
            cmd = ["afconvert", "-f", "WAVE", "-d", "LEI16", str(src), str(dst)]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=SYSTEM_DECODER_TIMEOUT_SEC, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CodecError(f"{tool} could not decode the {fmt.upper()} file: {exc}") from exc
        if proc.returncode != 0 or not dst.exists():
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["unknown error"]
            raise CodecError(f"{tool} could not decode the {fmt.upper()} file: {detail[0]}")
        return decode_wav_bytes(dst.read_bytes())


def decode_audio_bytes(data: bytes, fmt: str | None = None) -> AudioBuffer:
    """Decode WAV/MP3 natively (M4A/OGG/FLAC via a system decoder) into an AudioBuffer."""
    if not data:
        raise CodecError("Empty audio file")
    detected = sniff_format(data)
    kind = detected or fmt
    if kind is None:
        raise CodecError("Unrecognized audio format (supported: WAV, MP3, M4A/AAC, OGG, FLAC)")
    if kind == "wav":
        try:
            return decode_wav_bytes(data)
        except ValueError as exc:
            raise CodecError(str(exc)) from exc
    if kind == "mp3":
        try:
            decoded = decode_mp3(data)
        except Mp3Error as exc:
            raise CodecError(str(exc)) from exc
        left = decoded.channels[0]
        right = decoded.channels[1] if len(decoded.channels) > 1 else None
        return AudioBuffer(decoded.sample_rate, left, right)
    if kind in ("m4a", "ogg", "flac"):
        return _decode_with_system_tool(data, kind)
    raise CodecError(f"Unsupported audio format {kind!r}")
