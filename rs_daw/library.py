"""RockShiny preset library: importer, catalog, timbre mapping, riffs/loops, and demo songs.

Layout (produced by :func:`import_rockshiny_presets`)::

    web/presets/source/<family>/<id>.json   original rockshiny-preset/2 files (verbatim)
    web/presets/samples/<id>.js             sample packs: MP3 data URIs (+ "use strict")
    web/presets/library.json                compact catalog for the Python server
    web/presets/library.js                  the same catalog for the browser (script-loadable)

Playback fidelity: the browser plays the real multi-zone samples (Web Audio decodes MP3
natively) and can render them to WAV client-side. The standard-library Python renderer cannot
decode MP3, so server-side WAV exports use a *stand-in* synth voice per preset (family-appropriate
engine shaped by the preset's own envelope/filter/drive controls). Such renders are flagged.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

LIBRARY_FORMAT = "rs-daw-library/1"
PRESET_FORMAT = "rockshiny-preset/2"
PRESET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
SAMPLE_PACK_RE = re.compile(r"^samples/([a-z0-9][a-z0-9_-]{0,47})\.js$")

# RockShiny family -> (source folder, rs_daw track family)
FAMILY_DIRS: dict[str, str] = {
    "Keyboards": "keyboards",
    "Mallets": "mallets",
    "Guitars": "guitars",
    "Bass": "bass",
    "Strings": "strings",
    "Brass": "brass",
    "Woodwinds": "woodwinds",
    "Synths": "synths",
    "Voices": "voices",
    "World": "world",
    "Drums": "drums",
    "From songs": "from-songs",
    "Riffs & Loops": "riffs-loops",
}
FAMILY_ORDER = list(FAMILY_DIRS)

# General MIDI programs (0-based) so exported .mid files open with sensible sounds elsewhere.
GM_BY_ID: dict[str, int] = {
    "grand-piano": 0, "bright-piano": 1, "upright-piano": 0, "honky-tonk-piano": 3, "felt-piano": 0,
    "toy-piano": 8, "electric-piano": 4, "fm-piano": 5, "reed-piano": 4, "harpsichord": 6, "clavinet": 7,
    "wah-clavinet": 7, "jazz-organ": 16, "rock-organ": 18, "gospel-organ": 16, "combo-organ": 17,
    "church-organ": 19, "full-organ": 19, "harmonium": 20, "accordion": 21, "bandoneon": 23, "melodica": 22,
    "celesta": 8, "glockenspiel": 9, "music-box": 10, "vibraphone": 11, "marimba": 12, "xylophone": 13,
    "tubular-bells": 14, "handbells": 14, "kalimba": 108, "steel-drum": 114,
    "nylon-guitar": 24, "clean-guitar": 27, "jazz-guitar": 26, "steel-guitar": 25, "twelve-string": 25,
    "funk-guitar": 27, "palm-muted-guitar": 28, "crunch-guitar": 29, "distortion-guitar": 30,
    "metal-guitar": 30, "banjo": 105, "mandolin": 25, "ukulele": 24,
    "upright-bass": 32, "finger-bass": 33, "pick-bass": 34, "fretless-bass": 35, "slap-bass": 36,
    "muted-bass": 33, "synth-bass": 38, "acid-bass": 38, "reese-bass": 39, "fm-bass": 39, "sub-bass": 38,
    "solo-violin": 40, "solo-viola": 41, "solo-cello": 42, "contrabass": 43, "tremolo-strings": 44,
    "pizzicato-strings": 45, "harp": 46, "string-ensemble": 48, "chamber-strings": 48, "slow-strings": 49,
    "synth-strings": 50, "trumpet": 56, "trombone": 57, "tuba": 58, "muted-trumpet": 59, "french-horn": 60,
    "brass-section": 61, "synth-brass": 62, "flugelhorn": 56, "piccolo": 72, "flute": 73, "recorder": 74,
    "pan-flute": 75, "oboe": 68, "clarinet": 71, "bassoon": 70, "alto-sax": 65, "tenor-sax": 66,
    "harmonica": 22, "choir-aah": 52, "choir-ooh": 53, "children-choir": 52, "male-choir": 52,
    "female-voices": 52, "solo-voice": 53, "synth-voice": 54, "whistle": 78, "sitar": 104, "koto": 107,
    "shamisen": 106, "bagpipes": 109, "shakuhachi": 77, "lap-steel": 25, "oud": 24, "erhu": 110,
    "balalaika": 105, "square-lead": 80, "saw-lead": 81, "sine-lead": 80, "sync-lead": 84,
    "chiptune": 80, "supersaw": 81, "pluck-synth": 81, "poly-synth": 90, "house-stab": 81,
    "bell-pluck": 98, "warm-pad": 89, "air-pad": 91, "dark-pad": 95, "glass-pad": 92, "pwm-pad": 90,
    "sweep-pad": 95,
}  # fmt: skip
GM_BY_FAMILY = {
    "Keyboards": 0, "Mallets": 12, "Guitars": 27, "Bass": 33, "Strings": 48, "Brass": 61, "Woodwinds": 73,
    "Synths": 81, "Voices": 52, "World": 104, "Drums": 0,
}  # fmt: skip


def track_family(preset: Mapping[str, Any]) -> str:
    """rs_daw track family (guitar/bass/keyboard/drums) for a RockShiny preset."""
    family = preset.get("family")
    sampler = preset.get("sampler") or {}
    if family == "Drums" or sampler.get("kit"):
        return "drums"
    if family == "Guitars":
        return "guitar"
    if family == "Bass":
        return "bass"
    if family == "From songs":
        category = str(preset.get("category", "")).lower()
        return "bass" if category == "bass" else "keyboard"
    return "keyboard"


def gm_program(preset: Mapping[str, Any]) -> int:
    pid = str(preset.get("id"))
    if pid in GM_BY_ID:
        return GM_BY_ID[pid]
    if track_family(preset) == "bass":
        return 33
    return GM_BY_FAMILY.get(str(preset.get("family")), 0)


# ----------------------------------------------------------------------------------------------
# Catalog
# ----------------------------------------------------------------------------------------------
def _compact_preset(preset: Mapping[str, Any]) -> dict[str, Any]:
    """The subset of a rockshiny-preset/2 file the DAW needs (drops the large timbre analysis)."""
    out: dict[str, Any] = {
        "id": preset["id"],
        "name": preset["name"],
        "family": preset["family"],
        "instrument": preset.get("instrument") or preset.get("category") or "",
        "category": preset.get("category", ""),
        "tags": list(preset.get("tags") or []),
        "description": preset.get("description", ""),
        "engine": preset["engine"],
        "controls": dict(preset.get("controls") or {}),
        "quality": preset.get("quality", 1.0),
    }
    source = preset.get("source") or {}
    if source.get("song"):
        out["song"] = {k: source.get(k) for k in ("song", "artist", "genre", "method") if source.get(k) is not None}
    if preset["engine"] == "sampler":
        sampler = preset["sampler"]
        out["track_family"] = track_family(preset)
        out["gm_program"] = gm_program(preset)
        out["sampler"] = {
            "zones": sampler.get("zones") or [],
            "kit": sampler.get("kit"),
            "oneShot": bool(sampler.get("oneShot")),
            "count": sampler.get("count"),
            "rate": sampler.get("rate"),
            "samples": f"presets/samples/{sample_pack(preset)}.js",
        }
    else:
        out["pattern"] = dict(preset["pattern"])
    return out


def sample_pack(preset: Mapping[str, Any]) -> str:
    """Name of the sample pack a sampler preset plays (presets may share one, e.g. slow-strings)."""
    match = SAMPLE_PACK_RE.match(str((preset.get("sampler") or {}).get("samples", "")))
    if not match:
        raise ValueError(f"Preset {preset.get('id')!r} has an invalid sample pack path")
    return match.group(1)


def validate_preset(preset: Any, name: str = "preset") -> list[str]:
    """Structural checks for an imported rockshiny-preset/2 document."""
    errors: list[str] = []
    if not isinstance(preset, dict):
        return [f"{name}: not a JSON object"]
    if preset.get("format") != PRESET_FORMAT:
        errors.append(f"{name}: format must be {PRESET_FORMAT!r}")
    pid = preset.get("id")
    if not isinstance(pid, str) or not PRESET_ID_RE.match(pid):
        errors.append(f"{name}: invalid id {pid!r}")
    if preset.get("family") not in FAMILY_DIRS:
        errors.append(f"{name}: unknown family {preset.get('family')!r}")
    engine = preset.get("engine")
    if engine == "sampler":
        sampler = preset.get("sampler")
        if not isinstance(sampler, dict):
            errors.append(f"{name}: sampler missing")
        else:
            zones = sampler.get("zones") or []
            kit = sampler.get("kit") or {}
            if not zones and not kit:
                errors.append(f"{name}: sampler has neither zones nor a kit")
            count = sampler.get("count")
            refs = [z.get("sample") for z in zones] + [v.get("sample") for v in kit.values()]
            if not isinstance(count, int) or any(not isinstance(r, int) or not (0 <= r < count) for r in refs):
                errors.append(f"{name}: sample references out of range")
            if not SAMPLE_PACK_RE.match(str(sampler.get("samples", ""))):
                errors.append(f"{name}: sample pack must be 'samples/<name>.js', got {sampler.get('samples')!r}")
            for z in zones:
                if not (0 <= z.get("lo", -1) <= z.get("hi", -1) <= 127):
                    errors.append(f"{name}: bad zone key range {z.get('lo')}..{z.get('hi')}")
                    break
    elif engine == "pattern":
        pattern = preset.get("pattern")
        if not isinstance(pattern, dict) or not isinstance(pattern.get("notes"), list) or not pattern["notes"]:
            errors.append(f"{name}: pattern has no notes")
        elif not isinstance(pattern.get("preset"), str):
            errors.append(f"{name}: pattern must name the preset that plays it")
    else:
        errors.append(f"{name}: unknown engine {engine!r}")
    return errors


def import_rockshiny_presets(source_dir: str | Path, dest_dir: str | Path) -> dict[str, Any]:
    """Import a RockShiny preset export (``<family>/*.json`` + ``samples/*.js``) into ``dest_dir``.

    Idempotent: re-running with the same input reproduces the same files. Invalid presets and
    riffs that reference missing instruments raise ``ValueError`` listing every problem.
    """
    src = Path(source_dir)
    dest = Path(dest_dir)
    # Accept a raw RockShiny export (<family>/*.json) or an integrated library (source/<family>/*.json).
    json_root = src / "source" if (src / "source").is_dir() else src
    if src.resolve() == dest.resolve():
        raise ValueError("Import into a different directory than the source")
    presets: list[dict[str, Any]] = []
    errors: list[str] = []
    for folder in FAMILY_DIRS.values():
        for path in sorted((json_root / folder).glob("*.json")) if (json_root / folder).is_dir() else []:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"{path.name}: {exc}")
                continue
            problems = validate_preset(doc, f"{folder}/{path.name}")
            if not problems and doc["id"] != path.stem:
                problems.append(f"{folder}/{path.name}: id {doc['id']!r} does not match the file name")
            if not problems and FAMILY_DIRS[doc["family"]] != folder:
                problems.append(f"{folder}/{path.name}: family {doc['family']!r} belongs in {FAMILY_DIRS[doc['family']]}/")
            if not problems and doc["engine"] == "sampler" and not (src / "samples" / f"{sample_pack(doc)}.js").is_file():
                problems.append(f"{folder}/{path.name}: sample pack samples/{sample_pack(doc)}.js is missing")
            errors.extend(problems)
            if not problems:
                presets.append(doc)
    ids = [p["id"] for p in presets]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        errors.append(f"duplicate preset ids: {dupes}")
    instruments = {p["id"] for p in presets if p["engine"] == "sampler"}
    packs = {sample_pack(p) for p in presets if p["engine"] == "sampler"}
    for p in presets:
        if p["engine"] == "pattern" and p["pattern"]["preset"] not in instruments:
            errors.append(f"riff {p['id']!r} is played by unknown preset {p['pattern']['preset']!r}")
    if not presets and not errors:
        errors.append(f"no presets found under {json_root} (expected <family>/*.json folders)")
    if errors:
        raise ValueError("RockShiny import failed:\n  " + "\n  ".join(errors))

    if (dest / "source").exists():
        shutil.rmtree(dest / "source")
    (dest / "samples").mkdir(parents=True, exist_ok=True)
    for stale in (dest / "samples").glob("*.js"):
        if stale.stem not in packs:
            stale.unlink()
    for doc in presets:
        target = dest / "source" / FAMILY_DIRS[doc["family"]] / f"{doc['id']}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    for pack in sorted(packs):
        _copy_sample_pack(src / "samples" / f"{pack}.js", dest / "samples" / f"{pack}.js")

    order = {f: i for i, f in enumerate(FAMILY_ORDER)}
    compact = sorted((_compact_preset(p) for p in presets), key=lambda p: (order[p["family"]], p["name"].lower()))
    catalog = {
        "format": LIBRARY_FORMAT,
        "source": "RockShiny Studio preset library",
        "families": [
            {"name": fam, "count": sum(1 for p in compact if p["family"] == fam)}
            for fam in FAMILY_ORDER
            if any(p["family"] == fam for p in compact)
        ],
        "presets": compact,
    }
    text = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
    (dest / "library.json").write_text(text + "\n", encoding="utf-8")
    (dest / "library.js").write_text(
        "/* RS Studio DAW preset library (generated by `rs-daw import-presets`; do not edit) */\n"
        '"use strict";\n(typeof window !== "undefined" ? window : globalThis).RSDawLibrary = ' + text + ";\n",
        encoding="utf-8",
    )
    load_library.cache_clear()
    return {
        "presets": len(compact),
        "instruments": sum(1 for p in compact if p["engine"] == "sampler"),
        "riffs": sum(1 for p in compact if p["engine"] == "pattern"),
        "families": catalog["families"],
        "dest": str(dest),
    }


