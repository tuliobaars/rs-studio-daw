"""Offline browser suite (Playwright): the whole app against a local ``create_server`` instance.

Every page runs with
* a **network guard** — any request that is not to the local server (or a data:/blob:/file: URL)
  is aborted and fails the test, so the app is proven to work fully offline;
* a **mocked Web MIDI** keyboard (``navigator.requestMIDIAccess`` replaced by an init script;
  tests play it with ``window.__mockMidi.noteOn/noteOff/cc/plug/unplug``).

Covered: demo landing, library, loop recording + overdub from the computer keyboard and from
MIDI (sustain pedal, hot-plug, Capture), mute/solo, swing quantize whose live preview equals the
server result and keeps the raw (played) timing for "Restore timing", piano-roll edit + undo,
chord progression writing/generation, track sound controls, the mixer, custom sound import
(WAV/MP3/M4A: pitch detection, loop, save/edit/delete, JSON export/import) changing live playback
and both WAV exports, the 3D highway, the Jam room (tempo + dynamics following, save to Studio),
demo songs, revision conflicts, and standalone file:// mode.

Runs on Chromium, and on Firefox/WebKit when those Playwright browsers are installed (skipped
otherwise: ``python3 -m playwright install firefox webkit``).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import threading
from typing import Any, Iterator
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import wave

import pytest

from rs_daw.server import create_server

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent
BROWSERS = ["chromium", "firefox", "webkit"]

MOCK_MIDI = """
(() => {
  const inputs = new Map();
  const access = { inputs: inputs, outputs: new Map(), sysexEnabled: false, onstatechange: null };
  const port = (id, name) => ({ id: id, name: name, manufacturer: "RS Test", type: "input", state: "connected", connection: "open", onmidimessage: null });
  inputs.set("mock-1", port("mock-1", "Mock Keys"));
  const mock = {
    requests: 0,
    send(bytes, id) {
      const input = inputs.get(id || "mock-1");
      if (input && input.onmidimessage) {
        input.onmidimessage({ data: new Uint8Array(bytes), timeStamp: performance.now() });
      }
    },
    noteOn(pitch, velocity, id) { mock.send([0x90, pitch, velocity === undefined ? 100 : velocity], id); },
    noteOff(pitch, id) { mock.send([0x80, pitch, 0], id); },
    cc(controller, value, id) { mock.send([0xb0, controller, value], id); },
    plug(id, name) { const p = port(id, name); inputs.set(id, p); if (access.onstatechange) access.onstatechange({ port: p }); },
    unplug(id) { const p = inputs.get(id); inputs.delete(id); if (p) { p.state = "disconnected"; } if (access.onstatechange) access.onstatechange({ port: p }); },
  };
  window.__mockMidi = mock;
  Object.defineProperty(navigator, "requestMIDIAccess", {
    configurable: true,
    value: () => { mock.requests += 1; return Promise.resolve(access); },
  });
})();
"""


# -- fixtures ------------------------------------------------------------------------------------
@pytest.fixture(scope="module", params=BROWSERS)
def browser(request: pytest.FixtureRequest) -> Iterator[Any]:
    name = request.param
    with sync_api.sync_playwright() as pw:
        launcher = getattr(pw, name)
        kwargs: dict[str, Any] = {}
        if name == "chromium":
            kwargs["args"] = ["--autoplay-policy=no-user-gesture-required"]
        elif name == "firefox":
            kwargs["firefox_user_prefs"] = {"media.autoplay.default": 0, "media.autoplay.blocking_policy": 0}
        try:
            instance = launcher.launch(**kwargs)
        except Exception as exc:  # browser not downloaded
            pytest.skip(f"{name} is not available for Playwright ({str(exc).splitlines()[0]})")
        instance.engine = name  # type: ignore[attr-defined]
        yield instance
        instance.close()


@pytest.fixture
def server_url(tmp_path: Path) -> Iterator[str]:
    server = create_server(host="127.0.0.1", port=0, web_dir=ROOT / "web", fixtures_dir=ROOT / "fixtures", data_dir=tmp_path / "data")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class App:
    """A page on the app with the network guard, the MIDI mock and error collection."""

    def __init__(self, browser: Any, base_url: str | None, viewport: tuple[int, int] = (1440, 900)) -> None:
        self.engine = browser.engine
        self.base = base_url
        self.context = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]}, accept_downloads=True)
        self.context.add_init_script(MOCK_MIDI)
        self.blocked: list[str] = []
        self.problems: list[str] = []
        self.context.route("**/*", self._guard)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda err: self.problems.append(f"pageerror: {err}"))
        self.page.on("console", self._console)

    def _guard(self, route: Any) -> None:
        url = urlparse(route.request.url)
        if url.scheme in ("data", "blob", "file", "about") or url.hostname in ("127.0.0.1", "localhost"):
            route.continue_()
        else:
            self.blocked.append(route.request.url)
            route.abort()

    def _console(self, msg: Any) -> None:
        text = msg.text
        # Expected API rejections (validation tests) surface as failed-resource console errors.
        if msg.type == "error" and not re.search(r"status of 4\d\d|\b4\d\d \(", text):
            self.problems.append(text)

    # helpers
    def goto(self, path: str = "") -> None:
        self.page.goto((self.base or "") + path)

    def js(self, expr: str, arg: Any = None) -> Any:
        return self.page.evaluate(expr, arg) if arg is not None else self.page.evaluate(expr)

    def session(self) -> dict:
        return self.js("RSDaw.app.store.getState().studio.session")

    def wait_revision(self, revision: int, timeout: int = 15000) -> dict:
        self.page.wait_for_function(
            "rev => { const s = RSDaw.app.store.getState().studio; return s.session && s.session.revision >= rev && !s.busy; }",
            arg=revision,
            timeout=timeout,
        )
        return self.session()

    def wait_idle(self, timeout: int = 15000) -> dict:
        self.page.wait_for_function("!RSDaw.app.store.getState().studio.busy", timeout=timeout)
        self.page.wait_for_timeout(50)
        self.page.wait_for_function("!RSDaw.app.store.getState().studio.busy", timeout=timeout)
        return self.session()

    def api(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = Request(self.base + path.lstrip("/"), data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
        with urlopen(req, timeout=120) as resp:
            raw = resp.read()
            return raw if not resp.headers.get("Content-Type", "").startswith("application/json") else json.loads(raw)

    def close(self) -> None:
        self.context.close()

    def assert_clean(self) -> None:
        assert self.blocked == [], f"requests left the machine: {self.blocked}"
        assert self.problems == [], self.problems


@pytest.fixture
def app(browser: Any, server_url: str) -> Iterator[App]:
    a = App(browser, server_url)
    a.goto()
    a.wait_revision(3, timeout=30000)  # lands on the Studio with the first-run demo song
    yield a
    a.assert_clean()
    a.close()


def wav_bytes(freq: float, seconds: float, rate: int = 44100, harmonics: int = 5) -> bytes:
    n = int(seconds * rate)
    frames = []
    for i in range(n):
        t = i / rate
        env = min(1.0, t / 0.01) * (0.6 + 0.4 * math.exp(-t * 5))
        v = sum(math.sin(2 * math.pi * freq * k * t) / k for k in range(1, harmonics + 1)) * 0.35 * env
        frames.append(int(max(-1.0, min(1.0, v)) * 32767))
    import io

    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n}h", *frames))
    return bio.getvalue()


def rms(values: list[float]) -> float:
    return math.sqrt(sum(v * v for v in values) / max(1, len(values)))


def wav_samples(data: bytes) -> list[int]:
    import io

    with wave.open(io.BytesIO(data)) as w:
        raw = w.readframes(w.getnframes())
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


# -- Studio: recording, MIDI, groove, editing, chords, mixer, export -----------------------------------
def test_studio_recording_midi_groove_chords_mixer_and_export(app: App) -> None:
    page = app.page
    s = app.session()
    assert app.js("RSDaw.app.store.getState().route") == "studio"
    assert [(t["name"], t["timbre"]) for t in s["tracks"]] == [("Drums", "funk-kit"), ("Slap Bass", "slap-bass"), ("Funk Guitar", "funk-guitar")]
    assert not page.is_visible("[data-ref=offline]")

    page.select_option("[data-ref=loopBars]", "1")
    s = app.wait_revision(4)
    assert s["loop_bars"] == 1

    # Library: find an instrument and add it as a new (selected) track.
    page.fill(".lib-search", "electric piano")
    page.click(".lib-row[data-id=electric-piano] [data-act=add]")
    s = app.wait_revision(5)
    assert (s["tracks"][3]["timbre"], s["tracks"][3]["program"]) == ("electric-piano", 4)
    page.wait_for_function("RSDaw.app.store.getState().studio.selectedTrackId === 'trk_4'")

    # Record from the computer keyboard across one loop wrap: one take per pass.
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.keyboard.press("r")
    page.wait_for_function("RSDaw.app.store.getState().studio.isRecording", timeout=20000)
    for key in ("a", "d", "g", "k"):
        page.keyboard.down(key)
        page.wait_for_timeout(120)
        page.keyboard.up(key)
        page.wait_for_timeout(120)
    page.wait_for_function("RSDaw.app.studio.clock.pass() >= 1", timeout=8000)
    page.keyboard.down("j")
    page.wait_for_timeout(100)
    page.keyboard.up("j")
    page.keyboard.press("r")
    page.keyboard.press("Space")
    s = app.wait_revision(7)
    epiano = s["tracks"][3]
    assert [(k["mode"], k["note_count"]) for k in epiano["takes"]] == [("overdub", 4), ("overdub", 1)]
    assert sorted(n["pitch"] for n in epiano["notes"]) == [60, 64, 67, 71, 72]

    # MIDI keyboard: enable (mock), overdub a take with the sustain pedal, hot-plug a second device.
    page.click("[data-action=midi]")
    page.wait_for_function("document.querySelector('[data-action=midi]').textContent === 'MIDI: 1 in'")
    assert app.js("window.__mockMidi.requests") == 1
    page.keyboard.press("r")
    page.wait_for_function("RSDaw.app.store.getState().studio.isRecording", timeout=20000)
    app.js("window.__mockMidi.noteOn(48, 110)")
    page.wait_for_timeout(150)
    app.js("window.__mockMidi.noteOff(48)")
    app.js("window.__mockMidi.cc(64, 127)")  # pedal down: the next note rings past its key release
    app.js("window.__mockMidi.noteOn(55, 90)")
    page.wait_for_timeout(100)
    app.js("window.__mockMidi.noteOff(55)")
    assert app.js("RSDaw.app.studio._voices.has(55)"), "held by the sustain pedal"
    page.wait_for_timeout(400)
    app.js("window.__mockMidi.cc(64, 0)")
    assert not app.js("RSDaw.app.studio._voices.has(55)")
    page.keyboard.press("r")
    page.keyboard.press("Space")
    s = app.wait_idle()
    midi_take = s["tracks"][3]["takes"][-1]
    assert midi_take["note_count"] == 2
    by_pitch = {n["pitch"]: n for n in s["tracks"][3]["notes"] if n["take_id"] == midi_take["id"]}
    assert set(by_pitch) == {48, 55} and by_pitch[48]["velocity"] == 110
    assert by_pitch[55]["duration_ticks"] > by_pitch[48]["duration_ticks"], "the pedal lengthened the sustained note"
    app.js("window.__mockMidi.plug('mock-2', 'Mock Pads')")
    page.wait_for_function("document.querySelector('[data-action=midi]').textContent === 'MIDI: 2 in'")
    app.js("window.__mockMidi.unplug('mock-2')")
    page.wait_for_function("document.querySelector('[data-action=midi]').textContent === 'MIDI: 1 in'")

    # Capture: play along without recording, then keep it as a take.
    page.click("[data-action=play]")
    page.wait_for_function("RSDaw.app.studio.clock.running", timeout=20000)
    for pitch in (62, 65):
        app.js(f"window.__mockMidi.noteOn({pitch}, 80)")
        page.wait_for_timeout(120)
        app.js(f"window.__mockMidi.noteOff({pitch})")
    page.click("[data-action=capture]")
    s = app.wait_idle()
    page.click("[data-action=play]")
    assert s["tracks"][3]["takes"][-1]["name"] == "Capture" and s["tracks"][3]["takes"][-1]["note_count"] == 2
    page.click("[data-action=midi]")  # disconnect
    page.wait_for_function("document.querySelector('[data-action=midi]').textContent === 'MIDI: off'")

    rev = s["revision"]
    page.click("[data-track-id=trk_3] [data-track-action=mute]")
    page.click("[data-track-id=trk_4] [data-track-action=solo]")
    s = app.wait_revision(rev + 2)
    assert [(t["mute"], t["solo"]) for t in s["tracks"]] == [(False, False), (False, False), (True, False), (False, True)]

    # Swing quantize: the live preview equals what the server stores after Apply, and the played
    # (raw) timing survives so "Restore timing" brings it back.
    played = [(n["pitch"], n["start_tick"]) for n in s["tracks"][3]["notes"]]
    assert all(n["raw_start_tick"] == n["start_tick"] for n in s["tracks"][3]["notes"])
    page.select_option("[data-ref=grooveGrid]", "1/8")
    page.evaluate("() => { const r = document.querySelector('[data-ref=swing]'); r.value = 66; r.dispatchEvent(new Event('input', {bubbles: true})); }")
    assert page.is_visible("[data-ref=previewBadge]")
    preview = app.js("RSDaw.app.studio.preview.get('trk_4')")
    assert [n["start_tick"] for n in preview] != [n["start_tick"] for n in s["tracks"][3]["notes"]]
    page.click("[data-action=groove-apply]")
    s = app.wait_revision(s["revision"] + 1)
    quantized = s["tracks"][3]
    assert quantized["notes"] == preview
    assert quantized["quantized_count"] > 0
    assert sorted((n["pitch"], n["raw_start_tick"]) for n in quantized["notes"]) == sorted(played)
    assert {n["start_tick"] % 480 for n in quantized["notes"]} <= {0, 317}, "on the 66 %-swung eighth grid (0 or 316.8 ticks per beat)"
    assert not page.is_disabled("[data-action=restore-timing]")
    page.click("[data-action=restore-timing]")
    s = app.wait_revision(s["revision"] + 1)
    assert sorted((n["pitch"], n["start_tick"]) for n in s["tracks"][3]["notes"]) == sorted(played)
    assert s["tracks"][3]["quantized_count"] == 0 and s["history"]["undo_label"] == "Restore timing"
    page.wait_for_function("document.querySelector('[data-action=restore-timing]').disabled")
    page.keyboard.press("Control+z")  # back to the quantized version
    s = app.wait_revision(s["revision"] + 1)
    assert s["tracks"][3]["notes"] == quantized["notes"]

    # Piano roll: click to add a note, then undo.
    count = s["tracks"][3]["note_count"]
    box = page.locator("[data-ref=rollOverlay]").bounding_box()
    page.mouse.click(box["x"] + box["width"] * 0.95, box["y"] + 12)
    s = app.wait_revision(s["revision"] + 1)
    assert s["tracks"][3]["note_count"] == count + 1 and s["history"]["undo_label"] == "Edit notes"
    edited = [n for n in s["tracks"][3]["notes"] if n["take_id"] not in {k["id"] for k in quantized["takes"]}]
    assert edited and all(n["raw_start_tick"] == n["start_tick"] for n in edited), "a drawn note's raw timing is where it was drawn"
    untouched = [n for n in s["tracks"][3]["notes"] if n not in edited]
    assert sorted((n["pitch"], n["raw_start_tick"]) for n in untouched) == sorted(played), "editing keeps other notes' raw timing"
    page.keyboard.press("Control+z")
    s = app.wait_revision(s["revision"] + 1)
    assert s["tracks"][3]["note_count"] == count

    # Chord builder: write a progression, then generate one, on library instruments.
    page.click(".lib-tab[data-tab=chords]")
    page.click("[data-source=write]")
    page.fill("[data-field=text]", "ii7-V7-Imaj7-vi7")
    page.wait_for_function("(document.querySelector('.chip-symbol') || {}).textContent === 'Dm7'")
    assert page.locator(".chip-symbol").all_inner_texts() == ["Dm7", "G7", "Cmaj7", "Am7"]
    page.click("[data-action=insert]")
    s = app.wait_revision(s["revision"] + 1)
    assert [t["timbre"] for t in s["tracks"][4:]] == ["clean-guitar", "finger-bass"]
    page.click("[data-source=generate]")
    page.select_option("[data-field=length]", "8")
    page.wait_for_function("document.querySelectorAll('.chip-symbol').length === 8")
    chips = page.locator(".chip-symbol").all_inner_texts()
    expected = app.api("POST", "api/progression/preview", app.js("RSDaw.app.studio.builder.previewSpec()"))
    assert chips == [c["symbol"] for c in expected["progression"]["chords"]], "the generator is deterministic (same seed, same chords)"
    page.click("[data-action=reroll]")
    page.wait_for_function("chips => Array.from(document.querySelectorAll('.chip-symbol')).map(e => e.textContent).join() !== chips.join()", arg=chips)
    page.click("[data-action=insert]")
    s = app.wait_revision(s["revision"] + 1)
    assert len(s["tracks"]) == 8

    # Track sound: edit the electric piano's filter + reverb in the inspector (saved with the session).
    page.click(".dock-tabs [data-dock=track]")
    app.js("RSDaw.app.studio.selectTrack('trk_4')")
    page.wait_for_selector(".snd-row input[data-sound=cutoff]")
    page.evaluate("() => { const r = document.querySelector('input[data-sound=cutoff]'); r.value = 400; r.dispatchEvent(new Event('input', {bubbles: true})); r.dispatchEvent(new Event('change', {bubbles: true})); }")
    s = app.wait_revision(s["revision"] + 1)
    cutoff = s["tracks"][3]["sound"]["cutoff"]
    assert 200 < cutoff < 500
    page.evaluate("() => { const r = document.querySelector('input[data-sound=reverb]'); r.value = 800; r.dispatchEvent(new Event('input', {bubbles: true})); r.dispatchEvent(new Event('change', {bubbles: true})); }")
    s = app.wait_revision(s["revision"] + 1)
    assert s["tracks"][3]["sound"] == {"cutoff": cutoff, "reverb": 0.8}
    assert app.js("RSDaw.app.synth._buses.get('trk_4').fx.reverb") == pytest.approx(0.8)
    assert page.locator(".snd-row.changed").count() == 2

    # Mixer: a fader move is live, and committed on release.
    page.click(".dock-tabs [data-dock=mixer]")
    assert page.locator(".strip[data-track]").count() == 8
    page.evaluate("() => { const f = document.querySelector('.strip[data-track=trk_1] .fader'); f.value = 0.4; f.dispatchEvent(new Event('input', {bubbles: true})); f.dispatchEvent(new Event('change', {bubbles: true})); }")
    s = app.wait_revision(s["revision"] + 1)
    assert s["tracks"][0]["gain"] == pytest.approx(0.4)

    # Client-side mixdown with the real samples: exact loop length, audible.
    with page.expect_download(timeout=90000) as download:
        page.click("[data-ref=exportMenu] summary")
        page.click("[data-action=export-wav][data-loops='1']")
    data = Path(download.value.path()).read_bytes()
    frames = (len(data) - 44) // 4
    assert data[:4] == b"RIFF" and frames == round(s["loop_seconds"] * 44100)
    assert app.js("RSDaw.app.studio.lastExport.peak") > 0.02

    # Resizable panes persist across reloads.
    handle = page.locator("[data-ref=splitBrowser]").bounding_box()
    page.mouse.move(handle["x"] + 4, handle["y"] + 200)
    page.mouse.down()
    page.mouse.move(handle["x"] + 104, handle["y"] + 200, steps=5)
    page.mouse.up()
    assert page.locator("[data-ref=browser]").bounding_box()["width"] == pytest.approx(400, abs=2)
    page.reload()
    page.wait_for_function("RSDaw.app.store.getState().studio.session")
    assert page.locator("[data-ref=browser]").bounding_box()["width"] == pytest.approx(400, abs=2)

    # Frame governor: forced 30 fps draws ~30 frames per second while audio keeps running.
    app.js("RSDaw.app.store.setState({frameRateMode: '30'})")
    page.click("[data-action=play]")
    page.wait_for_function("RSDaw.app.studio.clock.running", timeout=20000)
    page.wait_for_timeout(2300)
    stats = app.js("RSDaw.app.governor.stats()")
    page.click("[data-action=play]")
    assert stats["targetFps"] == 30 and 20 <= stats["fps"] <= 31
    assert app.js("localStorage.getItem('rsdaw.frameRateMode')") == "30"


# -- custom sounds --------------------------------------------------------------------------------
def _render_client_export(app: App) -> dict:
    return app.js(
        """async () => {
          const st = RSDaw.app.studio;
          await st._customSamplesReady(st.session);
          const r = await RSDaw.StudioExporter.renderSessionWav(st.session, {patches: st.patches, sampler: st.sampler, samplesFrom: st.synth, loops: 1, sampleRate: 22050});
          const bytes = new Uint8Array(r.wav);
          let bin = ''; for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
          return {peak: r.peak, wav: btoa(bin)};
        }"""
    )


def test_custom_sound_import_edit_export_and_delete(app: App, tmp_path: Path) -> None:
    page = app.page
    # A fresh one-track session so the custom sound is the only thing playing.
    sid = app.api("POST", "api/sessions", {"title": "Custom", "bpm": 120, "loop_bars": 1})["session"]["id"]
    tid = app.api("POST", f"api/sessions/{sid}/tracks", {"timbre": "epiano", "name": "Lead"})["track_id"]
    app.api("POST", f"api/sessions/{sid}/tracks/{tid}/record", {"notes": [[57, 0, 1, 100], [64, 1, 1, 100], [69, 2, 1.5, 100]]})
    app.js(f"RSDaw.app.studio.loadSession('{sid}')")
    page.wait_for_function(f"RSDaw.app.store.getState().studio.session.id === '{sid}'")
    before_client = _render_client_export(app)
    before_server = app.api("GET", f"api/sessions/{sid}/export.wav?sample_rate=22050")

    # Import a WAV: decoded in the browser, pitch detected (A3), loop found, previewed, saved.
    wav = tmp_path / "Warm Tone.wav"
    wav.write_bytes(wav_bytes(220.0, 1.5))
    page.click("[data-global=import]")
    page.wait_for_selector(".te-overlay:not([hidden])")
    page.set_input_files("[data-te=file]", str(wav))
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.mono !== null", timeout=15000)
    st = app.js("(() => { const s = RSDaw.app.studio.timbreEditor.state; return {root: s.root, detected: s.detected, id: s.id, name: s.name}; })()")
    assert st["root"] == 57 and st["detected"]["midi"] == 57 and abs(st["detected"]["cents"]) <= 3
    assert (st["id"], st["name"]) == ("warm-tone", "Warm Tone")
    assert "A3" in page.inner_text("[data-te=detectInfo]")
    page.click("[data-te-act=auto-loop]")
    loop = app.js("RSDaw.app.studio.timbreEditor.state.loop")
    assert app.js("RSDaw.app.studio.timbreEditor.state.loopOn") and 0 < loop[0] < loop[1]
    page.evaluate("() => { const r = document.querySelector('[data-te=cutoff]'); r.value = 700; r.dispatchEvent(new Event('change', {bubbles: true})); }")
    # live preview through the synth (held voice on the preview keyboard)
    page.dispatch_event(".te-key[data-pitch='57']", "pointerdown")
    assert app.js("RSDaw.app.studio.timbreEditor._voices.size") == 1
    page.dispatch_event(".te-key[data-pitch='57']", "pointerup")
    assert app.js("RSDaw.app.studio.timbreEditor._voices.size") == 0
    # the computer keys (and a MIDI keyboard) audition the sound while the editor is open
    app.js("document.activeElement && document.activeElement.blur()")
    page.keyboard.down("a")
    assert app.js("RSDaw.app.studio.timbreEditor._voices.size") == 1 and not app.js("RSDaw.app.studio.clock.running")
    page.keyboard.up("a")
    app.js("window.__mockMidi && RSDaw.app.midi.enable()")
    page.wait_for_function("RSDaw.app.midi.state === 'on'")
    app.js("window.__mockMidi.noteOn(60, 100)")
    assert app.js("RSDaw.app.studio.timbreEditor._voices.has(60)")
    app.js("window.__mockMidi.noteOff(60)")
    assert app.js("RSDaw.app.studio.timbreEditor._voices.size") == 0
    page.click("[data-te-act=save]")
    page.wait_for_function("RSDaw.app.studio.patches.has('warm-tone')", timeout=15000)
    patch = app.api("GET", "api/timbres/warm-tone")["timbre"]
    assert (patch["engine"], patch["sample_id"], patch["source"]) == ("sample", "warm-tone", "custom")
    assert patch["cutoff_hz"] == round(40 * 500 ** 0.7)  # slider 700 on the 40 Hz..20 kHz log scale
    sample = app.api("GET", "api/samples/warm-tone")["sample"]
    assert sample["root_pitch"] == 57 and sample["loop_start"] == loop[0] and sample["loop_end"] == loop[1]
    assert sample["frame_count"] == int(1.5 * 44100)
    page.click("[data-te-act=close]")

    # It is listed under "Custom"; put it on the track.
    page.click(".lib-tab[data-tab=instruments]")
    page.click(".lib-chip[data-chip=Custom]")
    page.wait_for_selector(".lib-row.custom[data-id=warm-tone]")
    rev = app.session()["revision"]
    page.click(".lib-row[data-id=warm-tone] [data-act=use]")
    s = app.wait_revision(rev + 1)
    assert s["tracks"][0]["timbre"] == "warm-tone"

    # Live playback uses it, and both exports change.
    voice = app.js("!!RSDaw.app.studio.synth.playPatch(RSDaw.app.studio.patches.get('warm-tone'), 60, 0.3, 100, {bus: 'trk_1', hold: true})")
    assert voice, "a held voice on the custom sample"
    after_client = _render_client_export(app)
    assert after_client["wav"] != before_client["wav"] and after_client["peak"] > 0.02
    with urlopen(Request(app.base + f"api/sessions/{sid}/export.wav?sample_rate=22050"), timeout=120) as resp:
        assert resp.headers["X-RSDaw-Render"] == "exact"
        after_server = resp.read()
    assert after_server != before_server
    server_pcm = wav_samples(after_server)
    assert rms([v / 32767 for v in server_pcm[::2]]) > 0.01

    # Edit: change the gain; the server patch is overwritten and renders differently.
    page.click(".lib-row[data-id=warm-tone] [data-act=edit]")
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.mode === 'edit' && RSDaw.app.studio.timbreEditor.state.mono !== null", timeout=15000)
    assert page.is_disabled("[data-te=id]")
    page.evaluate("() => { const r = document.querySelector('[data-te=gain]'); r.value = 40; r.dispatchEvent(new Event('change', {bubbles: true})); }")
    page.click("[data-te-act=save]")
    page.wait_for_function("RSDaw.app.studio.patches.get('warm-tone').gain === 0.4", timeout=15000)
    quieter = app.api("GET", f"api/sessions/{sid}/export.wav?sample_rate=22050")
    assert rms([v / 32767 for v in wav_samples(quieter)[::2]]) < rms([v / 32767 for v in server_pcm[::2]]) * 0.7

    # JSON export -> import as a new sound (sample embedded) -> save.
    bundle = app.js("RSDaw.app.studio.timbreEditor.exportJson()")
    assert bundle["format"] == "rs-daw-timbre/1" and bundle["patch"]["id"] == "warm-tone" and len(bundle["sample"]["wav_base64"]) > 1000
    page.click("[data-te-act=close]")
    page.click("[data-global=import]")
    bundle["patch"]["id"] = "warm-tone-copy"
    bundle["patch"]["name"] = "Warm Tone Copy"
    app.js("b => RSDaw.app.studio.timbreEditor.applyJson(b)", bundle)
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.id === 'warm-tone-copy' && RSDaw.app.studio.timbreEditor.state.mono !== null")
    assert app.js("RSDaw.app.studio.timbreEditor.state.root") == 57
    page.click("[data-te-act=save]")
    page.wait_for_function("RSDaw.app.studio.patches.has('warm-tone-copy')", timeout=15000)
    assert app.api("GET", "api/samples/warm-tone-copy")["sample"]["loop_start"] == loop[0]
    page.click("[data-te-act=close]")

    # Delete: refused while a session uses the sound, allowed for the unused copy.
    page.click(".lib-row[data-id=warm-tone] [data-act=edit]")
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.mode === 'edit'")
    page.once("dialog", lambda d: d.accept())
    page.click("[data-te-act=delete]")
    page.wait_for_function("document.querySelector('[data-te=status]').textContent.indexOf('Delete failed') >= 0")
    assert "used by" in page.inner_text("[data-te=status]")
    page.click("[data-te-act=close]")
    page.click(".lib-row[data-id=warm-tone-copy] [data-act=edit]")
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.id === 'warm-tone-copy' && RSDaw.app.studio.timbreEditor.state.mode === 'edit'")
    page.once("dialog", lambda d: d.accept())
    page.click("[data-te-act=delete]")
    page.wait_for_function("!RSDaw.app.studio.patches.has('warm-tone-copy')", timeout=15000)
    assert page.locator(".lib-row[data-id=warm-tone-copy]").count() == 0


def test_custom_sound_import_from_mp3_and_m4a(app: App, tmp_path: Path) -> None:
    page = app.page
    from tests.test_codecs import pack_mp3

    mp3 = tmp_path / "bassoon.mp3"
    mp3.write_bytes(pack_mp3("bassoon", 0))  # a library sample: MPEG-2 Layer III, 24 kHz
    page.click("[data-global=import]")
    page.set_input_files("[data-te=file]", str(mp3))
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.mono !== null", timeout=20000)
    st = app.js("(() => { const s = RSDaw.app.studio.timbreEditor.state; return {n: s.mono.length, rate: s.sampleRate, detected: s.detected}; })()")
    assert st["n"] > 20000 and st["detected"] is not None
    # "bassoon" is already a library instrument: the editor refuses to shadow it...
    page.click("[data-te-act=save]")
    page.wait_for_function("document.querySelector('[data-te=status]').textContent.indexOf('already exists') >= 0")
    # ...so pick another ID.
    page.fill("[data-te=id]", "my-bassoon")
    page.click("[data-te-act=save]")
    page.wait_for_function("RSDaw.app.studio.patches.has('my-bassoon')", timeout=15000)
    assert app.api("GET", "api/samples/my-bassoon")["sample"]["root_pitch"] == st["detected"]["midi"]
    page.click("[data-te-act=close]")

    if shutil.which("ffmpeg") is None:
        return
    m4a = tmp_path / "tone.m4a"
    proc = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=330:d=1.2", "-c:a", "aac", "-b:a", "96k", str(m4a)], capture_output=True)
    if proc.returncode != 0:
        return
    page.click("[data-global=import]")
    page.set_input_files("[data-te=file]", str(m4a))
    page.wait_for_function("RSDaw.app.studio.timbreEditor.state.mono !== null", timeout=30000)
    assert app.js("RSDaw.app.studio.timbreEditor.state.detected.midi") == 64  # E4 = 329.6 Hz
    page.click("[data-te-act=save]")
    page.wait_for_function("RSDaw.app.studio.patches.has('tone')", timeout=15000)
    # if the browser could not decode AAC, the server decoded it: its temporary upload is cleaned up
    page.wait_for_timeout(300)
    ids = [s["id"] for s in app.api("GET", "api/samples")["samples"]]
    assert "tone" in ids and not [i for i in ids if i.startswith("import-")]


# -- server renderer == browser sampler ----------------------------------------------------------------
PARITY_CASES = [
    ("slap-bass", 40, 0.5, 100, None),
    ("electric-piano", 60, 0.4, 90, None),
    ("warm-pad", 57, 1.0, 100, {"cutoff": 1200, "resonance": 0.4}),
    ("80s-kit", 38, 0.2, 110, None),
    ("distortion-guitar", 52, 0.5, 100, {"drive": 0.5, "attack": 0.05}),
]


def test_server_sampler_renders_like_the_browser_sampler(app: App) -> None:
    """rs_daw.sampler (pure Python, own MP3 decoder) vs LibrarySampler in an OfflineAudioContext."""
    from rs_daw.library import load_library
    from rs_daw.sampler import SamplePackStore, render_library_note

    store = SamplePackStore()
    for pid, pitch, dur, vel, overrides in PARITY_CASES:
        browser = app.js(
            """async ([pid, pitch, dur, vel, ov]) => {
              const sampler = RSDaw.app.studio.sampler;
              const ctx = new OfflineAudioContext(1, 44100 * 3, 44100);
              await sampler.load(ctx, pid);
              sampler.play(ctx, {dry: ctx.destination, wet: null, key: 'parity'}, pid, pitch, 0, dur, vel, ov);
              return Array.from((await ctx.startRendering()).getChannelData(0));
            }""",
            [pid, pitch, dur, vel, overrides],
        )
        server, _ = render_library_note(load_library().get(pid), store, pitch, dur, vel, 44100, controls=overrides)
        n = min(len(server), len(browser))
        assert n > 0.1 * 44100
        dot = sum(a * b for a, b in zip(server[:n], browser[:n]))
        corr = dot / math.sqrt(sum(a * a for a in server[:n]) * sum(b * b for b in browser[:n]))
        err = rms([a - b for a, b in zip(server[:n], browser[:n])]) / rms(browser[:n])
        # Chromium decodes MP3 with FFmpeg and resamples linearly, like the server. Other engines
        # use other decoders/resamplers: same sound, looser numeric agreement.
        strict = app.engine == "chromium"
        assert corr > (0.995 if strict else 0.97) and err < (0.06 if strict else 0.25), (pid, corr, err)


# -- 3D highway ------------------------------------------------------------------------------------------
def test_highway_plays_a_studio_loop_and_a_library_song(app: App) -> None:
    page = app.page
    page.click(".dock-tabs [data-dock=chart]")
    page.wait_for_function("RSDaw.app.studio.chart && RSDaw.app.studio.chart.arrangements.length > 0", timeout=15000)
    page.click(".chart-actions [data-action=open-highway]")
    state = app.js("({route: RSDaw.app.store.getState().route, sid: RSDaw.app.store.getState().activeChart.studioSessionId})")
    assert state == {"route": "highway", "sid": app.session()["id"]}
    page.click("#hw-play-btn")
    page.wait_for_function("RSDaw.app.store.getState().isPlaying")
    page.wait_for_function("RSDaw.app.transport.currentTime > 0.5", timeout=10000)
    lit = app.js(
        """() => { const c = document.getElementById('highway-canvas'); const g = c.getContext('2d');
                  const d = g.getImageData(0, 0, c.width, c.height).data; let n = 0;
                  for (let i = 0; i < d.length; i += 4 * 97) if (d[i] + d[i + 1] + d[i + 2] > 90) n++; return n; }"""
    )
    assert lit > 50, "the highway canvas is drawn"
    page.click("#hw-play-btn")
    # the Song Library's synthetic fixtures open on the highway too
    page.click("#nav-home")
    page.wait_for_selector(".arrangement-btn")
    page.click(".arrangement-btn >> nth=0")
    page.wait_for_function("RSDaw.app.store.getState().route === 'highway' && !RSDaw.app.store.getState().activeChart.studioSessionId")
    page.click("#hw-play-btn")
    page.wait_for_function("RSDaw.app.transport.currentTime > 0.3", timeout=10000)
    page.click("#hw-play-btn")


# -- Jam room --------------------------------------------------------------------------------------------
def test_jam_room_follows_tempo_and_dynamics_and_saves_to_studio(app: App) -> None:
    page = app.page
    page.click("#nav-jam")
    page.wait_for_selector(".jam-layout")
    page.click(".jam-style[data-style=funk]")
    page.evaluate("() => { const r = document.querySelector('[data-ref=strength]'); r.value = 100; r.dispatchEvent(new Event('input', {bubbles: true})); }")
    page.select_option("[data-ref=range]", "12")
    page.select_option("[data-ref=response]", "fast")
    page.select_option("[data-ref=key]", "G")
    assert app.js("RSDaw.app.jam.band.shift") == 3
    page.click(".jam-setup [data-action=midi]")
    page.wait_for_function("document.querySelector('.jam-setup [data-action=midi]').textContent === 'MIDI: 1 in'")
    page.click(".jam-setup [data-action=start]")
    page.wait_for_function("RSDaw.app.jam.running", timeout=30000)
    assert app.js("RSDaw.app.jam.meters().bandBpm") == 104

    # Play quarter notes at 112 BPM (the band is at 104): soft first...
    app.js(
        """async () => {
          const beat = 60 / 112 * 1000;
          for (let i = 0; i < 14; i += 1) {
            window.__mockMidi.noteOn(67, 45);
            await new Promise((r) => setTimeout(r, 90));
            window.__mockMidi.noteOff(67);
            await new Promise((r) => setTimeout(r, beat - 90));
          }
        }"""
    )
    soft = app.js("RSDaw.app.jam.meters()")
    assert soft["userBpm"] == pytest.approx(112, abs=4)
    assert soft["bandBpm"] > 106, f"the band speeds up toward you: {soft['bandBpm']}"
    assert soft["errorMs"] is not None
    # ...then hard and busy: energy and the band's levels rise.
    app.js(
        """async () => {
          const half = 60 / 112 / 2 * 1000;
          for (let i = 0; i < 24; i += 1) {
            window.__mockMidi.noteOn(i % 2 ? 71 : 67, 124);
            await new Promise((r) => setTimeout(r, 60));
            window.__mockMidi.noteOff(i % 2 ? 71 : 67);
            await new Promise((r) => setTimeout(r, half - 60));
          }
        }"""
    )
    loud = app.js("RSDaw.app.jam.meters()")
    assert loud["energy"] > soft["energy"] + 0.15
    assert loud["levels"]["drums"] > soft["levels"]["drums"]
    assert page.inner_text("[data-ref=bandBpm]") != "--"
    assert page.inner_text("[data-ref=youBpm]") != "--"

    # Save the band + the last loop you played as a Studio session.
    page.click(".jam-setup [data-action=save]")
    page.wait_for_function("RSDaw.app.store.getState().route === 'studio'", timeout=30000)
    page.wait_for_function("(RSDaw.app.store.getState().studio.session || {}).title === 'Jam — Funk in G'", timeout=30000)
    s = app.wait_idle()
    assert [t["name"] for t in s["tracks"]] == ["Drums", "Bass", "Comping", "You"]
    assert s["tracks"][3]["note_count"] > 4 and {n["pitch"] for n in s["tracks"][3]["notes"]} <= {67, 71}
    bass_riff = app.js("RSDawLibrary.presets.find((p) => p.id === 'funk-octaves').pattern")
    assert min(n["pitch"] for n in s["tracks"][1]["notes"]) == bass_riff["root"] + min(n["m"] for n in bass_riff["notes"]) + 3
    assert 104 <= s["bpm"] <= 117


# -- migrated end-to-end checks ---------------------------------------------------------------------------
def test_song_library_opens_demo_songs_in_the_studio(app: App) -> None:
    page = app.page
    page.click("#nav-home")
    page.wait_for_selector(".demo-card")
    assert page.locator(".demo-card").count() == 8
    page.click(".demo-card [data-demo-id=jazz-club]")
    page.wait_for_function("RSDaw.app.store.getState().studio.session.title === 'Jazz Club'")
    s = app.session()
    assert app.js("RSDaw.app.store.getState().route") == "studio"
    assert [t["timbre"] for t in s["tracks"]] == ["jazz-kit", "upright-bass", "honky-tonk-piano"]


def test_studio_reloads_on_conflict_from_another_client(app: App) -> None:
    page = app.page
    s = app.session()
    app.api("POST", f"api/sessions/{s['id']}/settings", {"title": "Renamed elsewhere"})
    page.click("[data-track-id=trk_1] [data-track-action=mute]")  # sent with a stale expected_revision
    page.wait_for_function("RSDaw.app.store.getState().studio.session.title === 'Renamed elsewhere'")
    assert "another window" in page.inner_text("[data-ref=banner]")
    assert app.session()["tracks"][0]["mute"] is False  # the stale edit was not applied blindly


def test_standalone_file_mode_explains_the_missing_server(browser: Any) -> None:
    a = App(browser, None, viewport=(1280, 800))
    try:
        a.page.goto((ROOT / "web" / "index.html").as_uri())
        a.page.click("#nav-studio")
        a.page.wait_for_selector("[data-ref=offline]:not([hidden])")
        assert "python3 -m rs_daw quickstart" in a.page.inner_text("[data-ref=offline]")
        assert not a.page.is_visible("[data-ref=layout]")
        a.page.click("#nav-home")
        assert a.page.locator(".studio-card").count() > 0  # the offline library keeps working
        a.page.click("#nav-jam")  # the Jam room needs no server
        a.page.wait_for_selector(".jam-layout")
        assert a.page.locator(".jam-style").count() == 8
        # fetches of the missing API fail locally; nothing may leave the machine
        a.problems = [p for p in a.problems if "Failed to load resource" not in p and "ERR_FILE_NOT_FOUND" not in p]
        a.assert_clean()
    finally:
        a.close()
