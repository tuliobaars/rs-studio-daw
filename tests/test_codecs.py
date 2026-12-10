"""Tests for rs_daw.mp3 (pure-Python MP3 decoder) and rs_daw.codecs (format sniffing/decoding)."""

from __future__ import annotations

import base64
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess

import pytest

from rs_daw.audio import AudioBuffer, encode_wav_bytes
from rs_daw.codecs import CodecError, CodecUnavailable, decode_audio_bytes, sniff_format, system_decoder
from rs_daw.mp3 import Mp3Error, decode_mp3, is_mp3

ROOT = Path(__file__).resolve().parent.parent
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def pack_mp3(pack: str, index: int) -> bytes:
    text = (ROOT / "web" / "presets" / "samples" / f"{pack}.js").read_text(encoding="utf-8")
    return base64.b64decode(re.findall(r"data:audio/mpeg;base64,([A-Za-z0-9+/=]+)", text)[index])


# Reference values decoded with FFmpeg's mp3float decoder (gapless trimming applied):
# (pack, index, sample_rate, frames, probe indices, per-channel probe values, per-channel RMS)
REFERENCE = [
    ("accordion", 0, 32000, 73905, [10557, 24635, 36952, 49270], [[0.091058, -0.154134, -0.243464, -0.446032]], [0.194688]),
    ("bassoon", 0, 24000, 48717, [6959, 16239, 24358, 32478], [[0.075146, -0.010026, 0.08024, -0.070921]], [0.214875]),
    (
        "city-bgm-bass", 0, 48000, 32541, [4648, 10847, 16270, 21694],
        [[-0.16607, 0.052133, -0.096881, -0.127605], [-0.128477, 0.046022, 0.067632, -0.214341]], [0.256638, 0.240335],
    ),
    ("80s-kit", 0, 44100, 15400, [2200, 5133, 7700, 10266], [[-0.185087, -0.012371, 5.2e-05, -0.000125]], [0.167703]),
]  # fmt: skip


@pytest.mark.parametrize("pack,index,rate,frames,probes,values,rms", REFERENCE, ids=[r[0] for r in REFERENCE])
def test_decoder_matches_reference_decode(pack, index, rate, frames, probes, values, rms) -> None:
    """MPEG-1 mono/stereo, MPEG-2 (LSF) and a drum one-shot: length, samples, and level match FFmpeg."""
    decoded = decode_mp3(pack_mp3(pack, index))
    assert decoded.sample_rate == rate
    assert len(decoded.channels) == len(values)
    assert decoded.frame_count == frames  # LAME encoder delay + padding trimmed (gapless)
    assert decoded.encoder_delay == 1105
    for chan, expect, expect_rms in zip(decoded.channels, values, rms):
        assert [round(chan[i], 6) for i in probes] == pytest.approx(expect, abs=2e-6)
        assert math.sqrt(sum(x * x for x in chan) / len(chan)) == pytest.approx(expect_rms, abs=2e-6)
        assert max(map(abs, chan)) <= 1.0


def test_decode_is_deterministic_and_can_stop_early() -> None:
    data = pack_mp3("80s-kit", 0)
    a, b = decode_mp3(data), decode_mp3(data)
    assert a.channels == b.channels
    short = decode_mp3(data, max_seconds=0.1)
    assert short.frame_count == int(0.1 * 44100) + 1
    assert short.channels[0] == a.channels[0][: short.frame_count]


def test_resyncs_after_junk_and_rejects_non_mp3() -> None:
    data = pack_mp3("80s-kit", 0)
    # strip the ID3 tag and prepend junk: the decoder must find the frame sync again
    body = data[10 + ((data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]) :]
    assert is_mp3(data) and is_mp3(body)
    junk = decode_mp3(b"\x00\x13junk-junk" + body)
    assert abs(junk.frame_count - decode_mp3(data).frame_count) <= 1152
    for bad in (b"", b"hello world" * 50, encode_wav_bytes(AudioBuffer(8000, [0.0] * 100, None)), b"\xff\xfb" + b"\x00" * 30):
        with pytest.raises(Mp3Error):
            decode_mp3(bad)
        assert not is_mp3(bad) or bad.startswith(b"\xff")


def test_sniff_and_decode_audio_bytes() -> None:
    wav = encode_wav_bytes(AudioBuffer(16000, [0.25, -0.25] * 40, None))
    mp3 = pack_mp3("bassoon", 0)
    assert sniff_format(wav) == "wav" and sniff_format(mp3) == "mp3"
    assert sniff_format(b"\x00\x00\x00\x20ftypM4A \x00\x00") == "m4a"
    assert sniff_format(b"OggS\x00\x02") == "ogg" and sniff_format(b"fLaC\x00\x00") == "flac"
    assert sniff_format(b"not audio at all") is None
    assert decode_audio_bytes(wav).left[:2] == pytest.approx([0.25, -0.25], abs=1e-4)
    buf = decode_audio_bytes(mp3)
    assert buf.sample_rate == 24000 and buf.right is None and buf.frame_count == 48717
    with pytest.raises(CodecError, match="Unrecognized"):
        decode_audio_bytes(b"not audio at all")
    with pytest.raises(CodecError, match="Empty"):
        decode_audio_bytes(b"")