def _copy_sample_pack(src: Path, dest: Path) -> None:
    """Copy a RockShiny sample pack, adding a strict-mode directive after its header comment."""
    text = src.read_text(encoding="utf-8")
    if '"use strict";' not in text[:400]:
        lines = text.split("\n", 1)
        if lines[0].startswith("/*") and len(lines) == 2:
            text = lines[0] + '\n"use strict";\n' + lines[1]
        else:
            text = '"use strict";\n' + text
    if not dest.exists() or dest.read_text(encoding="utf-8") != text:
        dest.write_text(text, encoding="utf-8")


def default_library_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "web" / "presets"


@dataclass(frozen=True)
class PresetLibrary:
    presets: tuple[dict[str, Any], ...]

    @property
    def instruments(self) -> list[dict[str, Any]]:
        return [p for p in self.presets if p["engine"] == "sampler"]

    @property
    def riffs(self) -> list[dict[str, Any]]:
        return [p for p in self.presets if p["engine"] == "pattern"]

    def get(self, preset_id: str) -> dict[str, Any]:
        for p in self.presets:
            if p["id"] == preset_id:
                return p
        raise KeyError(f"Unknown library preset {preset_id!r}")

    def has(self, preset_id: str) -> bool:
        return any(p["id"] == preset_id for p in self.presets)


