/* RS Studio DAW — Multi-track lane view + piano-roll note editor (two-layer canvases)
 *
 * Each editor owns a "base" canvas (grid + notes, redrawn only when data changes) and an
 * "overlay" canvas (playhead, live-recorded notes, drag feedback — cheap to redraw every frame).
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const BLACK_KEYS = new Set([1, 3, 6, 8, 10]);

  function fitCanvas(canvas, cssW, cssH, dprCap) {
    const dpr = Math.max(1, Math.min(dprCap || 2, global.devicePixelRatio || 1));
    const w = Math.max(1, Math.round(cssW));
    const h = Math.max(1, Math.round(cssH));
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    canvas.style.height = h + "px";
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return ctx;
  }

  function hexToRgba(hex, alpha) {
    const h = String(hex || "#38bdf8").replace("#", "");
    const full = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
    const n = parseInt(full, 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + alpha + ")";
  }

  /** Compositor-only playhead: a DOM line moved with transform (no canvas repaint per frame). */
  function makePlayhead(host) {
    if (!host || !global.document) {
      return null;
    }
    const el = global.document.createElement("div");
    el.className = "st-playhead";
    el.setAttribute("aria-hidden", "true");
    host.appendChild(el);
    return el;
  }

  function movePlayhead(el, x) {
    if (el) {
      const value = "translateX(" + Math.round(x * 2) / 2 + "px)";
      if (el.style.transform !== value) {
        el.style.transform = value;
      }
    }
  }

  /** Ellipsize text to a pixel width with the context's current font. */
  function fitText(ctx, text, maxWidth) {
    if (ctx.measureText(text).width <= maxWidth) {
      return text;
    }
    let cut = text;
    while (cut.length > 1 && ctx.measureText(cut + "…").width > maxWidth) {
      cut = cut.slice(0, -1);
    }
    return cut + "…";
  }

  function localPoint(canvas, ev) {
    const rect = canvas.getBoundingClientRect();
    return { x: ev.clientX - rect.left, y: ev.clientY - rect.top };
  }

  // -------------------------------------------------------------------------------------------
  // Arrangement lanes
  // -------------------------------------------------------------------------------------------
  class ArrangementLanes {
    constructor(base, overlay, callbacks) {
      this.base = base;
      this.overlay = overlay;
      this.cb = callbacks || {};
      this.rulerH = 24;
      this.laneH = 60;
      this.gap = 6;
      this.width = 0;
      this.tracks = [];
      this.session = null;
      this.dprCap = 2;
      this._ranges = {}; // trackId -> {lo, hi} pitch range used by drawBase (reused for live notes)
      this._overlayDirty = true;
      this.playhead = makePlayhead(overlay.parentElement);
      overlay.addEventListener("pointerdown", (ev) => this._onPointer(ev));
    }

    get height() {
      return this.rulerH + this.tracks.length * (this.laneH + this.gap) + 4;
    }

    /** tracks: [{id, color, notes, ghost, muted, selected}] — notes in ticks. */
    setData(session, tracks) {
      this.session = session;
      this.tracks = tracks || [];
    }

    layout(cssWidth, dprCap) {
      this.width = Math.max(200, cssWidth);
      this.dprCap = dprCap || 2;
      this.baseCtx = fitCanvas(this.base, this.width, this.height, this.dprCap);
      this.overlayCtx = fitCanvas(this.overlay, this.width, this.height, this.dprCap);
      this._overlayDirty = true;
      if (this.playhead) {
        this.playhead.style.height = this.height + "px";
      }
    }

    laneTop(index) {
      return this.rulerH + index * (this.laneH + this.gap);
    }

    xOfTick(tick) {
      return (tick / Math.max(1, this.session.loop_ticks)) * this.width;
    }

    drawBase() {
      const ctx = this.baseCtx;
      const s = this.session;
      if (!ctx || !s) {
        return;
      }
      ctx.clearRect(0, 0, this.width, this.height);
      this._ranges = {};
      const tpb = s.ticks_per_beat;
      const beatTicks = tpb * (4 / s.time_signature[1]);
      const barTicks = s.loop_ticks / s.loop_bars;

      ctx.fillStyle = "#0f1521";
      ctx.fillRect(0, 0, this.width, this.rulerH);
      ctx.font = "600 11px ui-monospace, Menlo, monospace";
      ctx.textAlign = "left";
      for (let bar = 0; bar < s.loop_bars; bar += 1) {
        const x = this.xOfTick(bar * barTicks);
        ctx.fillStyle = "#8391a8";
        ctx.fillText(String(bar + 1), x + 4, 15);
        ctx.fillStyle = "#3b4c6e";
        ctx.fillRect(Math.round(x), 8, 1, this.rulerH - 8);
      }
      for (let t = 0; t < s.loop_ticks; t += beatTicks) {
        ctx.fillStyle = "#2a3750";
        ctx.fillRect(Math.round(this.xOfTick(t)), this.rulerH - 5, 1, 5);
      }

      this.tracks.forEach((track, idx) => {
        const top = this.laneTop(idx);
        ctx.fillStyle = track.selected ? "#172034" : "#121a29";
        ctx.fillRect(0, top, this.width, this.laneH);
        for (let bar = 0; bar <= s.loop_bars; bar += 1) {
          ctx.fillStyle = "rgba(59, 76, 110, 0.55)";
          ctx.fillRect(Math.round(this.xOfTick(bar * barTicks)), top, 1, this.laneH);
        }
        for (let t = beatTicks; t < s.loop_ticks; t += beatTicks) {
          if (t % barTicks !== 0) {
            ctx.fillStyle = "rgba(59, 76, 110, 0.22)";
            ctx.fillRect(Math.round(this.xOfTick(t)), top, 1, this.laneH);
          }
        }
        const notes = track.notes || [];
        const ghost = track.ghost || null;
        const all = ghost ? notes.concat(ghost) : notes;
        if (all.length === 0) {
          ctx.fillStyle = "rgba(111, 127, 153, 0.7)";
          ctx.font = "500 11px ui-sans-serif, system-ui, sans-serif";
          ctx.fillText("Empty — select and record, or draw notes below", 10, top + this.laneH / 2 + 4);
        } else {
          let lo = 127;
          let hi = 0;
          all.forEach((n) => {
            lo = Math.min(lo, n.pitch);
            hi = Math.max(hi, n.pitch);
          });
          if (hi - lo < 12) {
            const pad = Math.floor((12 - (hi - lo)) / 2);
            lo -= pad;
            hi = lo + 12;
          }
          this._ranges[track.id] = { lo: lo, hi: hi };
          const yOf = (p) => this._laneY(top, lo, hi, p);
          if (ghost) {
            ctx.strokeStyle = hexToRgba(track.color, 0.45);
            ctx.lineWidth = 1;
            ghost.forEach((n) => {
              ctx.strokeRect(this.xOfTick(n.start_tick) + 0.5, yOf(n.pitch) + 0.5, Math.max(2, this.xOfTick(n.duration_ticks) - 1), 2.5);
            });
          }
          ctx.fillStyle = track.muted ? hexToRgba(track.color, 0.28) : track.color;
          notes.forEach((n) => {
            ctx.fillRect(this.xOfTick(n.start_tick), yOf(n.pitch), Math.max(2, this.xOfTick(n.duration_ticks) - 1), 3);
          });
        }
        ctx.strokeStyle = track.selected ? track.color : "rgba(59, 76, 110, 0.6)";
        ctx.lineWidth = track.selected ? 1.5 : 1;
        ctx.strokeRect(0.5, top + 0.5, this.width - 1, this.laneH - 1);
      });
    }

    _laneY(top, lo, hi, pitch) {
      const clamped = Math.max(lo, Math.min(hi, pitch));
      return top + 5 + (1 - (clamped - lo) / Math.max(1, hi - lo)) * (this.laneH - 13);
    }

    /** pendingByTrack: {trackId: [{pitch, startTick, durTicks}]} — notes being recorded. */
    drawOverlay(posTicks, pendingByTrack) {
      const ctx = this.overlayCtx;
      const s = this.session;
      if (!ctx || !s) {
        return;
      }
      movePlayhead(this.playhead, this.xOfTick(posTicks));
      const hasPending = Boolean(pendingByTrack && Object.keys(pendingByTrack).length);
      if (!hasPending && !this._overlayDirty) {
        return; // nothing but the (compositor) playhead moved
      }
      this._overlayDirty = hasPending;
      ctx.clearRect(0, 0, this.width, this.height);
      if (pendingByTrack) {
        this.tracks.forEach((track, idx) => {
          const pending = pendingByTrack[track.id];
          if (!pending || pending.length === 0) {
            return;
          }
          const top = this.laneTop(idx);
          const range = this._ranges[track.id] || { lo: 36, hi: 84 };
          ctx.fillStyle = "rgba(239, 68, 68, 0.85)";
          pending.forEach((n) => {
            const y = this._laneY(top, range.lo, range.hi, n.pitch);
            ctx.fillRect(this.xOfTick(n.startTick), y, Math.max(2, this.xOfTick(n.durTicks)), 3);
          });
        });
      }
    }

    _onPointer(ev) {
      if (!this.session) {
        return;
      }
      const pt = localPoint(this.overlay, ev);
      const tick = (pt.x / this.width) * this.session.loop_ticks;
      if (pt.y < this.rulerH) {
        if (this.cb.onSeek) {
          this.cb.onSeek(tick);
        }
        return;
      }
      const idx = Math.floor((pt.y - this.rulerH) / (this.laneH + this.gap));
      const track = this.tracks[idx];
      if (track && this.cb.onSelectTrack) {
        this.cb.onSelectTrack(track.id);
      }
      if (ev.detail >= 2 && this.cb.onSeek) {
        this.cb.onSeek(tick);
      }
    }
  }

  // -------------------------------------------------------------------------------------------
  // Piano roll
  // -------------------------------------------------------------------------------------------
  class PianoRoll {
    constructor(base, overlay, callbacks) {
      this.base = base;
      this.overlay = overlay;
      this.cb = callbacks || {};
      this.keyW = 46;
      this.width = 0;
      this.heightPx = 300;
      this.low = 48;
      this.span = 30;
      this.session = null;
      this.track = null;
      this.notes = [];
      this.preview = null;
      this.color = "#38bdf8";
      this.lines = [];
      this.gridStepTicks = 120;
      this.velocity = 100;
      this.rowLabels = null; // {pitch: "Kick"} for drum kits
      this.selected = -1;
      this.drag = null;
      this.dprCap = 2;
      this._fittedFor = null;
      this._overlayDirty = true;
      this.playhead = makePlayhead(overlay.parentElement);
      overlay.addEventListener("pointerdown", (ev) => this._down(ev));
      overlay.addEventListener("pointermove", (ev) => this._move(ev));
      overlay.addEventListener("pointerup", (ev) => this._up(ev));
      overlay.addEventListener("pointercancel", () => this._cancel());
      overlay.addEventListener("dblclick", (ev) => this._dblclick(ev));
      overlay.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        const hit = this._hit(localPoint(this.overlay, ev));
        if (hit) {
          this._deleteIndex(hit.index);
        }
      });
      overlay.addEventListener(
        "wheel",
        (ev) => {
          if (this.rowLabels) {
            return; // a drum kit shows all of its pads
          }
          ev.preventDefault();
          this.low = Math.max(12, Math.min(108 - this.span, this.low + (ev.deltaY > 0 ? -2 : 2)));
          this.drawBase();
        },
        { passive: false }
      );
    }

    /** notes: committed session notes; preview: live-quantized notes or null; grid: {grid, swing}. */
    setData(session, track, notes, preview, grid, color) {
      const changedTrack = !this.track || !track || this.track.id !== track.id;
      this.keyW = this.rowLabels ? 108 : 46;
      this.session = session;
      this.track = track;
      this.notes = (notes || []).map((n) => Object.assign({}, n));
      this.preview = preview;
      this.color = color || "#38bdf8";
      if (changedTrack) {
        this.selected = -1;
      }
      if (this.selected >= this.notes.length) {
        this.selected = -1;
      }
      if (session) {
        const ts = [{ tick: 0, numerator: session.time_signature[0], denominator: session.time_signature[1] }];
        const g = grid || { grid: "1/16", swing: 0.5 };
        try {
          this.lines = RSDaw.Groove.gridLines(session.ticks_per_beat, ts, 0, session.loop_ticks + 1, g.grid, g.swing);
          this.gridStepTicks = RSDaw.Groove.parseGrid(g.grid, session.ticks_per_beat).toNumber();
        } catch (err) {
          this.lines = [];
        }
        if (this.lines[this.lines.length - 1] !== session.loop_ticks) {
          this.lines.push(session.loop_ticks);
        }
        const fitKey = track ? track.id : "";
        if (this._fittedFor !== fitKey) {
          this._fittedFor = fitKey;
          this._fitRange();
        }
      }
    }

    _fitRange() {
      const pitches = this.notes.map((n) => n.pitch);
      if (pitches.length === 0) {
        this.low = this.track && this.track.family === "bass" ? 28 : this.track && this.track.family === "drums" ? 35 : 48;
        return;
      }
      const lo = Math.min.apply(null, pitches);
      const hi = Math.max.apply(null, pitches);
      const mid = Math.round((lo + hi) / 2);
      this.low = Math.max(12, Math.min(108 - this.span, mid - Math.floor(this.span / 2)));
    }

    layout(cssWidth, cssHeight, dprCap) {
      this.width = Math.max(240, cssWidth);
      this.heightPx = Math.max(160, cssHeight);
      this.dprCap = dprCap || 2;
      this.baseCtx = fitCanvas(this.base, this.width, this.heightPx, this.dprCap);
      this.overlayCtx = fitCanvas(this.overlay, this.width, this.heightPx, this.dprCap);
      this._overlayDirty = true;
    }

    /** Visible rows, top to bottom: every pad of a drum kit, or a contiguous pitch range. */
    get rows() {
      if (this.rowLabels) {
        if (!this._padRows || this._padRowsFor !== this.rowLabels) {
          this._padRowsFor = this.rowLabels;
          this._padRows = Object.keys(this.rowLabels).map(Number).sort((a, b) => b - a);
        }
        return this._padRows;
      }
      const rows = [];
      for (let p = this.low + this.span - 1; p >= this.low; p -= 1) {
        rows.push(p);
      }
      return rows;
    }

    get rowH() {
      return this.heightPx / this.rows.length;
    }

    xOfTick(tick) {
      return this.keyW + (tick / Math.max(1, this.session.loop_ticks)) * (this.width - this.keyW);
    }

    tickOfX(x) {
      return ((x - this.keyW) / Math.max(1, this.width - this.keyW)) * this.session.loop_ticks;
    }

    yOfPitch(pitch) {
      if (this.rowLabels) {
        const idx = this.rows.indexOf(pitch);
        return idx < 0 ? -1000 : idx * this.rowH;
      }
      return (this.low + this.span - 1 - pitch) * this.rowH;
    }

    pitchOfY(y) {
      const rows = this.rows;
      return rows[Math.max(0, Math.min(rows.length - 1, Math.floor(y / this.rowH)))];
    }

    /** Grid line at or before tick (swing-aware). */
    snapFloor(tick) {
      let best = 0;
      for (let i = 0; i < this.lines.length && this.lines[i] <= tick; i += 1) {
        best = this.lines[i];
      }
      return best;
    }

    /** Nearest grid line (swing-aware). */
    snapNearest(tick) {
      let best = 0;
      let bestDist = Infinity;
      for (let i = 0; i < this.lines.length; i += 1) {
        const d = Math.abs(this.lines[i] - tick);
        if (d < bestDist) {
          best = this.lines[i];
          bestDist = d;
        }
      }
      return best;
    }

    nextLine(tick) {
      for (let i = 0; i < this.lines.length; i += 1) {
        if (this.lines[i] > tick) {
          return this.lines[i];
        }
      }
      return this.session.loop_ticks;
    }

    drawBase() {
      const ctx = this.baseCtx;
      const s = this.session;
      if (!ctx) {
        return;
      }
      ctx.clearRect(0, 0, this.width, this.heightPx);
      ctx.fillStyle = "#0f1521";
      ctx.fillRect(0, 0, this.width, this.heightPx);
      if (!s || !this.track) {
        ctx.fillStyle = "#6f7f99";
        ctx.font = "500 13px ui-sans-serif, system-ui, sans-serif";
        ctx.fillText("Select a track to edit its notes.", this.keyW + 16, 30);
        return;
      }
      const rowH = this.rowH;
      const labels = this.rowLabels;
      const rows = this.rows;
      for (let r = 0; r < rows.length; r += 1) {
        const p = rows[r];
        const y = this.yOfPitch(p);
        const black = BLACK_KEYS.has(p % 12);
        ctx.fillStyle = black ? "#111827" : "#141d2d";
        ctx.fillRect(this.keyW, y, this.width - this.keyW, rowH);
        if (labels) {
          // Drum kits: name every pad row instead of drawing piano keys.
          const name = labels[String(p)] || "";
          ctx.fillStyle = "#1f2a3e";
          ctx.fillRect(0, y, this.keyW - 2, rowH - 1);
          ctx.fillStyle = r % 2 ? "rgba(255,255,255,0.015)" : "rgba(0,0,0,0)";
          ctx.fillRect(this.keyW, y, this.width - this.keyW, rowH);
          ctx.fillStyle = "#cbd5e1";
          ctx.font = "600 " + Math.max(9, Math.min(12, Math.floor(rowH * 0.6))) + "px ui-sans-serif, system-ui, sans-serif";
          ctx.fillText(fitText(ctx, name, this.keyW - 40), 6, y + rowH / 2 + 4);
          ctx.fillStyle = "#5b6b86";
          ctx.font = "600 9px ui-monospace, Menlo, monospace";
          ctx.textAlign = "right";
          ctx.fillText(RSDaw.studioNoteName ? RSDaw.studioNoteName(p) : String(p), this.keyW - 6, y + rowH / 2 + 3);
          ctx.textAlign = "left";
          ctx.fillStyle = "rgba(148, 163, 184, 0.12)";
          ctx.fillRect(this.keyW, y + rowH - 1, this.width - this.keyW, 1);
          continue;
        }
        ctx.fillStyle = black ? "#1d2433" : "#d7dde8";
        ctx.fillRect(0, y, this.keyW - 2, rowH - 1);
        if (p % 12 === 0) {
          ctx.fillStyle = "#5b6b86";
          ctx.font = "600 9px ui-monospace, Menlo, monospace";
          ctx.fillText("C" + (Math.floor(p / 12) - 1), 4, y + rowH - 3);
          ctx.fillStyle = "rgba(148, 163, 184, 0.18)";
          ctx.fillRect(this.keyW, y + rowH - 1, this.width - this.keyW, 1);
        }
      }
      const tpb = s.ticks_per_beat;
      const beatTicks = tpb * (4 / s.time_signature[1]);
      const barTicks = s.loop_ticks / s.loop_bars;
      this.lines.forEach((t) => {
        const onBar = t % barTicks === 0;
        const onBeat = t % beatTicks === 0;
        ctx.fillStyle = onBar ? "rgba(148, 163, 184, 0.5)" : onBeat ? "rgba(148, 163, 184, 0.22)" : "rgba(148, 163, 184, 0.08)";
        ctx.fillRect(Math.round(this.xOfTick(t)), 0, 1, this.heightPx);
      });

      const drawNote = (n, fill, stroke, dashed) => {
        const y = this.yOfPitch(n.pitch);
        if (y < -rowH || y > this.heightPx) {
          return;
        }
        const x = this.xOfTick(n.start_tick);
        const w = Math.max(3, this.xOfTick(n.start_tick + n.duration_ticks) - x - 1);
        if (fill) {
          ctx.fillStyle = fill;
          ctx.fillRect(x, y + 1, w, rowH - 2);
        }
        if (stroke) {
          ctx.strokeStyle = stroke;
          ctx.lineWidth = 1;
          if (dashed && ctx.setLineDash) {
            ctx.setLineDash([3, 3]);
          }
          ctx.strokeRect(x + 0.5, y + 1.5, w - 1, rowH - 3);
          if (dashed && ctx.setLineDash) {
            ctx.setLineDash([]);
          }
        }
      };

      if (this.preview) {
        this.notes.forEach((n) => drawNote(n, null, hexToRgba(this.color, 0.55), true));
        this.preview.forEach((n) => drawNote(n, hexToRgba(this.color, 0.92), "rgba(8, 12, 18, 0.9)", false));
      } else {
        this.notes.forEach((n, i) => {
          const alpha = 0.45 + 0.55 * (n.velocity / 127);
          drawNote(n, hexToRgba(this.color, alpha), i === this.selected ? "#ffffff" : "rgba(8, 12, 18, 0.9)", false);
        });
      }
    }

    drawOverlay(posTicks, pending) {
      const ctx = this.overlayCtx;
      if (!ctx || !this.session) {
        return;
      }
      if (posTicks !== null && posTicks !== undefined) {
        movePlayhead(this.playhead, this.xOfTick(posTicks));
      }
      const busy = Boolean(this.drag || (pending && pending.length));
      if (!busy && !this._overlayDirty) {
        return;
      }
      this._overlayDirty = busy;
      ctx.clearRect(0, 0, this.width, this.heightPx);
      const rowH = this.rowH;
      if (this.drag && this.drag.note) {
        const n = this.drag.note;
        const x = this.xOfTick(n.start_tick);
        ctx.fillStyle = hexToRgba(this.color, 0.55);
        ctx.strokeStyle = "#ffffff";
        ctx.fillRect(x, this.yOfPitch(n.pitch) + 1, Math.max(3, this.xOfTick(n.start_tick + n.duration_ticks) - x - 1), rowH - 2);
        ctx.strokeRect(x + 0.5, this.yOfPitch(n.pitch) + 1.5, Math.max(3, this.xOfTick(n.start_tick + n.duration_ticks) - x - 2), rowH - 3);
      }
      (pending || []).forEach((n) => {
        ctx.fillStyle = "rgba(239, 68, 68, 0.88)";
        const x = this.xOfTick(n.startTick);
        ctx.fillRect(x, this.yOfPitch(n.pitch) + 1, Math.max(3, this.xOfTick(n.startTick + n.durTicks) - x), rowH - 2);
      });
    }

    _hit(pt) {
      if (!this.session || pt.x < this.keyW) {
        return null;
      }
      const pitch = this.pitchOfY(pt.y);
      const tick = this.tickOfX(pt.x);
      for (let i = this.notes.length - 1; i >= 0; i -= 1) {
        const n = this.notes[i];
        if (n.pitch === pitch && tick >= n.start_tick && tick <= n.start_tick + n.duration_ticks) {
          const endX = this.xOfTick(n.start_tick + n.duration_ticks);
          return { index: i, edge: endX - pt.x <= 6 };
        }
      }
      return null;
    }

    _down(ev) {
      if (!this.session || !this.track || ev.button !== 0) {
        return;
      }
      const pt = localPoint(this.overlay, ev);
      if (pt.x < this.keyW) {
        if (this.cb.onAudition) {
          this.cb.onAudition(this.pitchOfY(pt.y));
        }
        return;
      }
      if (this.preview) {
        if (this.cb.onBlocked) {
          this.cb.onBlocked("Apply or reset the groove preview before editing notes.");
        }
        return;
      }
      this.overlay.setPointerCapture && this.overlay.setPointerCapture(ev.pointerId);
      const hit = this._hit(pt);
      const tick = this.tickOfX(pt.x);
      if (hit) {
        const n = this.notes[hit.index];
        this.selected = hit.index;
        this.drag = {
          kind: hit.edge ? "resize" : "move",
          index: hit.index,
          originTick: tick,
          originPitch: this.pitchOfY(pt.y),
          source: n,
          note: Object.assign({}, n),
          moved: false,
        };
        if (!hit.edge && this.cb.onAudition) {
          this.cb.onAudition(n.pitch, n.velocity);
        }
      } else {
        const start = this.snapFloor(tick);
        const pitch = this.pitchOfY(pt.y);
        const end = Math.max(start + 1, this.nextLine(start));
        this.selected = -1;
        this.drag = {
          kind: "create",
          originTick: start,
          note: { pitch: pitch, start_tick: start, duration_ticks: end - start, velocity: this.velocity },
          moved: true,
        };
        if (this.cb.onAudition) {
          this.cb.onAudition(pitch, this.velocity);
        }
      }
      this.drawBase();
      this.drawOverlay(null, null);
    }

    _move(ev) {
      if (!this.drag) {
        this.overlay.style.cursor = this._cursorFor(localPoint(this.overlay, ev));
        return;
      }
      const pt = localPoint(this.overlay, ev);
      const tick = Math.max(0, Math.min(this.session.loop_ticks, this.tickOfX(pt.x)));
      const d = this.drag;
      const loop = this.session.loop_ticks;
      if (d.kind === "move") {
        const start = this.snapNearest(Math.max(0, d.source.start_tick + (tick - d.originTick)));
        const pitch = Math.max(0, Math.min(127, d.source.pitch + (this.pitchOfY(pt.y) - d.originPitch)));
        d.note.start_tick = Math.min(start, loop - 1);
        d.note.pitch = pitch;
        d.note.duration_ticks = Math.max(1, Math.min(d.source.duration_ticks, loop - d.note.start_tick));
      } else {
        const anchor = d.kind === "create" ? d.originTick : d.source.start_tick;
        const end = Math.max(this.nextLine(anchor), this.snapNearest(tick));
        d.note.duration_ticks = Math.max(1, Math.min(end, loop) - anchor);
      }
      d.moved = true;
      this.drawOverlay(null, null);
    }

    _up() {
      const d = this.drag;
      this.drag = null;
      if (!d) {
        return;
      }
      if (d.kind === "create") {
        this.notes.push(d.note);
        this.selected = this.notes.length - 1;
        this._commit();
        return;
      }
      const src = d.source;
      const changed = d.note.start_tick !== src.start_tick || d.note.pitch !== src.pitch || d.note.duration_ticks !== src.duration_ticks;
      if (changed) {
        // An edited note's new position becomes its raw (as-played) timing on the server.
        const edited = Object.assign({}, src, d.note);
        delete edited.raw_start_tick;
        delete edited.raw_duration_ticks;
        this.notes[d.index] = edited;
        this._commit();
      } else {
        this.drawBase();
        this.drawOverlay(null, null);
      }
    }

    _cancel() {
      this.drag = null;
      this.drawOverlay(null, null);
    }

    _dblclick(ev) {
      const hit = this._hit(localPoint(this.overlay, ev));
      if (hit && !this.preview) {
        this._deleteIndex(hit.index);
      }
    }

    _deleteIndex(index) {
      if (this.preview || index < 0 || index >= this.notes.length) {
        return;
      }
      this.notes.splice(index, 1);
      this.selected = -1;
      this._commit();
    }

    deleteSelected() {
      if (this.selected >= 0) {
        this._deleteIndex(this.selected);
        return true;
      }
      return false;
    }

    _cursorFor(pt) {
      if (pt.x < this.keyW) {
        return "pointer";
      }
      const hit = this._hit(pt);
      return hit ? (hit.edge ? "ew-resize" : "grab") : "crosshair";
    }

    _commit() {
      this.drawBase();
      this.drawOverlay(null, null);
      if (this.cb.onCommit) {
        this.cb.onCommit(
          this.notes.map((n) => {
            const out = { pitch: n.pitch, start: n.start_tick, duration: n.duration_ticks, velocity: n.velocity };
            if (n.take_id) {
              out.take_id = n.take_id;
            }
            // Untouched notes keep their raw timing, so a later "Restore timing" still works.
            if (n.raw_start_tick != null && n.raw_duration_ticks != null) {
              out.raw_start = n.raw_start_tick;
              out.raw_duration = n.raw_duration_ticks;
            }
            return out;
          })
        );
      }
    }
  }

  function noteName(pitch) {
    return NOTE_NAMES[pitch % 12] + (Math.floor(pitch / 12) - 1);
  }

  RSDaw.ArrangementLanes = ArrangementLanes;
  RSDaw.PianoRoll = PianoRoll;
  RSDaw.studioNoteName = noteName;
  RSDaw.hexToRgba = hexToRgba;
})(typeof window !== "undefined" ? window : globalThis);
