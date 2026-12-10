"""Offline local HTTP server: web frontend, fixture API, loop-session API, and timbre/sample API.

Routes (all JSON unless noted; errors are ``{"error": "..."}`` with 400/404/405/409/411/413/415)::

    GET    /api/health | /api/tunings | /api/instruments | /api/catalog
    GET    /api/songs/<song_id>/chart | midi | wav

    GET    /api/timbres                      POST /api/timbres[?overwrite=1]
    GET    /api/timbres/<id>                 DELETE /api/timbres/<id>
    GET    /api/timbres/<id>/preview.wav?pitch=60&duration=1&velocity=100&sample_rate=22050
    GET    /api/samples                      POST /api/samples?id=..&root=C4[&name=&loop_start=&loop_end=&overwrite=1]
    GET    /api/samples/<id>                 (raw WAV body, audio/wav)
    GET    /api/samples/<id>/wav             DELETE /api/samples/<id>

    GET    /api/progression/presets          POST /api/progression/preview
    GET    /api/library[?family=&q=]         GET /api/demos
    POST   /api/sessions {"demo": id}        POST /api/sessions/<sid>/loops {"loop_id", "transpose"}

    GET    /api/sessions                     POST /api/sessions
    GET    /api/sessions/<sid>               DELETE /api/sessions/<sid>
    POST   /api/sessions/<sid>/settings | undo | redo | progression
    POST   /api/sessions/<sid>/tracks
    POST   /api/sessions/<sid>/tracks/<tid>  DELETE /api/sessions/<sid>/tracks/<tid>
    POST   /api/sessions/<sid>/tracks/<tid>/record | quantize | restore-timing | clear | notes
    DELETE /api/sessions/<sid>/tracks/<tid>/takes/<take_id>
    GET    /api/sessions/<sid>/export.mid | export.wav | export.chart.json  (?loops=&include_muted=&sample_rate=)

Session mutations accept an optional ``expected_revision`` (409 on mismatch) and return
``{"session": {...}, ...}`` with the full updated session.
"""

from __future__ import annotations

import json
import mimetypes
import re
from collections.abc import Callable, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlunsplit

from rs_daw.audio import (
    TIMBRE_ENGINES,
    TIMBRE_FAMILIES,
    TimbreRegistry,
    encode_wav_bytes,
    load_wav_sample,
    render_midi_to_audio,
    validate_timbre_id,
    write_wav,
)
from rs_daw.chart import list_supported_tunings
from rs_daw.codecs import (
    SUPPORTED_UPLOAD_TYPES,
    CodecError,
    CodecUnavailable,
    decode_audio_bytes,
    sniff_format,
    system_decoder,
)
from rs_daw.fixtures import FIXTURE_SPECS, compile_fixture_chart, get_fixture_spec
from rs_daw.instruments import INSTRUMENT_PROFILES, get_tuning, note_name_to_midi
from rs_daw.library import demo_songs, library_summary, load_library
from rs_daw.progression import (
    build_progression,
    list_progression_presets,
    progression_fret_voicings,
    progression_to_midi,
)
from rs_daw.session import LoopSession, RevisionConflict, SessionStore

MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".mid": "audio/midi",
    ".wav": "audio/wav",
}
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_WAV_BYTES = 48 * 1024 * 1024
SERVICE_VERSION = "1.0.0"
API_CAPABILITIES = (
    "fixtures", "sessions", "timbres", "samples", "progressions", "library", "demos",
    "track-sound", "restore-timing", "sampled-render", "audio-decode",
)  # fmt: skip
STANDIN_NOTE = "some library presets rendered with stand-in synth voices (sample pack missing or undecodable)"
SAMPLED_NOTE = "sampled"  # library presets rendered from their real samples


def render_note(info: Mapping[str, Any]) -> str:
    """Value of the X-RSDaw-Render header: exact (no library voices), sampled, or a stand-in note."""
    if info.get("standin"):
        return STANDIN_NOTE
    return SAMPLED_NOTE if info.get("sampled") else "exact"