@lru_cache(maxsize=4)
def load_library(directory: str | None = None) -> PresetLibrary:
    """Load the compact catalog (empty library when it has not been imported)."""
    path = Path(directory) if directory else default_library_dir()
    catalog_path = path / "library.json"
    if not catalog_path.is_file():
        return PresetLibrary(presets=())
    data = json.loads(catalog_path.read_text(encoding="utf-8"))
    if data.get("format") != LIBRARY_FORMAT:
        raise ValueError(f"{catalog_path} is not an {LIBRARY_FORMAT} catalog")
    return PresetLibrary(presets=tuple(data["presets"]))


# ----------------------------------------------------------------------------------------------
# Stand-in voices for the pure-Python renderer
# ----------------------------------------------------------------------------------------------
_ORGANISH = ("organ", "harmonium", "accordion", "melodica", "bandoneon", "bagpipes")
_SYNTH_BASS = ("synth-bass", "acid-bass", "reese-bass", "fm-bass", "sub-bass")
_HEAVY_GUITAR = ("distortion", "metal", "crunch")


def standin_patch_fields(preset: Mapping[str, Any]) -> dict[str, Any]:
    """SynthPatch keyword fields approximating a sampled preset with the built-in engines."""
    pid = str(preset["id"])
    family = preset["family"]
    controls = preset.get("controls") or {}
    attack = max(0.004, float(controls.get("attack", 0.0)))
    release = max(0.05, float(controls.get("release", 0.2)))
    cutoff_ctrl = float(controls.get("cutoff", 20000.0))
    env = {"attack_sec": attack, "decay_sec": 0.15, "sustain_level": 0.7, "release_sec": release}
    tf = track_family(preset)
    if tf == "drums":
        return {"engine": "drum_kit"}
    if tf == "guitar":
        drive = 0.65 if any(k in pid for k in _HEAVY_GUITAR) else float(controls.get("drive", 0.0)) * 2
        bright = 0.72 if pid in ("steel-guitar", "twelve-string", "banjo", "mandolin") else 0.62
        return {"engine": "karplus", "decay": 0.996, "brightness": bright, "drive": min(4.0, drive), "tail_sec": min(1.0, release)}
    if tf == "bass":
        if pid in _SYNTH_BASS:
            return {"engine": "waveform", "waveform": "saw", "envelope": env, "cutoff_hz": min(cutoff_ctrl, 900.0)}
        return {"engine": "waveform", "waveform": "bass_finger", "envelope": env, "cutoff_hz": 720.0}
    if family in ("Keyboards", "Mallets", "From songs"):
        if any(k in pid for k in _ORGANISH):
            return {"engine": "waveform", "waveform": "square", "envelope": dict(env, sustain_level=0.85), "cutoff_hz": min(cutoff_ctrl, 2600.0)}
        return {"engine": "waveform", "waveform": "epiano", "envelope": env, "velocity_scale": 0.85}
    if family in ("Woodwinds", "Voices"):
        return {"engine": "waveform", "waveform": "triangle", "envelope": dict(env, attack_sec=max(0.03, attack)), "cutoff_hz": min(cutoff_ctrl, 3200.0)}
    if family == "Synths" and "lead" not in pid and pid not in ("chiptune", "supersaw"):
        return {"engine": "waveform", "waveform": "saw", "envelope": env, "cutoff_hz": min(cutoff_ctrl, 2200.0), "velocity_scale": 0.8}
    # Strings, brass, world, synth leads
    return {"engine": "waveform", "waveform": "saw", "envelope": env, "cutoff_hz": min(cutoff_ctrl, 2800.0), "velocity_scale": 0.8}


