/* RS Studio DAW — Studio session API client (local server only; offline, no external URLs) */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  class StudioApiError extends Error {
    constructor(status, message, payload) {
      super(message);
      this.status = status;
      this.payload = payload || {};
    }
  }

  function enc(value) {
    return encodeURIComponent(String(value));
  }

  class StudioApi {
    constructor(options) {
      const opts = options || {};
      this.base = opts.base || "";
      this._fetch = opts.fetch || (typeof global.fetch === "function" ? global.fetch.bind(global) : null);
    }

    /** Opened as a file (standalone mode): there is no server to talk to — don't even try. */
    get standalone() {
      return !this.base && Boolean(global.location) && global.location.protocol === "file:";
    }

    async request(method, path, body) {
      if (!this._fetch) {
        throw new StudioApiError(0, "Network API unavailable in this environment");
      }
      if (this.standalone) {
        throw new StudioApiError(0, "Standalone mode: the local studio server is not running — run `python3 -m rs_daw quickstart`.");
      }
      const init = { method: method, cache: "no-store", headers: {} };
      if (body !== undefined) {
        init.headers["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
      }
      let resp;
      try {
        resp = await this._fetch(this.base + path, init);
      } catch (err) {
        throw new StudioApiError(0, "Local studio server unreachable — run `python3 -m rs_daw quickstart`.");
      }
      let payload = null;
      try {
        payload = await resp.json();
      } catch (err) {
        payload = null;
      }
      if (!resp.ok) {
        const message = (payload && payload.error) || "HTTP " + resp.status;
        throw new StudioApiError(resp.status, message, payload);
      }
      return payload;
    }

    /** Mutations carry the session revision the client last saw (409 when stale). */
    mutate(session, method, suffix, body) {
      const payload = Object.assign({}, body || {});
      if (session && typeof session.revision === "number" && method === "POST") {
        payload.expected_revision = session.revision;
      }
      return this.request(method, "/api/sessions/" + enc(session.id) + suffix, method === "POST" ? payload : undefined);
    }

    health() { return this.request("GET", "/api/health"); }
    listSessions() { return this.request("GET", "/api/sessions"); }
    createSession(fields) { return this.request("POST", "/api/sessions", fields || {}); }
    getSession(id) { return this.request("GET", "/api/sessions/" + enc(id)); }
    deleteSession(id) { return this.request("DELETE", "/api/sessions/" + enc(id)); }
    timbres() { return this.request("GET", "/api/timbres"); }
    presets() { return this.request("GET", "/api/progression/presets"); }
    previewProgression(spec) { return this.request("POST", "/api/progression/preview", spec); }

    updateSettings(session, fields) { return this.mutate(session, "POST", "/settings", fields); }
    addTrack(session, fields) { return this.mutate(session, "POST", "/tracks", fields); }
    updateTrack(session, trackId, fields) { return this.mutate(session, "POST", "/tracks/" + enc(trackId), fields); }
    removeTrack(session, trackId) { return this.mutate(session, "DELETE", "/tracks/" + enc(trackId)); }
    record(session, trackId, body) { return this.mutate(session, "POST", "/tracks/" + enc(trackId) + "/record", body); }
    setNotes(session, trackId, notes) { return this.mutate(session, "POST", "/tracks/" + enc(trackId) + "/notes", { notes: notes, units: "ticks" }); }
    quantize(session, trackId, settings) { return this.mutate(session, "POST", "/tracks/" + enc(trackId) + "/quantize", settings); }
    restoreTiming(session, trackId) { return this.mutate(session, "POST", "/tracks/" + enc(trackId) + "/restore-timing", {}); }
    clearTrack(session, trackId) { return this.mutate(session, "POST", "/tracks/" + enc(trackId) + "/clear", {}); }
    undo(session) { return this.mutate(session, "POST", "/undo", {}); }
    redo(session) { return this.mutate(session, "POST", "/redo", {}); }
    insertProgression(session, spec) { return this.mutate(session, "POST", "/progression", spec); }

    chart(sessionId) {
      return this.request("GET", "/api/sessions/" + enc(sessionId) + "/export.chart.json?include_muted=1");
    }

    exportUrl(sessionId, format, params) {
      const query = Object.keys(params || {})
        .map((k) => enc(k) + "=" + enc(params[k]))
        .join("&");
      return this.base + "/api/sessions/" + enc(sessionId) + "/export." + format + (query ? "?" + query : "");
    }

    sampleWavUrl(sampleId) {
      return this.base + "/api/samples/" + enc(sampleId) + "/wav";
    }

    /** Upload raw audio (WAV/MP3/M4A...) as a sample. opts: {type, root, name, loopStart, loopEnd, overwrite}. */
    async uploadSample(sampleId, bytes, opts) {
      const o = opts || {};
      const params = ["id=" + enc(sampleId), "root=" + enc(o.root === undefined ? 60 : o.root)];
      if (o.name) {
        params.push("name=" + enc(String(o.name).slice(0, 80)));
      }
      if (o.loopStart !== null && o.loopStart !== undefined && o.loopEnd !== null && o.loopEnd !== undefined) {
        params.push("loop_start=" + enc(o.loopStart), "loop_end=" + enc(o.loopEnd));
      }
      if (o.overwrite) {
        params.push("overwrite=1");
      }
      let resp;
      try {
        resp = await this._fetch(this.base + "/api/samples?" + params.join("&"), {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": o.type || "audio/wav" },
          body: bytes,
        });
      } catch (err) {
        throw new StudioApiError(0, "Local studio server unreachable — run `python3 -m rs_daw quickstart`.");
      }
      const payload = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new StudioApiError(resp.status, (payload && payload.error) || "HTTP " + resp.status, payload);
      }
      return payload;
    }

    saveTimbre(patch, overwrite) { return this.request("POST", "/api/timbres" + (overwrite ? "?overwrite=1" : ""), patch); }
    deleteTimbre(id) { return this.request("DELETE", "/api/timbres/" + enc(id)); }
  }

  RSDaw.StudioApi = StudioApi;
  RSDaw.StudioApiError = StudioApiError;
})(typeof window !== "undefined" ? window : globalThis);
