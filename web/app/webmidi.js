/* RS Studio DAW — Web MIDI input: one shared, hot-pluggable keyboard connection
 *
 * Wraps navigator.requestMIDIAccess for the Studio and the Jam room:
 *   const midi = new RSDaw.WebMidiInput();
 *   const off = midi.subscribe((ev) => ...);   // {type: "noteon"|"noteoff"|"sustain"|"cc"|"status", ...}
 *   await midi.enable();                       // asks for permission, binds every input
 * Devices plugged in later are bound automatically (statechange). Note-on with velocity 0 is a
 * note-off. `SustainFilter` turns raw events into "sounding" note-on/off events that honour the
 * sustain pedal (CC 64): note-offs while the pedal is down are deferred until it is released.
 * Works offline: nothing is loaded from the network, and browsers without Web MIDI just report
 * "unsupported".
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  /** Decode one MIDI message (Uint8Array-like) into an event object, or null. */
  function parseMidiMessage(data, timeStamp, device) {
    if (!data || data.length < 1) {
      return null;
    }
    const status = data[0] & 0xf0;
    const channel = data[0] & 0x0f;
    const time = typeof timeStamp === "number" ? timeStamp : 0;
    const base = { channel: channel, time: time, device: device || null };
    if (status === 0x90 && data.length >= 3) {
      if (data[2] === 0) {
        return Object.assign(base, { type: "noteoff", pitch: data[1], velocity: 0 });
      }
      return Object.assign(base, { type: "noteon", pitch: data[1], velocity: data[2] });
    }
    if (status === 0x80 && data.length >= 3) {
      return Object.assign(base, { type: "noteoff", pitch: data[1], velocity: data[2] });
    }
    if (status === 0xb0 && data.length >= 3) {
      if (data[1] === 64) {
        return Object.assign(base, { type: "sustain", on: data[2] >= 64, value: data[2] });
      }
      if (data[1] === 123 || data[1] === 120) {
        return Object.assign(base, { type: "allnotesoff", controller: data[1] });
      }
      return Object.assign(base, { type: "cc", controller: data[1], value: data[2] });
    }
    return null;
  }

  /**
   * Sustain-pedal aware note stream. feed(event) returns the events to act on:
   * note-ons pass through (re-striking a sustained key first releases it), note-offs are held
   * while the pedal is down and released together when it comes up.
   */
  class SustainFilter {
    constructor() {
      this.reset();
    }

    reset() {
      this.pedal = new Set(); // channels with the pedal down
      this.held = new Map(); // "ch:pitch" -> true while the key is physically down
      this.sustained = new Map(); // "ch:pitch" -> note-off event deferred by the pedal
    }

    feed(ev) {
      if (!ev) {
        return [];
      }
      const key = ev.channel + ":" + ev.pitch;
      if (ev.type === "noteon") {
        const out = [];
        if (this.sustained.has(key)) {
          out.push(this.sustained.get(key)); // re-strike: end the ringing copy first
          this.sustained.delete(key);
        }
        this.held.set(key, true);
        out.push(ev);
        return out;
      }
      if (ev.type === "noteoff") {
        this.held.delete(key);
        if (this.pedal.has(ev.channel)) {
          this.sustained.set(key, ev);
          return [];
        }
        return [ev];
      }
      if (ev.type === "sustain") {
        if (ev.on) {
          this.pedal.add(ev.channel);
          return [ev];
        }
        this.pedal.delete(ev.channel);
        const out = [ev];
        this.sustained.forEach((off, k) => {
          if (k.split(":")[0] === String(ev.channel)) {
            out.push(Object.assign({}, off, { time: ev.time }));
            this.sustained.delete(k);
          }
        });
        return out;
      }
      if (ev.type === "allnotesoff") {
        const out = [ev];
        this.sustained.forEach((off) => out.push(Object.assign({}, off, { time: ev.time })));
        this.sustained.clear();
        return out;
      }
      return [ev];
    }

    /** Keys that are sounding (down, or sustained by the pedal). */
    sounding() {
      const keys = new Set(this.held.keys());
      this.sustained.forEach((_, k) => keys.add(k));
      return Array.from(keys).map((k) => Number(k.split(":")[1]));
    }
  }

  class WebMidiInput {
    constructor(options) {
      const opts = options || {};
      this._nav = opts.navigator || global.navigator || null;
      this._access = null;
      this._listeners = new Set();
      this._bound = new Map(); // input id -> input
      this.state = this.supported ? "off" : "unsupported";
      this.inputs = [];
      this._pending = null;
    }

    get supported() {
      return Boolean(this._nav && typeof this._nav.requestMIDIAccess === "function");
    }

    get enabled() {
      return Boolean(this._access);
    }

    /** listener(event); returns an unsubscribe function. */
    subscribe(listener) {
      this._listeners.add(listener);
      return () => this._listeners.delete(listener);
    }

    _emit(ev) {
      this._listeners.forEach((fn) => {
        try {
          fn(ev);
        } catch (err) {
          if (global.console) {
            global.console.error(err);
          }
        }
      });
    }

    status() {
      return { type: "status", state: this.state, inputs: this.inputs.slice(), enabled: this.enabled, supported: this.supported };
    }

    _setState(state) {
      this.state = state;
      this._emit(this.status());
    }

    /** Ask for MIDI access and listen to every input (idempotent). Resolves to the status. */
    enable() {
      if (this._access) {
        return Promise.resolve(this.status());
      }
      if (!this.supported) {
        this._setState("unsupported");
        return Promise.resolve(this.status());
      }
      if (this._pending) {
        return this._pending;
      }
      this._pending = Promise.resolve()
        .then(() => this._nav.requestMIDIAccess({ sysex: false }))
        .then((access) => {
          this._access = access;
          access.onstatechange = () => this._bindAll();
          this._bindAll();
          return this.status();
        })
        .catch(() => {
          this._setState("blocked");
          return this.status();
        })
        .then((st) => {
          this._pending = null;
          return st;
        });
      return this._pending;
    }

    disable() {
      this._bound.forEach((input) => {
        input.onmidimessage = null;
      });
      this._bound.clear();
      if (this._access) {
        this._access.onstatechange = null;
      }
      this._access = null;
      this.inputs = [];
      this._emit({ type: "allnotesoff", channel: -1, time: 0, device: null });
      this._setState(this.supported ? "off" : "unsupported");
    }

    _bindAll() {
      const access = this._access;
      if (!access) {
        return;
      }
      const seen = new Set();
      const names = [];
      access.inputs.forEach((input) => {
        if (input.state === "disconnected") {
          return;
        }
        seen.add(input.id);
        names.push(input.name || input.id);
        if (!this._bound.has(input.id)) {
          const device = input.name || input.id;
          input.onmidimessage = (msg) => {
            const ev = parseMidiMessage(msg.data, msg.timeStamp, device);
            if (ev) {
              this._emit(ev);
            }
          };
          this._bound.set(input.id, input);
        }
      });
      this._bound.forEach((input, id) => {
        if (!seen.has(id)) {
          input.onmidimessage = null;
          this._bound.delete(id);
        }
      });
      this.inputs = names;
      this._setState(names.length ? "on" : "no-devices");
    }

    /** Short label for buttons: "off", "2 in", "no devices", "blocked", "unsupported". */
    label() {
      if (this.state === "on") {
        return this.inputs.length + " in";
      }
      return this.state === "no-devices" ? "no devices" : this.state;
    }
  }

  RSDaw.WebMidiInput = WebMidiInput;
  RSDaw.SustainFilter = SustainFilter;
  RSDaw.parseMidiMessage = parseMidiMessage;
})(typeof window !== "undefined" ? window : globalThis);