# ----------------------------------------------------------------------------------------------
# Riffs & loops -> notes
# ----------------------------------------------------------------------------------------------
def riff_swing_ratio(swing: float) -> float:
    """RockShiny pattern swing (fraction of an eighth the off-beat is delayed) -> MPC ratio."""
    return max(0.5, min(0.75, 0.5 + float(swing) / 2.0))


def riff_notes(
    riff: Mapping[str, Any],
    loop_beats: float,
    transpose: int = 0,
    beats_per_bar: float = 4.0,
) -> list[tuple[int, float, float, int]]:
    """Tile a riff across ``loop_beats`` (beats) and return (pitch, start, duration, velocity).

    Melodic riffs are root-relative and transposable; drum riffs hold absolute GM keys and are
    never transposed. Swing is applied as a
    bar-relative eighth-note time warp (the same warp the quantizer uses).
    """
    from fractions import Fraction

    from rs_daw.midi import TempoMap, TimeSignature
    from rs_daw.quantize import GrooveGrid

    pattern = riff["pattern"]
    length = float(pattern.get("bars", 1)) * float(pattern.get("beats", beats_per_bar))
    if length <= 0:
        raise ValueError("Riff has no length")
    root = int(pattern.get("root", 60))
    drums = bool(pattern.get("drums"))
    ratio = riff_swing_ratio(pattern.get("swing", 0.0) or 0.0)
    grid = None
    if ratio > 0.5:
        tpb = 480
        tmap = TempoMap(tpb, [(0, 500_000)], [TimeSignature(0, int(round(beats_per_bar)), 4)])
        grid = GrooveGrid(tmap, grid="1/8", swing=Fraction(ratio).limit_denominator(1000))
    repeats = max(1, math.ceil(loop_beats / length - 1e-9))
    out: list[tuple[int, float, float, int]] = []
    for rep in range(repeats):
        offset = rep * length
        for note in pattern["notes"]:
            start = offset + float(note["t"])
            if start >= loop_beats - 1e-9:
                continue
            end = start + max(0.01, float(note["d"]))
            if grid is not None:
                start = float(grid.warp(Fraction(start).limit_denominator(3840) * 480)) / 480
                end = float(grid.warp(Fraction(end).limit_denominator(3840) * 480)) / 480
            # Drum patterns store absolute GM keys (36 kick, 38 snare, 42 hat...); melodic patterns
            # store semitone offsets from the pattern root.
            pitch = int(note["m"]) if drums else root + int(note["m"]) + int(transpose)
            if not (0 <= pitch <= 127):
                continue
            velocity = max(1, min(127, int(round(float(note.get("v", 0.8)) * 127))))
            out.append((pitch, round(start, 4), round(max(0.01, min(end, loop_beats) - start), 4), velocity))
    return out