def default_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def local_url(host: str, port: int, path: str = "/") -> str:
    """Browser URL for a bound local address (0.0.0.0 / :: are shown as 127.0.0.1)."""
    shown = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    return urlunsplit(("http", f"{shown}:{port}", path, "", ""))


class ApiError(Exception):
    """An error with an explicit HTTP status, rendered as ``{"error": message}``."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _err_text(exc: BaseException) -> str:
    return str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)


def _query_int(query: Mapping[str, list[str]], name: str, default: int, lo: int, hi: int) -> int:
    raw = query.get(name, [None])[-1]
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"Query parameter '{name}' must be an integer") from exc
    if not (lo <= value <= hi):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"Query parameter '{name}' must be within [{lo}, {hi}]")
    return value


def _query_float(query: Mapping[str, list[str]], name: str, default: float, lo: float, hi: float) -> float:
    raw = query.get(name, [None])[-1]
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"Query parameter '{name}' must be a number") from exc
    if not (lo <= value <= hi):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"Query parameter '{name}' must be within [{lo}, {hi}]")
    return value


def _query_bool(query: Mapping[str, list[str]], name: str) -> bool:
    return query.get(name, ["0"])[-1].lower() in ("1", "true", "yes", "on")


def _shape_string(shape: Any, string_count: int) -> str:
    """Chord-diagram string, lowest string first: 'x32010'; frets >= 10 are bracketed, e.g. 'x(10)...'."""
    frets = {pos.string_index: pos.fret for pos in shape}
    cells = []
    for idx in range(string_count):
        fret = frets.get(idx)
        cells.append("x" if fret is None else (str(fret) if fret < 10 else f"({fret})"))
    return "".join(cells)


def _pitch_param(raw: str, name: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        try:
            return note_name_to_midi(raw)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"'{name}' must be a MIDI number or note name like C4") from exc
    if not (0 <= value <= 127):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"'{name}' must be within [0, 127]")
    return value


Handler = Callable[["StudioRequestHandler", re.Match[str], dict[str, list[str]]], None]
_ROUTES: list[tuple[str, re.Pattern[str], str]] = []


def route(method: str, pattern: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Register a handler for ``method`` + a full-match path regex with named groups."""

    def decorator(fn: Callable[..., None]) -> Callable[..., None]:
        _ROUTES.append((method, re.compile(pattern + r"\Z"), fn.__name__))
        return fn

    return decorator


ID = r"[A-Za-z0-9_.\-]+"


