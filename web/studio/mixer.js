/* RS Studio DAW — Studio dock: track inspector, mixer (faders, pans, meters) and chart preview */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

  function esc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function noteName(pitch) {
    return NOTE_NAMES[pitch % 12] + (Math.floor(pitch / 12) - 1);
  }

  function panLabel(pan) {
    const p = Math.round(pan * 100);
    return p === 0 ? "C" : p < 0 ? "L" + -p : "R" + p;
  }

  class StudioDock {
    constructor(root, deps) {
      this.root = root;
      this.deps = deps;
      this.tab = "track";
      this._meters = [];
    }

    mount() {
      this.root.innerHTML =
        '<header class="panel-head dock-head">' +
        '  <div class="lib-tabs dock-tabs" role="tablist" aria-label="Inspector">' +
        '    <button type="button" role="tab" class="lib-tab" data-dock="track">Track</button>' +
        '    <button type="button" role="tab" class="lib-tab" data-dock="mixer">Mixer</button>' +
        '    <button type="button" role="tab" class="lib-tab" data-dock="chart" title="Fretboard chart preview for RockShiny">Chart</button>' +
        "  </div>" +
        "</header>" +
        '<div class="dock-pane" data-pane="track"></div>' +
        '<div class="dock-pane mixer-pane" data-pane="mixer" hidden></div>' +
        '<div class="dock-pane chart-pane" data-pane="chart" hidden>' +
        '  <div class="chart-bar"><select class="mini-select hw-track" data-role="chart-track" aria-label="Chart track"></select>' +
        '    <span class="spacer"></span><button type="button" class="fps-badge" data-role="fps" data-action="fps-cycle">-- fps</button></div>' +
        '  <div class="st-highway"><canvas data-role="chart-canvas"></canvas><div class="st-hud" data-role="hud">--</div></div>' +
        '  <div class="btn-row chart-actions">' +
        '    <button type="button" class="mini-btn accent" data-action="open-highway">Open in 3D Highway &#8599;</button>' +
        '    <a class="mini-btn" data-role="chart-download" download>Chart for RockShiny (.chart.json)</a>' +
        "  </div>" +
        '  <p class="dock-note">Guitar and bass parts as a RockShiny chart: check that a part is playable, then practise it in RockShiny.</p>' +
        "</div>";
      this.panes = {};
      this.root.querySelectorAll("[data-pane]").forEach((el) => {
        this.panes[el.getAttribute("data-pane")] = el;
      });
      this.refs = {};
      this.root.querySelectorAll("[data-role]").forEach((el) => {
        this.refs[el.getAttribute("data-role")] = el;
      });
      this.root.addEventListener("click", (ev) => this._click(ev));
      this.root.addEventListener("input", (ev) => this._input(ev));
      this.root.addEventListener("change", (ev) => this._change(ev));
      this.setTab(this.tab);
    }

    setTab(tab) {
      this.tab = tab;
      this.root.querySelectorAll("[data-dock]").forEach((b) => {
        const on = b.getAttribute("data-dock") === tab;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", String(on));
      });
      Object.keys(this.panes).forEach((name) => {
        this.panes[name].hidden = name !== tab;
      });
      if (this.deps.onTab) {
        this.deps.onTab(tab);
      }
    }

    get chartCanvas() {
      return this.refs["chart-canvas"];
    }

    /** Re-render the inspector and mixer for a session / selection. */
    render(session, selectedId, patches, colorOf, audibleIds) {
      this.session = session;
      this._renderTrack(session, session ? session.tracks.find((t) => t.id === selectedId) : null, patches, colorOf);
      this._renderMixer(session, selectedId, colorOf, audibleIds);
    }

    _renderTrack(session, track, patches, colorOf) {
      const pane = this.panes.track;
      if (!track) {
        pane.innerHTML = '<p class="dock-empty">Select a track to inspect its instrument, sound and takes.</p>';
        return;
      }
      const patch = patches.get(track.timbre) || { name: track.timbre, engine: "?" };
      const lib = patch.library || null;
      const preset = lib && this.deps.preset ? this.deps.preset(patch.id) : null;
      const kit = lib && lib.kit ? lib.kit : null;
      const song = lib && lib.song ? lib.song : null;
      let html =
        '<div class="insp-card" style="--track-color:' + colorOf(track) + '">' +
        '  <div class="insp-title"><button type="button" class="insp-inst" data-action="reveal" title="Show in the library">' + esc(patch.name) + "</button>" +
        '    <span class="insp-tag">' + esc(lib ? lib.family : patch.source === "custom" ? "Custom" : "Built-in synth") + "</span></div>" +
        '  <div class="insp-sub">' + esc([lib ? lib.instrument : null, lib ? lib.category : null, "GM " + (track.program + 1), "ch " + (track.channel + 1)].filter(Boolean).join(" · ")) + "</div>" +
        (patch.description ? '  <p class="insp-desc">' + esc(patch.description) + "</p>" : "") +
        (lib && lib.tags && lib.tags.length ? '  <div class="insp-tags">' + lib.tags.map((t) => "<span>" + esc(t) + "</span>").join("") + "</div>" : "") +
        (song
          ? '  <p class="insp-prov">Sampled from “' + esc(song.song) + "” by " + esc(song.artist) + ".</p>"
          : "") +
        "</div>";
      html +=
        '<div class="insp-section"><h4>Track</h4>' +
        '  <label class="insp-row"><span>Volume</span><input type="range" min="0" max="1.5" step="0.01" value="' + track.gain + '" data-field="gain" data-track="' + esc(track.id) + '"><output>' + Math.round(track.gain * 100) + "%</output></label>" +
        '  <label class="insp-row"><span>Pan</span><input type="range" min="-1" max="1" step="0.05" value="' + track.pan + '" data-field="pan" data-track="' + esc(track.id) + '"><output>' + panLabel(track.pan) + "</output></label>" +
        "</div>";
      html += this._soundSection(track, patch, preset);
      if (kit) {
        html +=
          '<div class="insp-section"><h4>Kit pads</h4><div class="kit-grid">' +
          Object.keys(kit)
            .map((k) => "<span><b>" + noteName(Number(k)) + "</b> " + esc(kit[k]) + "</span>")
            .join("") +
          "</div></div>";
      }
      html +=
        '<div class="insp-section"><h4>Takes <small>' + track.takes.length + "</small></h4>" +
        (track.takes.length
          ? '<ul class="take-list">' +
            track.takes
              .map(
                (k) =>
                  '<li><span>' + esc(k.name) + ' <small>' + esc(k.mode) + " · " + k.note_count + ' notes</small></span>' +
                  '<button type="button" class="tiny-btn" data-action="delete-take" data-take="' + esc(k.id) + '" title="Delete this take" aria-label="Delete take ' + esc(k.name) + '">&times;</button></li>'
              )
              .join("") +
            "</ul>"
          : '<p class="dock-empty">No notes yet — record (R) or draw in the piano roll.</p>') +
        "</div>";
      pane.innerHTML = html;
      this._trackId = track.id;
    }

    /** Editable sound controls: the instrument's values, with the track's overrides marked. */
    _soundSection(track, patch, preset) {
      const TS = RSDaw.TrackSound;
      if (!TS) {
        return "";
      }
      const base = TS.baseSound(patch, preset);
      const over = TS.overrides(track);
      const eff = Object.assign({}, base, over);
      const applies = TS.appliesTo(patch);
      const source = patch.engine === "library" ? "preset" : patch.source === "custom" ? "custom" : "synth";
      const rows = TS.FIELDS.map((f) => {
        const on = applies.indexOf(f.key) >= 0;
        const changed = Object.prototype.hasOwnProperty.call(over, f.key);
        return (
          '<label class="insp-row snd-row' + (changed ? " changed" : "") + (on ? "" : " na") + '" title="' + esc(f.help + (changed ? " (instrument: " + f.fmt(base[f.key]) + ")" : "")) + '">' +
          "<span>" + esc(f.label) + "</span>" +
          '<input type="range" min="0" max="1000" step="1" value="' + f.map.to(eff[f.key]) + '" data-sound="' + f.key + '" data-track="' + esc(track.id) + '"' + (on ? "" : " disabled") + ' aria-label="' + esc(f.label) + '">' +
          "<output>" + esc(on ? f.fmt(eff[f.key]) : "n/a") + "</output></label>"
        );
      }).join("");
      return (
        '<div class="insp-section snd-section"><h4>Sound <small>(' + source + (Object.keys(over).length ? ", edited" : "") + ")</small>" +
        '<button type="button" class="tiny-btn snd-reset" data-action="sound-reset"' + (Object.keys(over).length ? "" : " disabled") + ' title="Back to the instrument\'s own sound">Reset</button></h4>' +
        rows +
        "</div>"
      );
    }

    _renderMixer(session, selectedId, colorOf, audibleIds) {
      const pane = this.panes.mixer;
      if (!session) {
        pane.innerHTML = "";
        return;
      }
      const strips = session.tracks
        .map((t) => {
          const audible = audibleIds.has(t.id);
          return (
            '<div class="strip' + (t.id === selectedId ? " selected" : "") + (audible ? "" : " silent") + '" data-track="' + esc(t.id) + '" style="--track-color:' + colorOf(t) + '">' +
            '  <div class="strip-name" title="' + esc(t.name) + '">' + esc(t.name) + "</div>" +
            '  <div class="strip-body"><div class="strip-meter"><i data-meter="' + esc(t.id) + '"></i></div>' +
            '  <input class="fader" type="range" min="0" max="1.5" step="0.01" value="' + t.gain + '" data-field="gain" data-track="' + esc(t.id) + '" aria-label="' + esc(t.name) + ' volume"></div>' +
            '  <div class="strip-val">' + Math.round(t.gain * 100) + "%</div>" +
            '  <input class="pan" type="range" min="-1" max="1" step="0.05" value="' + t.pan + '" data-field="pan" data-track="' + esc(t.id) + '" aria-label="' + esc(t.name) + ' pan" title="Pan ' + panLabel(t.pan) + '">' +
            '  <div class="strip-btns"><button type="button" class="tiny-btn' + (t.mute ? " on mute" : "") + '" data-action="mute" aria-pressed="' + t.mute + '">M</button>' +
            '  <button type="button" class="tiny-btn' + (t.solo ? " on solo" : "") + '" data-action="solo" aria-pressed="' + t.solo + '">S</button></div>' +
            "</div>"
          );
        })
        .join("");
      const master = Math.round((this.deps.getMaster ? this.deps.getMaster() : 0.52) * 100);
      pane.innerHTML =
        '<div class="strips">' + strips +
        '<div class="strip master"><div class="strip-name">Master</div>' +
        '  <div class="strip-body"><div class="strip-meter"><i data-meter="__master"></i></div>' +
        '  <input class="fader" type="range" min="0" max="1" step="0.01" value="' + master / 100 + '" data-field="master" aria-label="Master volume"></div>' +
        '  <div class="strip-val">' + master + "%</div></div>" +
        "</div>";
      this._meters = Array.prototype.slice.call(pane.querySelectorAll("[data-meter]"));
    }

    /** Update meter bars (call per drawn frame while the mixer is visible). */
    updateMeters(levelOf) {
      if (this.tab !== "mixer") {
        return;
      }
      for (let i = 0; i < this._meters.length; i += 1) {
        const el = this._meters[i];
        const level = Math.min(1, levelOf(el.getAttribute("data-meter")));
        const value = "scaleY(" + level.toFixed(3) + ")";
        if (el.style.transform !== value) {
          el.style.transform = value;
        }
        el.classList.toggle("hot", level > 0.9);
      }
    }

    _click(ev) {
      const tab = ev.target.closest("[data-dock]");
      if (tab) {
        this.setTab(tab.getAttribute("data-dock"));
        return;
      }
      const btn = ev.target.closest("[data-action]");
      if (!btn) {
        const strip = ev.target.closest(".strip[data-track]");
        if (strip && this.deps.onSelect && ev.target.tagName !== "INPUT") {
          this.deps.onSelect(strip.getAttribute("data-track"));
        }
        return;
      }
      const action = btn.getAttribute("data-action");
      const strip = btn.closest("[data-track]");
      if ((action === "mute" || action === "solo") && strip) {
        this.deps.onToggle(strip.getAttribute("data-track"), action);
      } else if (action === "delete-take") {
        this.deps.onDeleteTake(this._trackId, btn.getAttribute("data-take"));
      } else if (action === "reveal") {
        this.deps.onReveal(this._trackId);
      } else if (action === "sound-reset" && this.deps.onSoundReset) {
        this.deps.onSoundReset(this._trackId);
      } else if (this.deps.onAction) {
        this.deps.onAction(action);
      }
    }

    _soundValue(el) {
      const key = el.getAttribute("data-sound");
      const f = RSDaw.TrackSound.FIELDS.find((x) => x.key === key);
      const value = f.map.from(Number(el.value));
      const out = el.parentElement.querySelector("output");
      if (out) {
        out.textContent = f.fmt(value);
      }
      el.parentElement.classList.add("changed");
      return [key, value];
    }

    _input(ev) {
      const el = ev.target;
      if (el.getAttribute("data-sound")) {
        const kv = this._soundValue(el);
        if (this.deps.onSoundLive) {
          this.deps.onSoundLive(el.getAttribute("data-track"), kv[0], kv[1]);
        }
        return;
      }
      const field = el.getAttribute("data-field");
      if (!field) {
        return;
      }
      const value = Number(el.value);
      const out = el.parentElement.querySelector("output") || (el.closest(".strip") && el.closest(".strip").querySelector(".strip-val"));
      if (field === "master") {
        this.deps.onMaster(value);
        if (out) {
          out.textContent = Math.round(value * 100) + "%";
        }
        return;
      }
      if (out) {
        out.textContent = field === "pan" ? panLabel(value) : Math.round(value * 100) + "%";
      }
      const patch = {};
      patch[field] = value;
      this.deps.onLive(el.getAttribute("data-track"), patch);
    }

    _change(ev) {
      const el = ev.target;
      if (el.getAttribute("data-sound")) {
        const kv = this._soundValue(el);
        if (this.deps.onSoundCommit) {
          this.deps.onSoundCommit(el.getAttribute("data-track"), kv[0], kv[1]);
        }
        return;
      }
      const field = el.getAttribute("data-field");
      if (field === "gain" || field === "pan") {
        const patch = {};
        patch[field] = Number(el.value);
        this.deps.onCommit(el.getAttribute("data-track"), patch);
      } else if (el.getAttribute("data-role") === "chart-track" && this.deps.onChartTrack) {
        this.deps.onChartTrack(el.value);
      }
    }
  }

  RSDaw.StudioDock = StudioDock;
  RSDaw.panLabel = panLabel;
})(typeof window !== "undefined" ? window : globalThis);