# ----------------------------------------------------------------------------------------------
# Demo songs (the Song Library's "songlist"): key- and tempo-compatible loop combinations
# ----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class DemoPart:
    riff: str
    name: str
    transpose: int = 0
    instrument: str | None = None  # swap the riff's own instrument for another library preset
    gain: float = 0.8
    pan: float = 0.0


@dataclass(frozen=True)
class DemoSong:
    id: str
    title: str
    genre: str
    bpm: float
    key: str
    bars: int
    description: str
    parts: tuple[DemoPart, ...]

    def to_dict(self, library: PresetLibrary | None = None) -> dict[str, Any]:
        lib = library or load_library()
        parts = []
        for part in self.parts:
            riff = lib.get(part.riff) if lib.has(part.riff) else None
            instrument_id = part.instrument or (riff["pattern"]["preset"] if riff else None)
            instrument = lib.get(instrument_id) if instrument_id and lib.has(instrument_id) else None
            parts.append(
                {
                    "name": part.name,
                    "riff": part.riff,
                    "instrument": instrument_id,
                    "instrument_name": instrument["name"] if instrument else instrument_id,
                }
            )
        return {
            "id": self.id,
            "title": self.title,
            "genre": self.genre,
            "bpm": self.bpm,
            "key": self.key,
            "bars": self.bars,
            "description": self.description,
            "parts": parts,
        }


