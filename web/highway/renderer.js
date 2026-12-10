/* RS Studio DAW — Lightweight 3D note highway renderer (shared by the Highway and Studio views)
 *
 * Per-frame cost is kept tiny:
 *  - Static scenery (deck, string lanes, hit line, receptors, string names) is rendered once into
 *    an offscreen layer and blitted with a single drawImage().
 *  - Notes and beats are sorted once in setData(); each frame finds the visible window with a
 *    binary search and walks it far-to-near without sorting, Sets, or allocations.
 *  - The backing store matches the canvas' CSS size times a device-pixel-ratio cap chosen by the
 *    FrameGovernor (sharp on HiDPI, cheap on constrained machines), and low-detail mode skips
 *    glows, gradients and far-away labels.
 *  - Loop mode draws the next pass's notes approaching near the loop end.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const DEFAULT_LANE_COLORS = ["#e5484d", "#f5c542", "#3b82f6", "#f97316", "#22c55e", "#a855f7"];
  const NOTE_LABELS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const FONT_CACHE = {};

  function font(weight, px) {
    const key = weight + ":" + px;
    if (!FONT_CACHE[key]) {
      FONT_CACHE[key] = weight + " " + px + "px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";
    }
    return FONT_CACHE[key];
  }

  function pitchLabel(pitch) {
    return NOTE_LABELS[pitch % 12] + (Math.floor(pitch / 12) - 1);
  }

  /** First index i with arr[i][key] >= value (arr sorted ascending by key). */
  function lowerBound(arr, key, value) {
    let lo = 0;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (arr[mid][key] < value) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    return lo;
  }

  class HighwayRenderer {
    constructor(canvas, options) {
      const opts = options || {};
      this.canvas = canvas;
      this.ctx = canvas && canvas.getContext ? canvas.getContext("2d") : null;
      this.governor = opts.governor || null;
      this.lookaheadSec = opts.lookaheadSec || 2.4;
      this.notes = [];
      this.beats = [];
      this.maxDur = 0;
      this.stringCount = 6;
      this.laneColors = DEFAULT_LANE_COLORS;
      this.openNotes = [];
      this.loopSec = 0;
      this.emptyMessage = "";
      this.cssW = 0;
      this.cssH = 0;
      this.dpr = 1;
      this._static = null;
      this._staticKey = "";
      this.lastFrame = { notesDrawn: 0, beatsDrawn: 0 };
    }

    /**
     * notes: chart-style [{time_sec, duration_sec, string_index, fret, pitch, chord_id, chord_name}]
     * beats: [{time_sec, is_downbeat, measure}]; tuning: {string_count, lane_colors, open_notes}
     * loopSec: > 0 to draw the loop's next pass ahead of the loop end.
     */
    setData(data) {
      const d = data || {};
      this.notes = (d.notes || []).slice().sort((a, b) => a.time_sec - b.time_sec || a.string_index - b.string_index);
      this.beats = (d.beats || []).slice().sort((a, b) => a.time_sec - b.time_sec);
      this.maxDur = this.notes.reduce((m, n) => Math.max(m, n.duration_sec || 0), 0);
      const tuning = d.tuning || {};
      this.stringCount = tuning.string_count || 6;
      this.laneColors = tuning.lane_colors || DEFAULT_LANE_COLORS;
      this.openNotes = tuning.open_notes || [];
      this.loopSec = d.loopSec > 0 ? d.loopSec : 0;
      this.emptyMessage = d.emptyMessage || "";
      this._staticKey = "";
    }

    _pixelRatio() {
      const cap = this.governor ? this.governor.pixelRatioCap : 2;
      return Math.max(1, Math.min(cap, global.devicePixelRatio || 1));
    }

    /** Match the backing store to the element's CSS size (call on layout changes). */
    resize() {
      if (!this.canvas) {
        return false;
      }
      const cssW = Math.max(1, Math.round(this.canvas.clientWidth || this.canvas.width || 1));
      const cssH = Math.max(1, Math.round(this.canvas.clientHeight || this.canvas.height || 1));
      const dpr = this._pixelRatio();
      if (cssW === this.cssW && cssH === this.cssH && dpr === this.dpr) {
        return false;
      }
      this.cssW = cssW;
      this.cssH = cssH;
      this.dpr = dpr;
      this.canvas.width = Math.round(cssW * dpr);
      this.canvas.height = Math.round(cssH * dpr);
      this._staticKey = "";
      return true;
    }

    _geometry() {
      const W = this.cssW;
      const H = this.cssH;
      return {
        W: W,
        H: H,
        cx: W * 0.5,
        horizonY: H * 0.12,
        hitY: H * 0.84,
        topHalfW: W * 0.13,
        bottomHalfW: Math.min(W * 0.42, H * 0.95),
      };
    }

    project(z, g) {
      const clamped = Math.max(-0.08, Math.min(1.05, z));
      const p = 1.0 - Math.pow(Math.max(0, clamped), 0.72);
      const halfW = g.topHalfW + p * (g.bottomHalfW - g.topHalfW);
      return { y: g.horizonY + p * (g.hitY - g.horizonY), halfW: halfW, scale: halfW / g.bottomHalfW };
    }

    _ensureStatic(g, lowDetail) {
      const key = [this.cssW, this.cssH, this.dpr, this.stringCount, this.laneColors.join(), this.openNotes.join(), lowDetail].join("|");
      if (key === this._staticKey && this._static) {
        return;
      }
      this._staticKey = key;
      const doc = global.document;
      let layer = null;
      if (typeof global.OffscreenCanvas === "function") {
        layer = new global.OffscreenCanvas(this.canvas.width, this.canvas.height);
      } else if (doc && doc.createElement) {
        layer = doc.createElement("canvas");
        layer.width = this.canvas.width;
        layer.height = this.canvas.height;
      }
      if (!layer) {
        this._static = null;
        return;
      }
      const ctx = layer.getContext("2d");
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      const bottomW = g.bottomHalfW * 1.06;

      ctx.beginPath();
      ctx.moveTo(g.cx - g.topHalfW, g.horizonY);
      ctx.lineTo(g.cx + g.topHalfW, g.horizonY);
      ctx.lineTo(g.cx + bottomW, g.H);
      ctx.lineTo(g.cx - bottomW, g.H);
      ctx.closePath();
      if (lowDetail) {
        ctx.fillStyle = "#121a29";
      } else {
        const grad = ctx.createLinearGradient(0, g.horizonY, 0, g.H);
        grad.addColorStop(0, "#0e1522");
        grad.addColorStop(0.55, "#151f31");
        grad.addColorStop(1, "#0d1320");
        ctx.fillStyle = grad;
      }
      ctx.fill();
      ctx.strokeStyle = "#334466";
      ctx.lineWidth = 2;
      ctx.stroke();

      for (let s = 0; s < this.stringCount; s += 1) {
        const frac = (s + 0.5) / this.stringCount;
        ctx.beginPath();
        ctx.moveTo(g.cx - g.topHalfW + frac * g.topHalfW * 2, g.horizonY);
        ctx.lineTo(g.cx - g.bottomHalfW + frac * g.bottomHalfW * 2, g.H);
        ctx.strokeStyle = this.laneColors[s] || "#38bdf8";
        ctx.globalAlpha = 0.5;
        ctx.lineWidth = Math.max(1.2, 3.6 - s * 0.4);
        ctx.stroke();
        ctx.globalAlpha = 1;
      }

      ctx.beginPath();
      ctx.moveTo(g.cx - g.bottomHalfW, g.hitY);
      ctx.lineTo(g.cx + g.bottomHalfW, g.hitY);
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 3;
      ctx.stroke();

      const padR = Math.max(7, Math.min(13, g.bottomHalfW / this.stringCount / 3.2));
      ctx.textAlign = "center";
      ctx.font = font(700, Math.max(9, Math.round(padR * 0.85)));
      for (let s = 0; s < this.stringCount; s += 1) {
        const x = g.cx - g.bottomHalfW + ((s + 0.5) / this.stringCount) * g.bottomHalfW * 2;
        ctx.beginPath();
        ctx.arc(x, g.hitY, padR, 0, Math.PI * 2);
        ctx.fillStyle = "#0c121d";
        ctx.fill();
        ctx.strokeStyle = this.laneColors[s] || "#38bdf8";
        ctx.lineWidth = 2.2;
        ctx.stroke();
        ctx.fillStyle = "#cbd5e1";
        ctx.fillText(this.openNotes[s] || String(s + 1), x, g.hitY + padR + 14);
      }
      this._static = layer;
    }

    /** Draw one frame at playback time t (seconds). */
    draw(t, options) {
      if (!this.ctx) {
        return;
      }
      if (this.cssW === 0) {
        this.resize();
      }
      const opts = options || {};
      const lowDetail = Boolean(this.governor && this.governor.lowDetail);
      const ctx = this.ctx;
      const g = this._geometry();
      const lookahead = opts.lookaheadSec || this.lookaheadSec;

      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
      this._ensureStatic(g, lowDetail);
      if (this._static) {
        ctx.drawImage(this._static, 0, 0);
      }
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);

      let beatsDrawn = this._drawBeats(ctx, g, t, lookahead, 0, lowDetail);
      let notesDrawn = 0;
      if (this.loopSec > 0 && t + lookahead > this.loopSec) {
        // Next pass first (farther away), then the current pass on top.
        beatsDrawn += this._drawBeats(ctx, g, t - this.loopSec, lookahead, 0, lowDetail);
        notesDrawn += this._drawNotes(ctx, g, t - this.loopSec, lookahead, opts, lowDetail);
      }
      notesDrawn += this._drawNotes(ctx, g, t, lookahead, opts, lowDetail);

      if (this.notes.length === 0 && this.emptyMessage) {
        ctx.fillStyle = "rgba(168, 181, 201, 0.8)";
        ctx.font = font(600, 13);
        ctx.textAlign = "center";
        ctx.fillText(this.emptyMessage, g.cx, g.horizonY + (g.hitY - g.horizonY) * 0.45);
      }
      this.lastFrame = { notesDrawn: notesDrawn, beatsDrawn: beatsDrawn };
    }

    _drawBeats(ctx, g, t, lookahead, _offset, lowDetail) {
      const beats = this.beats;
      let drawn = 0;
      for (let i = lowerBound(beats, "time_sec", t - 0.15); i < beats.length; i += 1) {
        const beat = beats[i];
        const dt = beat.time_sec - t;
        if (dt > lookahead) {
          break;
        }
        const proj = this.project(dt / lookahead, g);
        ctx.beginPath();
        ctx.moveTo(g.cx - proj.halfW, proj.y);
        ctx.lineTo(g.cx + proj.halfW, proj.y);
        ctx.strokeStyle = beat.is_downbeat ? "rgba(241, 245, 249, 0.42)" : "rgba(148, 163, 184, 0.15)";
        ctx.lineWidth = beat.is_downbeat ? 2 : 1;
        ctx.stroke();
        if (beat.is_downbeat && !lowDetail && beat.measure !== undefined) {
          ctx.fillStyle = "rgba(168, 181, 201, 0.7)";
          ctx.font = font(600, Math.max(9, Math.round(12 * proj.scale)));
          ctx.textAlign = "right";
          ctx.fillText("M" + beat.measure, g.cx - proj.halfW - 8, proj.y + 4);
        }
        drawn += 1;
      }
      return drawn;
    }

    _drawNotes(ctx, g, t, lookahead, opts, lowDetail) {
      const notes = this.notes;
      if (notes.length === 0) {
        return 0;
      }
      const first = lowerBound(notes, "time_sec", t - 0.1 - this.maxDur);
      const last = lowerBound(notes, "time_sec", t + lookahead) - 1;
      const stringCount = this.stringCount;
      let drawn = 0;
      let lastChord = null;
      // Gems are batched into one Path2D per lane (+ one for hit gems): 2 draw calls per lane
      // instead of 2 per note. Labels are drawn afterwards, on top.
      const batched = typeof global.Path2D === "function";
      const lanePaths = batched ? [] : null;
      const hitPath = batched ? new global.Path2D() : null;
      const labels = this._labels || (this._labels = []);
      let labelCount = 0;

      // Far-to-near so nearer gems overlap farther ones.
      for (let i = last; i >= first; i -= 1) {
        const n = notes[i];
        const dtStart = n.time_sec - t;
        const dtEnd = dtStart + (n.duration_sec || 0);
        if (dtEnd < -0.1) {
          continue;
        }
        const color = this.laneColors[n.string_index] || "#38bdf8";
        const laneFrac = (n.string_index + 0.5) / stringCount;

        if (n.duration_sec >= 0.35) {
          const z0 = Math.max(0, dtStart / lookahead);
          const z1 = Math.min(1, dtEnd / lookahead);
          if (z1 > z0) {
            const p0 = this.project(z0, g);
            const p1 = this.project(z1, g);
            ctx.beginPath();
            ctx.moveTo(g.cx - p0.halfW + laneFrac * p0.halfW * 2, p0.y);
            ctx.lineTo(g.cx - p1.halfW + laneFrac * p1.halfW * 2, p1.y);
            ctx.strokeStyle = color;
            ctx.globalAlpha = 0.6;
            ctx.lineWidth = Math.max(3, 12 * p0.scale);
            ctx.lineCap = "round";
            ctx.stroke();
            ctx.globalAlpha = 1;
          }
        }
        if (dtStart < -0.1) {
          continue;
        }

        const proj = this.project(dtStart / lookahead, g);
        const x = g.cx - proj.halfW + laneFrac * proj.halfW * 2;
        const isHit = Math.abs(dtStart) <= 0.075;

        if (n.chord_id && n.chord_id !== lastChord) {
          lastChord = n.chord_id;
          ctx.beginPath();
          ctx.moveTo(g.cx - proj.halfW * 0.92, proj.y);
          ctx.lineTo(g.cx + proj.halfW * 0.92, proj.y);
          ctx.strokeStyle = "rgba(56, 189, 248, 0.34)";
          ctx.lineWidth = Math.max(2, 5 * proj.scale);
          ctx.stroke();
          if (n.chord_name && (!lowDetail || proj.scale > 0.5)) {
            ctx.fillStyle = "#38bdf8";
            ctx.font = font(700, Math.max(10, Math.round(14 * proj.scale)));
            ctx.textAlign = "left";
            ctx.fillText(n.chord_name, g.cx + proj.halfW + 10, proj.y + 4);
          }
        }

        // Same proportions as the v1 highway: a gem spans ~28% of its lane at the hit line.
        const laneW = (2 * g.bottomHalfW) / stringCount;
        const gemW = Math.max(12, laneW * 0.28 * proj.scale);
        const gemH = Math.max(8, gemW * 0.55);
        if (isHit && !lowDetail) {
          ctx.beginPath();
          ctx.arc(x, proj.y, gemW * 0.72, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(255, 255, 255, 0.3)";
          ctx.fill();
        }
        let target = ctx;
        if (batched) {
          const lane = n.string_index;
          target = lanePaths[lane] || (lanePaths[lane] = new global.Path2D());
        } else {
          ctx.beginPath();
        }
        this._gemShape(target, n.fret === 0, x, proj.y, gemW, gemH, proj.scale);
        if (isHit && hitPath) {
          this._gemShape(hitPath, n.fret === 0, x, proj.y, gemW, gemH, proj.scale);
        }
        if (!batched) {
          ctx.fillStyle = color;
          ctx.strokeStyle = isHit ? "#ffffff" : "#0b0e14";
          ctx.lineWidth = isHit ? 2.5 : 1.5;
          ctx.fill();
          ctx.stroke();
        }

        if (!lowDetail || proj.scale > 0.42) {
          const slot = labels[labelCount] || (labels[labelCount] = { text: "", x: 0, y: 0, size: 0 });
          slot.text = opts.showNoteNames ? pitchLabel(n.pitch) : String(n.fret);
          slot.x = x;
          slot.y = proj.y + 0.5;
          slot.size = Math.max(8, Math.round(gemH * 0.62));
          labelCount += 1;
        }
        drawn += 1;
      }

      if (batched) {
        ctx.lineWidth = 1.5;
        ctx.strokeStyle = "#0b0e14";
        for (let lane = 0; lane < lanePaths.length; lane += 1) {
          if (lanePaths[lane]) {
            ctx.fillStyle = this.laneColors[lane] || "#38bdf8";
            ctx.fill(lanePaths[lane]);
            ctx.stroke(lanePaths[lane]);
          }
        }
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke(hitPath);
      }
      if (labelCount > 0) {
        ctx.fillStyle = "#080c12";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        let currentSize = -1;
        for (let i = 0; i < labelCount; i += 1) {
          const label = labels[i];
          if (label.size !== currentSize) {
            currentSize = label.size;
            ctx.font = font(800, currentSize);
          }
          ctx.fillText(label.text, label.x, label.y);
        }
        ctx.textBaseline = "alphabetic";
      }
      return drawn;
    }

    _gemShape(target, open, x, y, gemW, gemH, scale) {
      if (open) {
        const barW = gemW * 1.45;
        const barH = Math.max(6, gemH * 0.62);
        target.rect(x - barW / 2, y - barH / 2, barW, barH);
      } else if (target.roundRect) {
        target.roundRect(x - gemW / 2, y - gemH / 2, gemW, gemH, Math.max(3, 6 * scale));
      } else {
        target.rect(x - gemW / 2, y - gemH / 2, gemW, gemH);
      }
    }
  }

  RSDaw.HighwayRenderer = HighwayRenderer;
  RSDaw.highwayLowerBound = lowerBound;
  RSDaw.pitchLabel = pitchLabel;
})(typeof window !== "undefined" ? window : globalThis);
