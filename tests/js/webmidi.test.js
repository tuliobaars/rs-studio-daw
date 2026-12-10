"use strict";
// Web MIDI wrapper: message parsing, the sustain-pedal filter, and a fake requestMIDIAccess with hot-plug.
const assert = require("node:assert/strict");
require("../../web/app/webmidi.js");
const { WebMidiInput, SustainFilter, parseMidiMessage } = globalThis.RSDaw;

// -- parsing ---------------------------------------------------------------------------------
assert.deepEqual(parseMidiMessage([0x90, 60, 100], 5, "kbd"), { channel: 0, time: 5, device: "kbd", type: "noteon", pitch: 60, velocity: 100 });
assert.equal(parseMidiMessage([0x93, 61, 0]).type, "noteoff", "note-on with velocity 0 is a note-off");
assert.equal(parseMidiMessage([0x93, 61, 0]).channel, 3);
assert.deepEqual(parseMidiMessage([0x80, 60, 64]), { channel: 0, time: 0, device: null, type: "noteoff", pitch: 60, velocity: 64 });
assert.deepEqual(parseMidiMessage([0xb0, 64, 127]), { channel: 0, time: 0, device: null, type: "sustain", on: true, value: 127 });
assert.equal(parseMidiMessage([0xb0, 64, 10]).on, false);
assert.equal(parseMidiMessage([0xb0, 123, 0]).type, "allnotesoff");
assert.equal(parseMidiMessage([0xb0, 1, 40]).type, "cc");
assert.equal(parseMidiMessage([0xe0, 0, 64]), null, "pitch bend is ignored");
assert.equal(parseMidiMessage([0x90, 60]), null, "truncated message");
assert.equal(parseMidiMessage([]), null);

// -- sustain pedal -----------------------------------------------------------------------------
const on = (p, v) => ({ type: "noteon", pitch: p, velocity: v || 90, channel: 0, time: 0 });
const off = (p) => ({ type: "noteoff", pitch: p, velocity: 0, channel: 0, time: 0 });
const pedal = (down, t) => ({ type: "sustain", on: down, value: down ? 127 : 0, channel: 0, time: t || 0 });
const f = new SustainFilter();
assert.deepEqual(f.feed(on(60)).map((e) => e.type), ["noteon"]);
assert.deepEqual(f.feed(off(60)).map((e) => e.type), ["noteoff"], "no pedal: note-offs pass");
f.feed(pedal(true));
f.feed(on(62));
assert.deepEqual(f.feed(off(62)), [], "pedal down: the note-off waits");
assert.deepEqual(f.sounding(), [62]);
f.feed(on(64));
const restrike = f.feed(on(62));
assert.deepEqual(restrike.map((e) => e.type + e.pitch), ["noteoff62", "noteon62"], "re-striking a sustained key ends the old copy");
f.feed(off(62));
f.feed(off(64));
const up = f.feed(pedal(false, 9));
assert.deepEqual(up.map((e) => e.type + (e.pitch || "")).sort(), ["noteoff62", "noteoff64", "sustain"]);
assert.ok(up.filter((e) => e.type === "noteoff").every((e) => e.time === 9), "released at pedal-up time");
assert.deepEqual(f.sounding(), []);
f.feed(pedal(true));
f.feed(on(70));
f.feed(off(70));
assert.deepEqual(f.feed({ type: "allnotesoff", channel: 0, time: 1 }).map((e) => e.type), ["allnotesoff", "noteoff"]);

// -- fake Web MIDI: permission, hot-plug, messages --------------------------------------------
function fakeNavigator(opts) {
  const inputs = new Map();
  const access = { inputs: inputs, onstatechange: null };
  const nav = {
    requests: 0,
    requestMIDIAccess() {
      nav.requests += 1;
      return opts && opts.deny ? Promise.reject(new Error("denied")) : Promise.resolve(access);
    },
    plug(id, name) {
      const input = { id: id, name: name, state: "connected", onmidimessage: null };
      inputs.set(id, input);
      if (access.onstatechange) {
        access.onstatechange({ port: input });
      }
      return input;
    },
    unplug(id) {
      const input = inputs.get(id);
      inputs.delete(id);
      input.state = "disconnected";
      if (access.onstatechange) {
        access.onstatechange({ port: input });
      }
    },
  };
  return nav;
}

(async () => {
  const unsupported = new WebMidiInput({ navigator: {} });
  assert.equal(unsupported.supported, false);
  assert.equal((await unsupported.enable()).state, "unsupported");

  const denied = new WebMidiInput({ navigator: fakeNavigator({ deny: true }) });
  assert.equal((await denied.enable()).state, "blocked");

  const nav = fakeNavigator();
  const midi = new WebMidiInput({ navigator: nav });
  const events = [];
  const unsubscribe = midi.subscribe((ev) => events.push(ev));
  assert.equal(midi.label(), "off");
  const st = await midi.enable();
  assert.equal(st.state, "no-devices");
  await midi.enable(); // idempotent
  assert.equal(nav.requests, 1);

  const kbd = nav.plug("in-1", "Keystation");
  assert.equal(midi.state, "on");
  assert.deepEqual(midi.inputs, ["Keystation"]);
  assert.equal(midi.label(), "1 in");
  kbd.onmidimessage({ data: new Uint8Array([0x90, 64, 90]), timeStamp: 12.5 });
  kbd.onmidimessage({ data: new Uint8Array([0x90, 64, 0]), timeStamp: 13 });
  const notes = events.filter((e) => e.type === "noteon" || e.type === "noteoff");
  assert.deepEqual(notes.map((e) => [e.type, e.pitch, e.device]), [["noteon", 64, "Keystation"], ["noteoff", 64, "Keystation"]]);

  const pad = nav.plug("in-2", "Pads");
  assert.deepEqual(midi.inputs.sort(), ["Keystation", "Pads"]);
  nav.unplug("in-1");
  assert.deepEqual(midi.inputs, ["Pads"]);
  assert.equal(kbd.onmidimessage, null, "unplugged inputs are unbound");
  assert.ok(events.some((e) => e.type === "status" && e.inputs.length === 2));

  midi.disable();
  assert.equal(midi.state, "off");
  assert.equal(pad.onmidimessage, null);
  assert.equal(events[events.length - 2].type, "allnotesoff", "disabling releases held notes");
  unsubscribe();
  const count = events.length;
  await midi.enable();
  assert.equal(events.length, count, "unsubscribed listeners hear nothing");
  console.log("webmidi ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