DEMO_SONGS: tuple[DemoSong, ...] = (
    DemoSong("funk-night", "Funk Night", "Funk", 104, "E", 2, "Tight kit, slap-bass octaves and sixteenth-note guitar chops in E.", (
        DemoPart("funk-groove", "Drums", gain=0.85),
        DemoPart("funk-octaves", "Slap Bass", pan=-0.1),
        DemoPart("funk-chops", "Funk Guitar", gain=0.7, pan=0.3),
    )),
    DemoSong("house-party", "House Party", "House", 124, "C", 2, "Four-on-the-floor with an offbeat bass and a piano stab line in C.", (
        DemoPart("house-beat", "Drums", gain=0.85),
        DemoPart("house-bass", "Bass"),
        DemoPart("house-piano", "Piano", gain=0.65, pan=0.2),
    )),
    DemoSong("rock-drive", "Rock Drive", "Rock", 128, "E", 2, "Driving eighths on the bass under a palm-muted power riff in E.", (
        DemoPart("rock-beat", "Drums", gain=0.85),
        DemoPart("rock-eighths", "Pick Bass", pan=-0.1),
        DemoPart("power-riff", "Palm-Muted Guitar", gain=0.7, pan=0.25),
    )),
    DemoSong("jazz-club", "Jazz Club", "Jazz", 132, "G", 2, "Swinging ride, a walking upright bass and boogie-woogie piano in G.", (
        DemoPart("jazz-swing", "Drums", gain=0.75),
        DemoPart("walking-bass", "Upright Bass"),
        DemoPart("boogie-woogie", "Piano", gain=0.6, pan=0.2),
    )),
    DemoSong("lofi-study", "Lo-fi Study", "Lo-fi", 78, "C", 2, "Dusty swung beat, a felt-piano arpeggio and a music box on top, in C.", (
        DemoPart("lofi-beat", "Drums", gain=0.8),
        DemoPart("ballad-arpeggio", "Felt Piano", instrument="felt-piano", gain=0.7),
        DemoPart("music-box-lullaby", "Music Box", gain=0.5, pan=0.3),
    )),
    DemoSong("trance-lift", "Trance Lift", "Trance", 136, "A", 2, "Techno drive under a pluck arp, an eighties arp and an acid line, all in A.", (
        DemoPart("techno-drive", "Drums", gain=0.85),
        DemoPart("acid-line", "Acid Bass", transpose=-3),
        DemoPart("trance-arp", "Pluck Arp", gain=0.6, pan=-0.25),
        DemoPart("eighties-arp", "Poly Arp", gain=0.5, pan=0.25),
    )),
    DemoSong("island-breeze", "Island Breeze", "Latin / Calypso", 112, "C", 2, "Tumbao percussion, a marimba groove and steel-drum calypso in C.", (
        DemoPart("latin-tumbao", "Percussion", gain=0.8),
        DemoPart("marimba-groove", "Marimba", gain=0.7, pan=-0.2),
        DemoPart("steel-drum-calypso", "Steel Drum", transpose=-2, gain=0.6, pan=0.25),
    )),
    DemoSong("chip-trap", "Chip Trap", "Trap", 140, "C", 2, "Half-time trap hats, a chiptune arpeggio and tremolo strings in C.", (
        DemoPart("trap-beat", "Drums", gain=0.85),
        DemoPart("chip-arp", "Chiptune", gain=0.5, pan=0.2),
        DemoPart("string-ostinato", "Strings", gain=0.6, pan=-0.2),
    )),
)  # fmt: skip