class StudioRequestHandler(BaseHTTPRequestHandler):
    """Serves local static assets from web/ plus the JSON/MIDI/WAV API routes."""

    web_dir: Path
    fixtures_dir: Path
    store: SessionStore
    registry: TimbreRegistry
    # HTTP/1.0 (one request per connection): an error raised before the body is read can never
    # leave unread bytes that a keep-alive connection would misparse as the next request.

    def log_message(self, format: str, *args: Any) -> None:
        # Keep unit tests and CLI output tidy unless overridden
        return

    # -- response helpers ---------------------------------------------------------------
    def _send_bytes(self, status: int, content_type: str, body: bytes, headers: Mapping[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _send_download(self, content_type: str, body: bytes, filename: str) -> None:
        self._send_bytes(HTTPStatus.OK, content_type, body, {"Content-Disposition": f'attachment; filename="{filename}"'})

    # -- request helpers ----------------------------------------------------------------
    def _read_body(self, limit: int) -> bytes:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(HTTPStatus.LENGTH_REQUIRED, "Chunked bodies are not supported; send Content-Length")
            return b""
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length") from exc
        if length < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
        if length > limit:
            self.close_connection = True  # do not try to drain an oversized body
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Request body exceeds {limit} bytes")
        return self.rfile.read(length)

    def _json_body(self) -> dict[str, Any]:
        raw = self._read_body(MAX_JSON_BYTES)
        if not raw.strip():
            return {}
        # Only application/json: unlike text/plain or form encodings, browsers cannot send it
        # cross-origin without a CORS preflight (which this server never grants).
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send JSON bodies with Content-Type: application/json")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"Malformed JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
        return payload

    # -- dispatch -----------------------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _check_origin(self) -> None:
        """Block cross-site writes (localhost CSRF): a browser always sends Origin on cross-origin
        POST/DELETE, so any Origin that is not this server's own host:port is rejected."""
        origin = self.headers.get("Origin")
        if origin is None:
            return  # non-browser clients (curl, scripts, tests)
        if origin == "null" or urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            raise ApiError(HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            if method != "GET":
                self._check_origin()
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, f"{method} is not allowed for static assets")
                self._handle_static(path)
                return
            allowed: list[str] = []
            for route_method, pattern, handler_name in _ROUTES:
                match = pattern.match(path)
                if match is None:
                    continue
                if route_method != method:
                    allowed.append(route_method)
                    continue
                getattr(self, handler_name)(match, query)
                return
            if allowed:
                raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, f"{method} not allowed; use {', '.join(sorted(set(allowed)))}")
            raise ApiError(HTTPStatus.NOT_FOUND, f"Unknown API endpoint: {path}")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except RevisionConflict as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "revision": exc.current})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": _err_text(exc)})
        except (ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": _err_text(exc)})

    # -- v1 fixture routes --------------------------------------------------------------
    @route("GET", r"/api/health")
    def api_health(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(
            HTTPStatus.OK,
            {
                "status": "ok",
                "service": "rs-studio-daw",
                "version": SERVICE_VERSION,
                "offline": True,
                "capabilities": list(API_CAPABILITIES),
                "audio_formats": {
                    "wav": True,
                    "mp3": True,  # built-in pure-Python decoder
                    "m4a": system_decoder() is not None,  # needs ffmpeg / afconvert
                    "system_decoder": system_decoder(),
                },
            },
        )

    @route("GET", r"/api/tunings")
    def api_tunings(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(HTTPStatus.OK, {"tunings": list_supported_tunings()})

    @route("GET", r"/api/instruments")
    def api_instruments(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(HTTPStatus.OK, {"instruments": [prof.to_dict() for prof in INSTRUMENT_PROFILES.values()]})

    @route("GET", r"/api/catalog")
    def api_catalog(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        catalog_path = self.fixtures_dir / "catalog.json"
        if catalog_path.is_file():
            self._send_json(HTTPStatus.OK, json.loads(catalog_path.read_text(encoding="utf-8")))
            return
        songs = []
        for spec in FIXTURE_SPECS:
            _, chart = compile_fixture_chart(spec)
            primary = chart.arrangements[0] if chart.arrangements else None
            songs.append(
                {
                    "id": spec.id,
                    "title": spec.title,
                    "artist": spec.artist,
                    "description": spec.description,
                    "bpm": chart.bpm,
                    "time_signature": list(chart.time_signature),
                    "duration_sec": round(chart.duration_sec, 3),
                    "primary_tuning_id": spec.primary_tuning_id,
                    "midi_file": f"{spec.id}.mid",
                    "chart_file": f"{spec.id}.chart.json",
                    "wav_file": f"{spec.id}.wav",
                    "difficulty_tier": primary.difficulty.tier if primary else "Beginner",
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
                }
            )
        self._send_json(HTTPStatus.OK, {"songs": songs})

    @route("GET", r"/api/songs/(?P<song_id>[^/]+)/(?P<resource>[^/]+)")
    def api_song_resource(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        song_id, resource = match["song_id"], match["resource"]
        if any(ch in song_id for ch in ("/", "\\", "..")):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid song identifier")
        if resource not in ("chart", "midi", "wav"):
            raise ApiError(HTTPStatus.NOT_FOUND, f"Unsupported song resource: {resource}")

        suffix = {"chart": ".chart.json", "midi": ".mid", "wav": ".wav"}[resource]
        ctype = {"chart": "application/json; charset=utf-8", "midi": "audio/midi", "wav": "audio/wav"}[resource]
        cached = self.fixtures_dir / f"{song_id}{suffix}"
        if cached.is_file():
            self._send_bytes(HTTPStatus.OK, ctype, cached.read_bytes())
            return
        try:
            spec = get_fixture_spec(song_id)
        except KeyError as exc:
            raise ApiError(HTTPStatus.NOT_FOUND, f"Song not found: {song_id}") from exc
        midi, chart = compile_fixture_chart(spec)
        if resource == "chart":
            self._send_json(HTTPStatus.OK, chart.to_dict())
        elif resource == "midi":
            self._send_bytes(HTTPStatus.OK, ctype, midi.to_bytes())
        else:
            buf = render_midi_to_audio(midi, sample_rate=16000)
            self.fixtures_dir.mkdir(parents=True, exist_ok=True)
            write_wav(buf, cached)
            self._send_bytes(HTTPStatus.OK, ctype, cached.read_bytes())

    # -- timbres & samples --------------------------------------------------------------
    @route("GET", r"/api/timbres")
    def api_list_timbres(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            payload = self.registry.to_dict()
        self._send_json(HTTPStatus.OK, {**payload, "engines": list(TIMBRE_ENGINES), "families": list(TIMBRE_FAMILIES)})

    @route("POST", r"/api/timbres")
    def api_create_timbre(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        overwrite = _query_bool(query, "overwrite")
        with self.store.lock:
            existed = isinstance(body.get("id"), str) and self.registry.has_patch(body["id"])
            patch = self.registry.register_patch(body, overwrite=overwrite)
        self._send_json(HTTPStatus.OK if existed else HTTPStatus.CREATED, {"timbre": patch.to_dict()})

    @route("GET", rf"/api/timbres/(?P<tid>{ID})")
    def api_get_timbre(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            patch = self.registry.get_patch(match["tid"])
        self._send_json(HTTPStatus.OK, {"timbre": patch.to_dict()})

    @route("DELETE", rf"/api/timbres/(?P<tid>{ID})")
    def api_delete_timbre(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        tid = match["tid"]
        with self.store.lock:
            self.registry.get_patch(tid)
            users = self.store.timbre_in_use(tid)
            if users:
                raise ApiError(HTTPStatus.CONFLICT, f"Timbre {tid!r} is used by session(s) {users}")
            self.registry.remove_patch(tid)
        self._send_json(HTTPStatus.OK, {"deleted": tid})

    @route("GET", rf"/api/timbres/(?P<tid>{ID})/preview\.wav")
    def api_preview_timbre(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        pitch = _pitch_param(query.get("pitch", ["60"])[-1], "pitch")
        duration = _query_float(query, "duration", 1.0, 0.05, 10.0)
        velocity = _query_int(query, "velocity", 100, 1, 127)
        sample_rate = _query_int(query, "sample_rate", 22050, 8000, 48000)
        with self.store.lock:
            patch = self.registry.get_patch(match["tid"])
            sample = self.registry.get_sample(patch.sample_id) if patch.sample_id else None
        if patch.engine == "library":
            buf = self.registry.render_preview(patch.id, pitch, duration, velocity / 127.0, sample_rate)
            self._send_bytes(HTTPStatus.OK, "audio/wav", encode_wav_bytes(buf))
            return
        preview = TimbreRegistry(include_builtins=False)  # render outside the lock on a private registry
        if sample is not None:
            preview.add_sample(sample)
        preview.register_patch(patch)
        buf = preview.render_preview(patch.id, pitch, duration, velocity / 127.0, sample_rate)
        self._send_bytes(HTTPStatus.OK, "audio/wav", encode_wav_bytes(buf))

    @route("GET", r"/api/samples")
    def api_list_samples(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            samples = [s.to_dict() for s in self.registry.samples()]
        self._send_json(HTTPStatus.OK, {"samples": samples})

    @route("POST", r"/api/samples")
    def api_upload_sample(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        sample_id = validate_timbre_id(query.get("id", [""])[-1], "sample id")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in SUPPORTED_UPLOAD_TYPES:
            raise ApiError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "Upload the raw audio file (WAV, MP3, or M4A/AAC) with a matching audio/* Content-Type",
            )
        data = self._read_body(MAX_WAV_BYTES)
        if not data:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Empty audio upload")
        root = _pitch_param(query.get("root", ["60"])[-1], "root")
        loop_start = query.get("loop_start", [None])[-1]
        loop_end = query.get("loop_end", [None])[-1]
        if (loop_start is None) != (loop_end is None):
            raise ApiError(HTTPStatus.BAD_REQUEST, "loop_start and loop_end must be given together")
        try:
            loop = (int(loop_start), int(loop_end)) if loop_start is not None and loop_end is not None else (None, None)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "loop_start/loop_end must be frame indices") from exc
        try:
            decoded = decode_audio_bytes(data, SUPPORTED_UPLOAD_TYPES[ctype])
        except CodecUnavailable as exc:
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
        except CodecError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
        wav = data if sniff_format(data) == "wav" else encode_wav_bytes(decoded.to_mono())
        sample = load_wav_sample(
            wav, sample_id, root_pitch=root, name=query.get("name", [sample_id])[-1][:80], loop_start=loop[0], loop_end=loop[1]
        )
        with self.store.lock:
            existed = sample_id in {s.id for s in self.registry.samples()}
            self.registry.add_sample(sample, overwrite=_query_bool(query, "overwrite"))
        self._send_json(HTTPStatus.OK if existed else HTTPStatus.CREATED, {"sample": sample.to_dict()})

    @route("GET", rf"/api/samples/(?P<sid>{ID})")
    def api_get_sample(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            sample = self.registry.get_sample(match["sid"])
        self._send_json(HTTPStatus.OK, {"sample": sample.to_dict()})

    @route("GET", rf"/api/samples/(?P<sid>{ID})/wav")
    def api_get_sample_wav(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            sample = self.registry.get_sample(match["sid"])
        self._send_bytes(HTTPStatus.OK, "audio/wav", sample.to_wav_bytes())

    @route("DELETE", rf"/api/samples/(?P<sid>{ID})")
    def api_delete_sample(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            self.registry.remove_sample(match["sid"])
        self._send_json(HTTPStatus.OK, {"deleted": match["sid"]})

    # -- progression builder (no session) ---------------------------------------------------
    @route("GET", r"/api/progression/presets")
    def api_progression_presets(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(HTTPStatus.OK, {"presets": list_progression_presets()})

    @route("POST", r"/api/progression/preview")
    def api_progression_preview(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        """Parse/expand/generate a progression without touching any session (live builder preview)."""
        spec = self._pick(
            self._json_body(),
            (
                "key", "mode", "progression", "preset", "length", "seed", "cadence", "sevenths",
                "beats_per_chord", "repeat", "time_signature", "tuning",
            ),
        )  # fmt: skip
        tuning = spec.pop("tuning", None)
        if "time_signature" in spec:
            ts = spec["time_signature"]
            if not (isinstance(ts, list) and len(ts) == 2 and all(isinstance(v, int) for v in ts)):
                raise ApiError(HTTPStatus.BAD_REQUEST, "'time_signature' must be [numerator, denominator]")
            spec["time_signature"] = tuple(ts)
        try:
            prog = build_progression(**spec)
            payload: dict[str, Any] = {"progression": prog.to_dict()}
            if tuning is not None:
                string_count = get_tuning(tuning).string_count
                payload["shapes"] = [_shape_string(shape, string_count) for shape in progression_fret_voicings(prog, tuning)]
        except KeyError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, _err_text(exc)) from exc
        self._send_json(HTTPStatus.OK, payload)

    # -- sessions -----------------------------------------------------------------------
    def _mutate(self, sid: str, body: Mapping[str, Any], action: Callable[[LoopSession], dict[str, Any] | None]) -> None:
        expected = body.get("expected_revision")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "'expected_revision' must be an integer")
        with self.store.edit(sid, expected_revision=expected) as session:
            extra = action(session) or {}
            payload = {"session": session.to_dict(), **extra}
        self._send_json(HTTPStatus.OK, payload)

    @staticmethod
    def _pick(body: Mapping[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
        unknown = set(body) - set(allowed) - {"expected_revision"}
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"Unknown field(s): {sorted(unknown)}")
        return {k: v for k, v in body.items() if k in allowed}

    @route("GET", r"/api/library")
    def api_library(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        """Preset catalog summary (the browser loads web/presets/library.js for full zone data)."""
        family = query.get("family", [None])[-1]
        needle = (query.get("q", [""])[-1] or "").strip().lower()
        items = []
        for preset in load_library().presets:
            if family and preset["family"] != family:
                continue
            hay = " ".join([preset["name"], preset["family"], preset.get("instrument", ""), " ".join(preset.get("tags", []))]).lower()
            if needle and needle not in hay:
                continue
            item = {k: preset[k] for k in ("id", "name", "family", "instrument", "category", "tags", "description", "engine")}
            if preset["engine"] == "pattern":
                pat = preset["pattern"]
                item["loop"] = {k: pat.get(k) for k in ("preset", "bpm", "bars", "beats", "root", "swing", "drums")}
            else:
                item["track_family"] = preset.get("track_family")
                item["gm_program"] = preset.get("gm_program")
                if preset.get("song"):
                    item["song"] = preset["song"]
            items.append(item)
        self._send_json(HTTPStatus.OK, {"summary": library_summary(), "presets": items})

    @route("GET", r"/api/demos")
    def api_demos(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(HTTPStatus.OK, {"demos": demo_songs()})

    @route("GET", r"/api/sessions")
    def api_list_sessions(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(HTTPStatus.OK, {"sessions": self.store.list()})

    @route("POST", r"/api/sessions")
    def api_create_session(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        fields = self._pick(self._json_body(), ("title", "bpm", "time_signature", "loop_bars", "ticks_per_beat", "demo"))
        if "demo" in fields:
            if len(fields) > 1:
                raise ApiError(HTTPStatus.BAD_REQUEST, "'demo' cannot be combined with other fields")
            session = self.store.create_from_demo(str(fields["demo"]))
        else:
            session = self.store.create(**fields)
        self._send_json(HTTPStatus.CREATED, {"session": session.to_dict()})

    @route("GET", rf"/api/sessions/(?P<sid>{ID})")
    def api_get_session(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        with self.store.lock:
            payload = self.store.get(match["sid"]).to_dict()
        self._send_json(HTTPStatus.OK, {"session": payload})

    @route("DELETE", rf"/api/sessions/(?P<sid>{ID})")
    def api_delete_session(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self.store.delete(match["sid"])
        self._send_json(HTTPStatus.OK, {"deleted": match["sid"]})

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/settings")
    def api_session_settings(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, ("title", "bpm", "time_signature", "loop_bars"))
        if not fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Provide at least one of title, bpm, time_signature, loop_bars")
        self._mutate(match["sid"], body, lambda s: s.update_settings(**fields))

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/undo")
    def api_session_undo(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        self._mutate(match["sid"], body, lambda s: {"undone": s.undo()})

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/redo")
    def api_session_redo(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        self._mutate(match["sid"], body, lambda s: {"redone": s.redo()})

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks")
    def api_add_track(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, ("name", "timbre", "tuning_id", "gain", "pan", "program"))

        def action(session: LoopSession) -> dict[str, Any]:
            return {"track_id": session.add_track(**fields).id}

        self._mutate(match["sid"], body, action)

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})")
    def api_update_track(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, LoopSession.TRACK_FIELDS)

        def action(session: LoopSession) -> None:
            session.update_track(match["tid"], **fields)

        self._mutate(match["sid"], body, action)

    @route("DELETE", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})")
    def api_remove_track(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._mutate(match["sid"], {}, lambda s: s.remove_track(match["tid"]))

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/record")
    def api_record(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, ("notes", "mode", "units", "quantize", "take_name", "punch_range"))
        if not isinstance(fields.get("notes"), list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "'notes' must be a list")
        if "quantize" in fields and fields["quantize"] is not None and not isinstance(fields["quantize"], dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "'quantize' must be an object like {\"grid\": \"1/16\"}")

        def action(session: LoopSession) -> dict[str, Any]:
            return {"take": session.record(match["tid"], **fields).to_dict()}

        self._mutate(match["sid"], body, action)

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/quantize")
    def api_quantize_track(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        settings = self._pick(body, ("grid", "swing", "strength", "window", "quantize_ends", "resolve_overlaps"))
        self._mutate(match["sid"], body, lambda s: {"report": s.quantize_track(match["tid"], settings).to_dict()})

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/restore-timing")
    def api_restore_timing(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        self._mutate(match["sid"], body, lambda s: {"restored": s.restore_timing(match["tid"])})

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/notes")
    def api_set_notes(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, ("notes", "units"))
        if not isinstance(fields.get("notes"), list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "'notes' must be a list")

        def action(session: LoopSession) -> dict[str, Any]:
            take = session.set_notes(match["tid"], fields["notes"], units=fields.get("units", "ticks"))
            return {"take": take.to_dict() if take is not None else None}

        self._mutate(match["sid"], body, action)

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/loops")
    def api_add_loop(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        fields = self._pick(body, ("loop_id", "transpose", "instrument", "name", "gain", "pan"))
        if not isinstance(fields.get("loop_id"), str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "'loop_id' is required")

        def action(session: LoopSession) -> dict[str, Any]:
            return {"track_id": session.add_loop_track(**fields).id}

        self._mutate(match["sid"], body, action)

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/clear")
    def api_clear_track(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = self._json_body()
        self._mutate(match["sid"], body, lambda s: s.clear_track(match["tid"]))

    @route("DELETE", rf"/api/sessions/(?P<sid>{ID})/tracks/(?P<tid>{ID})/takes/(?P<take>{ID})")
    def api_delete_take(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._mutate(match["sid"], {}, lambda s: s.delete_take(match["tid"], match["take"]))

    @route("POST", rf"/api/sessions/(?P<sid>{ID})/progression")
    def api_session_progression(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        """Generate a chord progression (v2 engine) into new chord + bass tracks of the session."""
        body = self._json_body()
        spec = self._pick(
            body,
            (
                "key", "mode", "progression", "preset", "length", "seed", "cadence", "sevenths",
                "beats_per_chord", "repeat", "pattern", "instrument", "tuning", "swing", "include_bass",
                "chord_timbre", "bass_timbre",
            ),
        )  # fmt: skip
        render_opts = {k: spec.pop(k) for k in ("pattern", "instrument", "tuning", "swing", "include_bass") if k in spec}
        sounds = {idx: spec.pop(key) for idx, key in ((1, "chord_timbre"), (2, "bass_timbre")) if spec.get(key) is not None}
        spec.pop("chord_timbre", None)
        spec.pop("bass_timbre", None)
        instrument = render_opts.get("instrument", "guitar")
        tuning = render_opts.get("tuning", "e_standard")

        def action(session: LoopSession) -> dict[str, Any]:
            try:
                prog = build_progression(time_signature=session.time_signature, **spec)
                midi = progression_to_midi(prog, bpm=session.bpm, ticks_per_beat=session.ticks_per_beat, **render_opts)
            except KeyError as exc:  # e.g. unknown tuning id in the body: a bad request, not a missing URL
                raise ApiError(HTTPStatus.BAD_REQUEST, _err_text(exc)) from exc
            for value in sounds.values():
                if not isinstance(value, str) or not session.registry.has_patch(value):
                    raise ApiError(HTTPStatus.BAD_REQUEST, f"Unknown timbre {value!r}")
            tunings = {}
            if instrument == "guitar" and session.registry.get_patch(sounds.get(1, "plucked_clean")).family == "guitar":
                tunings[1] = tuning
            created = session.import_midi(midi, timbres=sounds, tuning_ids=tunings, take_name="Progression")
            return {"track_ids": [t.id for t in created], "progression": prog.to_dict()}

        self._mutate(match["sid"], body, action)

    # -- exports ------------------------------------------------------------------------
    def _export_snapshot(self, sid: str) -> LoopSession:
        with self.store.lock:
            return self.store.get(sid).clone()  # render outside the lock

    @route("GET", rf"/api/sessions/(?P<sid>{ID})/export\.mid")
    def api_export_midi(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        session = self._export_snapshot(match["sid"])
        midi = session.to_midi(loops=_query_int(query, "loops", 1, 1, 64), include_muted=_query_bool(query, "include_muted"))
        self._send_download("audio/midi", midi.to_bytes(), f"{session.id}.mid")

    @route("GET", rf"/api/sessions/(?P<sid>{ID})/export\.wav")
    def api_export_wav(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        session = self._export_snapshot(match["sid"])
        include_muted = _query_bool(query, "include_muted")
        info: dict[str, Any] = {}
        buf = session.render_audio(
            loops=_query_int(query, "loops", 1, 1, 16),
            sample_rate=_query_int(query, "sample_rate", 22050, 8000, 48000),
            include_muted=include_muted,
            render_info=info,
        )
        headers = {"Content-Disposition": f'attachment; filename="{session.id}.wav"'}
        headers["X-RSDaw-Render"] = render_note(info)
        self._send_bytes(HTTPStatus.OK, "audio/wav", encode_wav_bytes(buf), headers)

    @route("GET", rf"/api/sessions/(?P<sid>{ID})/export\.chart\.json")
    def api_export_chart(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        session = self._export_snapshot(match["sid"])
        chart = session.to_chart(loops=_query_int(query, "loops", 1, 1, 64), include_muted=_query_bool(query, "include_muted"))
        self._send_json(HTTPStatus.OK, chart.to_dict())

    # -- static assets ------------------------------------------------------------------
    def _handle_static(self, route_path: str) -> None:
        rel = "index.html" if route_path in ("", "/") else route_path.lstrip("/")
        root = self.web_dir.resolve()
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root):
            raise ApiError(HTTPStatus.FORBIDDEN, "Path traversal denied")
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, f"Asset not found: {route_path}")

        ext = candidate.suffix.lower()
        mime = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        self._send_bytes(HTTPStatus.OK, mime, candidate.read_bytes())


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    web_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer without immediately blocking.

    ``data_dir`` (default ``<project>/studio_data``) holds ``sessions/``, ``timbres/``, and
    ``samples/``; directories are created lazily on first write.
    """
    root = default_project_root()
    resolved_web = Path(web_dir) if web_dir is not None else root / "web"
    resolved_fixtures = Path(fixtures_dir) if fixtures_dir is not None else root / "fixtures"
    resolved_data = Path(data_dir) if data_dir is not None else root / "studio_data"

    registry = TimbreRegistry(storage_dir=resolved_data)
    store = SessionStore(storage_dir=resolved_data / "sessions", registry=registry)

    class BoundHandler(StudioRequestHandler):
        pass

    BoundHandler.web_dir = resolved_web
    BoundHandler.fixtures_dir = resolved_fixtures
    BoundHandler.registry = registry
    BoundHandler.store = store
    server = ThreadingHTTPServer((host, port), BoundHandler)
    server.daemon_threads = True
    return server


def serve_forever(
    host: str = "127.0.0.1",
    port: int = 8765,
    web_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> None:
    """Start the local offline preview server until interrupted."""
    server = create_server(host=host, port=port, web_dir=web_dir, fixtures_dir=fixtures_dir, data_dir=data_dir)
    actual_port = server.server_address[1]
    print(f"RS Studio DAW offline preview server listening on {local_url(host, actual_port)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
