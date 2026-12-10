"""Tests for the server-side library sampler (rs_daw.sampler), effects (rs_daw.effects) and track sound."""

from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess

import pytest

from rs_daw.audio import SynthPatch, TimbreRegistry, load_wav_sample, render_midi_to_audio, render_patch_note
from rs_daw.effects import SOUND_FIELDS, attack_ramp, biquad_lowpass, chorus, drive_shape, filter_q_db, reverb, validate_sound
from rs_daw.library import load_library
from rs_daw.midi import MidiBuilder
from rs_daw.sampler import PackSample, SamplePackStore, kit_pad, pick_zone, render_library_note, velocity_gain, zone_rate
from rs_daw.session import LoopSession

from tests.test_timbres import make_wav

NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parent.parent


def rms(samples, lo=0, hi=None) -> float:
    part = samples[lo:hi]
    return math.sqrt(sum(x * x for x in part) / max(1, len(part)))


def tone(freq: float, seconds: float, rate: int) -> list[float]:
    return [math.sin(2 * math.pi * freq * i / rate) * 0.5 for i in range(int(seconds * rate))]


@pytest.fixture(scope="module")
def store() -> SamplePackStore:
    return SamplePackStore()


# -- zone math matches the browser sampler ------------------------------------------------------
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_zone_math_matches_sampler_js() -> None:
    lib = load_library()
    cases = []
    for pid in ("grand-piano", "bright-piano", "slap-bass", "funk-kit", "warm-pad", "upright-bass"):
        preset = lib.get(pid)
        for pitch in (24, 36, 40, 42, 55, 60, 61, 72, 96, 110):
            for vel in (0.1, 0.5, 0.79, 1.0):
                zone = pick_zone(preset["sampler"], pitch, vel)
                pad = kit_pad(preset["sampler"], pitch)
                cases.append(
                    {
                        "id": pid, "pitch": pitch, "vel": vel,
                        "zone": zone["sample"] if zone else None,
                        "pad": pad["sample"] if pad else None,
                        "rate": zone_rate(zone, pitch, preset["controls"]) if zone else None,
                        "gain": velocity_gain(vel, preset["controls"], zone.get("gain", 0) if zone else 0),
                    }
                )  # fmt: skip
    script = """
    global.window = globalThis;
    require('./web/presets/library.js');
    require('./web/studio/sampler.js');
    const M = RSDaw.SamplerMath;
    const lib = new Map(RSDawLibrary.presets.map((p) => [p.id, p]));
    const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    const bad = [];
    for (const c of cases) {
      const p = lib.get(c.id);
      const z = M.pickZone(p.sampler, c.pitch, c.vel);
      const pad = M.kitPad(p.sampler, c.pitch);
      const rate = z ? M.zoneRate(z, c.pitch, p.controls) : null;
      const gain = M.velocityGain(c.vel, p.controls, z ? z.gain || 0 : 0);
      if ((z ? z.sample : null) !== c.zone || (pad ? pad.sample : null) !== c.pad ||
          (rate === null) !== (c.rate === null) || (rate !== null && Math.abs(rate - c.rate) > 1e-12) || Math.abs(gain - c.gain) > 1e-12) bad.push(c);
    }
    if (bad.length) { console.error(JSON.stringify(bad.slice(0, 3))); process.exit(1); }
    console.log(cases.length);
    """
    res = subprocess.run([NODE, "-e", script], input=json.dumps(cases), capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert res.returncode == 0, res.stderr
    assert int(res.stdout) == len(cases) == 240


# -- pack decoding & cache ----------------------------------------------------------------------------
def test_pack_store_decodes_quantizes_and_caches_on_disk(tmp_path: Path) -> None:
    first = SamplePackStore(cache_dir=tmp_path)
    sample = first.sample("80s-kit", 0)
    assert isinstance(sample, PackSample) and sample.sample_rate == 44100 and len(sample.frames) == 15400
    assert all(abs(v * 32767 - round(v * 32767)) < 1e-6 for v in sample.frames[:500])  # 16-bit grid
    cached = list(tmp_path.glob("80s-kit-0-*.wav"))
    assert len(cached) == 1
    again = SamplePackStore(cache_dir=tmp_path).sample("80s-kit", 0)  # read back from disk
    assert list(again.frames) == list(sample.frames)
    assert first.sample("80s-kit", 0) is sample  # memory cache
    with pytest.raises(FileNotFoundError):
        first.sample("no-such-pack", 0)
    with pytest.raises(IndexError):
        first.sample("80s-kit", 999)


# -- rendering --------------------------------------------------------------------------------------
def test_kit_pads_are_one_shots_and_unmapped_keys_are_silent(store) -> None:
    kit = load_library().get("80s-kit")
    frames, group = render_library_note(kit, store, 36, 0.05, 100, 22050)
    kick = store.sample("80s-kit", kit["sampler"]["kit"]["36"]["sample"])
    # a one-shot plays its whole sample however short the note is
    assert abs(len(frames) - kick.duration_sec * 22050) < 0.02 * 22050
    assert group is None and max(map(abs, frames)) > 0.05
    assert render_library_note(kit, store, 20, 0.5, 100, 22050) == ([], None)
    _, hat_group = render_library_note(kit, store, 42, 0.1, 100, 22050)
    assert hat_group == "hat"


def test_melodic_note_length_release_velocity_and_overrides(store) -> None:
    bass = load_library().get("slap-bass")
    rate = 22050
    short, _ = render_library_note(bass, store, 40, 0.2, 100, rate)
    release = bass["controls"]["release"]
    assert len(short) <= int((0.2 + max(0.02, release) + 0.02) * rate) + 2
    soft, _ = render_library_note(bass, store, 40, 0.2, 30, rate)
    assert rms(soft) < rms(short)
    flat, _ = render_library_note(bass, store, 40, 0.2, 30, rate, controls={"velocity": 0.0})
    loud, _ = render_library_note(bass, store, 40, 0.2, 127, rate, controls={"velocity": 0.0})
    assert rms(flat) == pytest.approx(rms(loud), rel=1e-9)  # no velocity sensitivity
    dark, _ = render_library_note(bass, store, 40, 0.2, 100, rate, controls={"cutoff": 300.0})
    assert rms(dark) < rms(short) * 0.8
    slow, _ = render_library_note(bass, store, 40, 0.4, 100, rate, controls={"attack": 0.3})
    assert rms(slow, 0, 1000) < rms(short, 0, 1000) * 0.3
    long_rel, _ = render_library_note(bass, store, 40, 0.2, 100, rate, controls={"release": 1.5})
    assert len(long_rel) > len(short) + rate


def test_looped_zone_sustains_beyond_its_sample(store) -> None:
    pad = load_library().get("warm-pad")
    zone = pick_zone(pad["sampler"], 60, 0.8)
    assert zone["loop"], "fixture assumption: warm-pad zones loop"
    frames, _ = render_library_note(pad, store, 60, 6.0, 100, 11025)
    assert len(frames) > 6.0 * 11025  # the note outlasts the recording thanks to the loop
    assert rms(frames, int(5.0 * 11025), int(5.8 * 11025)) > 0.01


def test_choke_group_cuts_the_open_hat(store) -> None:
    def render(second_pitch: int) -> list[float]:
        mb = MidiBuilder(ticks_per_beat=480, bpm=120)
        mb.add_track("Drums", channel=9, notes=[(46, 0, 1, 100), (second_pitch, 0.5, 0.25, 100)])  # open hat, then another hit
        return render_midi_to_audio(mb.build(), sample_rate=11025, track_presets={1: "80s-kit"}, registry=TimbreRegistry(), tail_sec=1.0).left

    with_closed = render(42)  # closed hat: same choke group
    with_kick = render(36)  # kick: no choke
    lo, hi = int(0.30 * 11025), int(0.45 * 11025)  # after the choke has decayed
    assert rms(with_closed, lo, hi) < rms(with_kick, lo, hi) * 0.7


def test_session_render_uses_real_samples_and_reports_it(tmp_path: Path) -> None:
    reg = TimbreRegistry(storage_dir=tmp_path)
    s = LoopSession("ses_0001", bpm=120, loop_bars=1, registry=reg)
    t = s.add_track(timbre="slap-bass")
    s.record(t.id, [[40, 0, 1], [43, 1, 1]], units="beats")
    info: dict = {}
    sampled = s.render_audio(sample_rate=11025, render_info=info)
    assert info == {"sampled": [1], "standin": []}
    assert list((tmp_path / "cache" / "library-samples").glob("slap-bass-*.wav")), "decoded samples are cached on disk"
    # the stand-in voice (used only if a pack cannot be decoded) sounds different
    standin = render_patch_note(reg.get_patch("slap-bass"), 40, 0.5, 0.8, 11025)
    assert rms(sampled.left, 0, 5000) > 0.01 and len(standin) > 0
    assert sampled.left[:2000] != standin[:2000]


def test_missing_pack_falls_back_to_standin(tmp_path: Path) -> None:
    reg = TimbreRegistry()
    reg._pack_store = SamplePackStore(library_dir=tmp_path)  # no packs here
    s = LoopSession("ses_0001", bpm=120, loop_bars=1, registry=reg)
    t = s.add_track(timbre="slap-bass")
    s.record(t.id, [[40, 0, 1]], units="beats")
    info: dict = {}
    buf = s.render_audio(sample_rate=8000, render_info=info)
    assert info == {"sampled": [], "standin": [1]}
    assert max(map(abs, buf.left)) > 0.01


# -- effects --------------------------------------------------------------------------------------
def test_biquad_lowpass_matches_web_audio_response() -> None:
    rate = 22050
    low = biquad_lowpass(tone(100, 0.5, rate), 1000, filter_q_db(0), rate)
    high = biquad_lowpass(tone(6000, 0.5, rate), 1000, filter_q_db(0), rate)
    assert rms(low, 2000) == pytest.approx(0.5 / math.sqrt(2), rel=0.02)  # passband ~unity
    assert rms(high, 2000) < 0.02
    # resonance peaks at the cutoff: +12.7 dB Q -> ~4.3x gain
    res = biquad_lowpass(tone(1000, 0.5, rate), 1000, filter_q_db(1.0), rate)
    flat = biquad_lowpass(tone(1000, 0.5, rate), 1000, filter_q_db(0.0), rate)
    assert rms(res, 4000) / rms(flat, 4000) == pytest.approx(10 ** (12.7 / 20) / 10 ** (0.7 / 20), rel=0.05)


def test_drive_attack_chorus_and_reverb() -> None:
    x = [0.1, 0.5, -0.9, 2.0, -3.0]
    y = drive_shape(x, 1.0)
    assert y[3] == pytest.approx(1.0) and y[4] == pytest.approx(-1.0) and abs(y[0]) > 0.1
    assert drive_shape(x, 0.0) == x
    ramp = attack_ramp([1.0] * 100, 0.5, 100)
    assert ramp[0] == 0.0 and ramp[25] == 0.5 and ramp[60] == 1.0
    rate = 8000
    sig = tone(440, 0.5, rate)
    assert chorus(sig, 0.0, rate) == sig
    ch = chorus(sig, 1.0, rate)
    assert len(ch) == len(sig) and ch != sig
    burst = tone(440, 0.1, rate) + [0.0] * (rate * 2)
    left, right = reverb(burst, rate)
    early, late = rms(left, int(0.2 * rate), int(0.5 * rate)), rms(left, int(1.6 * rate), int(2.0 * rate))
    assert early > 1e-3 and left != right  # a stereo tail after the burst has ended
    assert late < early * 0.2  # ... that decays


def test_validate_sound() -> None:
    assert validate_sound(None) == {} and validate_sound({}) == {}
    assert validate_sound({"reverb": 0.3, "cutoff": 800, "attack": None}) == {"cutoff": 800.0, "reverb": 0.3}
    assert set(SOUND_FIELDS) == {"attack", "release", "cutoff", "resonance", "drive", "chorus", "reverb", "velocity"}
    for bad, match in (([1], "object"), ({"wobble": 1}, "Unknown"), ({"drive": 2}, "within"), ({"reverb": "lots"}, "number"), ({"chorus": True}, "number")):
        with pytest.raises(ValueError, match=match):
            validate_sound(bad)


# -- track sound overrides in sessions ---------------------------------------------------------------
def _session_with(timbre: str, registry: TimbreRegistry | None = None) -> tuple[LoopSession, str]:
    s = LoopSession("ses_0001", bpm=120, loop_bars=1, registry=registry)
    t = s.add_track(timbre=timbre)
    s.record(t.id, [[60, 0, 0.5, 100], [64, 1, 0.5, 40], [67, 2, 1.5, 100]], units="beats")
    return s, t.id


def test_track_sound_is_validated_undoable_and_persisted() -> None:
    s, tid = _session_with("epiano")
    s.update_track(tid, sound={"cutoff": 900, "reverb": 0.4})
    assert s.get_track(tid).sound == {"cutoff": 900.0, "reverb": 0.4}
    assert s.to_dict()["tracks"][0]["sound"] == {"cutoff": 900.0, "reverb": 0.4}
    assert LoopSession.from_dict(json.loads(json.dumps(s.to_dict()))).get_track(tid).sound == {"cutoff": 900.0, "reverb": 0.4}
    with pytest.raises(ValueError, match="within"):
        s.update_track(tid, sound={"resonance": 3})
    assert s.get_track(tid).sound == {"cutoff": 900.0, "reverb": 0.4}
    assert s.undo() == "Edit track" and s.get_track(tid).sound == {}
    s.update_track(tid, sound={})
    assert s.get_track(tid).sound == {}


@pytest.mark.parametrize("timbre", ["epiano", "plucked_clean", "drum_kit", "slap-bass"])
def test_track_sound_changes_the_rendered_audio(timbre: str) -> None:
    s, tid = _session_with(timbre)
    plain = s.render_audio(sample_rate=8000)
    s.update_track(tid, sound={"cutoff": 400, "resonance": 0.5, "drive": 0.6})
    toned = s.render_audio(sample_rate=8000)
    assert toned.left != plain.left
    s.update_track(tid, sound={"reverb": 0.8})
    wet = s.render_audio(sample_rate=8000)
    assert wet.left != plain.left and wet.left != wet.right  # the reverb return is stereo
    s.update_track(tid, sound={"chorus": 1.0})
    assert s.render_audio(sample_rate=8000).left != plain.left


def test_velocity_and_envelope_overrides_on_custom_sample_patch() -> None:
    reg = TimbreRegistry()
    reg.add_sample(load_wav_sample(make_wav(220.0, 3.0), "tone", root_pitch=57))
    reg.register_patch({"id": "tone", "engine": "sample", "sample_id": "tone"})
    s, tid = _session_with("tone", registry=reg)
    base = s.render_audio(sample_rate=8000)
    s.update_track(tid, sound={"velocity": 0.0})
    flat = s.render_audio(sample_rate=8000)
    beat = 8000 // 2  # 0.5 s per beat at 120 BPM
    # the quiet (velocity 40) note gets as loud as the others when sensitivity is 0
    assert rms(flat.left, beat, beat + 1500) > rms(base.left, beat, beat + 1500) * 1.5
    s.update_track(tid, sound={"release": 2.0})
    assert rms(s.render_audio(sample_rate=8000).left, int(3.6 * beat), 4 * beat) > rms(base.left, int(3.6 * beat), 4 * beat)


def test_patch_resonance_drive_velocity_and_one_shot_fields() -> None:
    reg = TimbreRegistry()
    reg.add_sample(load_wav_sample(make_wav(220.0, 0.6), "hit", root_pitch=57))
    patch = SynthPatch.from_dict(
        {"id": "hit", "engine": "sample", "sample_id": "hit", "one_shot": True, "resonance": 0.5, "cutoff_hz": 900,
         "drive": 0.3, "velocity_sensitivity": 0.25}
    )  # fmt: skip
    assert patch.to_dict()["one_shot"] is True and patch.to_dict()["velocity_sensitivity"] == 0.25
    sample = reg.get_sample("hit")
    frames = render_patch_note(patch, 57, 0.05, 0.8, 8000, sample=sample)
    assert len(frames) >= int(0.6 * 8000)  # one-shot: the whole sample despite a 50 ms note
    quiet = render_patch_note(patch, 57, 0.05, 0.2, 8000, sample=sample)
    assert rms(quiet) > rms(frames) * 0.6  # low velocity sensitivity
    with pytest.raises(ValueError, match="one_shot"):
        SynthPatch.from_dict({"id": "x", "engine": "waveform", "one_shot": True})
    with pytest.raises(ValueError, match="resonance"):
        SynthPatch.from_dict({"id": "x", "engine": "waveform", "resonance": 2})