def test_m4a_without_a_system_decoder_explains_what_to_do(monkeypatch) -> None:
    monkeypatch.setenv("RS_DAW_NO_SYSTEM_DECODER", "1")
    assert system_decoder() is None
    with pytest.raises(CodecUnavailable, match="ffmpeg"):
        decode_audio_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)


# -- cross-checks against FFmpeg's decoder (only where ffmpeg is installed) -----------------------
def _ffmpeg_encode(tmp_path: Path, name: str, args: list[str], src: str) -> bytes:
    out = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, *args, str(out)], check=True)
    return out.read_bytes()


def _ffmpeg_decode(data: bytes) -> list[float]:
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-f", "f32le", "-acodec", "pcm_f32le", "-"], input=data, capture_output=True, check=True)
    return list(struct.unpack(f"<{len(proc.stdout) // 4}f", proc.stdout))


SIGNAL = (
    "sine=f=440:d=0.8,aeval=val(0)*0.5+0.3*sin(2*PI*3000*t)*gt(mod(t\\,0.25)\\,0.2)"
    "|val(0)*0.2+0.3*random(0)*gt(mod(t\\,0.3)\\,0.25):c=stereo"
)
ENCODINGS = {
    "joint-stereo-ms": ["-ac", "2", "-ar", "44100", "-b:a", "96k", "-joint_stereo", "1"],
    "mpeg25-8k-mono": ["-ac", "1", "-ar", "8000", "-b:a", "16k"],
    "mpeg2-joint": ["-ac", "2", "-ar", "22050", "-b:a", "32k", "-joint_stereo", "1"],
    "vbr-48k": ["-ac", "2", "-ar", "48000", "-q:a", "6"],
    "no-xing-tag": ["-ac", "1", "-ar", "44100", "-b:a", "128k", "-write_xing", "0"],
}


@needs_ffmpeg
@pytest.mark.parametrize("name", sorted(ENCODINGS))
def test_decoder_matches_ffmpeg_across_encodings(tmp_path: Path, name: str) -> None:
    try:
        data = _ffmpeg_encode(tmp_path, name + ".mp3", ENCODINGS[name], SIGNAL)
    except subprocess.CalledProcessError:
        pytest.skip("this ffmpeg build cannot encode MP3")
    decoded = decode_mp3(data)
    ref = _ffmpeg_decode(data)
    nch = len(decoded.channels)
    assert decoded.frame_count == len(ref) // nch
    worst = max(abs(decoded.channels[c][i] - ref[i * nch + c]) for c in range(nch) for i in range(decoded.frame_count))
    assert worst < 1e-4, worst


@needs_ffmpeg
def test_m4a_is_decoded_through_the_system_decoder(tmp_path: Path) -> None:
    try:
        data = _ffmpeg_encode(tmp_path, "tone.m4a", ["-ac", "1", "-ar", "44100", "-c:a", "aac", "-b:a", "96k"], "sine=f=440:d=0.5")
    except subprocess.CalledProcessError:
        pytest.skip("this ffmpeg build cannot encode AAC")
    assert sniff_format(data) == "m4a"
    buf = decode_audio_bytes(data)
    assert buf.sample_rate == 44100 and abs(buf.frame_count - 22050) < 2048
    assert 0.08 < max(map(abs, buf.left)) <= 1.0  # lavfi sine peaks at 1/8


def test_decode_audio_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    from rs_daw.audio import read_wav
    from rs_daw.cli import main

    src = tmp_path / "in.mp3"
    src.write_bytes(pack_mp3("city-bgm-bass", 0))
    out = tmp_path / "out.wav"
    assert main(["decode-audio", str(src), "-o", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["sample_rate"], report["channels"], report["frames"]) == (48000, 2, 32541)
    assert read_wav(out).channels == 2
    assert main(["decode-audio", str(src), "-o", str(out), "--mono"]) == 0
    assert json.loads(capsys.readouterr().out)["channels"] == 1
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"definitely not audio")
    assert main(["decode-audio", str(junk), "-o", str(out)]) == 2
    assert "Unrecognized" in capsys.readouterr().err
    assert main(["decode-audio", str(tmp_path / "missing.mp3"), "-o", str(out)]) == 2