def get_demo(demo_id: str) -> DemoSong:
    for demo in DEMO_SONGS:
        if demo.id == demo_id:
            return demo
    raise KeyError(f"Unknown demo song {demo_id!r}")


def demo_songs(library: PresetLibrary | None = None) -> list[dict[str, Any]]:
    """Demo songs whose riffs are all present in the library."""
    lib = library or load_library()
    return [d.to_dict(lib) for d in DEMO_SONGS if all(lib.has(p.riff) for p in d.parts)]


def iter_family_counts(presets: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in presets:
        counts[p["family"]] = counts.get(p["family"], 0) + 1
    return counts


def library_summary(library: PresetLibrary | None = None) -> dict[str, Any]:
    lib = library or load_library()
    return {
        "instruments": len(lib.instruments),
        "riffs": len(lib.riffs),
        "families": iter_family_counts(lib.presets),
    }


__all__: Sequence[str] = (
    "DEMO_SONGS",
    "DemoPart",
    "DemoSong",
    "PresetLibrary",
    "demo_songs",
    "get_demo",
    "gm_program",
    "import_rockshiny_presets",
    "library_summary",
    "load_library",
    "riff_notes",
    "riff_swing_ratio",
    "sample_pack",
    "standin_patch_fields",
    "track_family",
    "validate_preset",
)
