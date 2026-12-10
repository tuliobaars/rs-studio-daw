/* RS Studio DAW — Exact swing/grid quantizer (bit-for-bit port of rs_daw/quantize.py)
 *
 * The Studio's live swing/quantize sliders preview with this module; "Apply" commits through the
 * server. Both must agree exactly, so grid math uses BigInt rationals and mirrors Python's
 * Fraction.limit_denominator(10000), bar-relative swing grid, half-up rounding, overlap repair,
 * and LoopSession.quantize_track's wrap/normalize steps. Parity is verified by the test suite.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  const GRID_RE = /^1\/(1|2|4|8|16|32|64)(t?)$/i;
  const SUPPORTED_GRIDS = ["1/4", "1/8", "1/16", "1/32", "1/4T", "1/8T", "1/16T"];
  const MAX_DEN = 10000n;

  // -- BigInt rationals ----------------------------------------------------------------------
  function bigAbs(a) {
    return a < 0n ? -a : a;
  }

  function gcd(a, b) {
    a = bigAbs(a);
    b = bigAbs(b);
    while (b !== 0n) {
      const t = a % b;
      a = b;
      b = t;
    }
    return a;
  }

  /** Floor division for BigInt (JS `/` truncates toward zero; Python `//` floors). */
  function floorDiv(a, b) {
    const q = a / b;
    return (a % b !== 0n && (a < 0n) !== (b < 0n)) ? q - 1n : q;
  }

  class Q {
    constructor(n, d) {
      let num = BigInt(n);
      let den = d === undefined ? 1n : BigInt(d);
      if (den === 0n) {
        throw new RangeError("zero denominator");
      }
      if (den < 0n) {
        num = -num;
        den = -den;
      }
      const g = gcd(num, den) || 1n;
      this.n = num / g;
      this.d = den / g;
    }
    add(o) { return new Q(this.n * o.d + o.n * this.d, this.d * o.d); }
    sub(o) { return new Q(this.n * o.d - o.n * this.d, this.d * o.d); }
    mul(o) { return new Q(this.n * o.n, this.d * o.d); }
    div(o) { return new Q(this.n * o.d, this.d * o.n); }
    cmp(o) {
      const lhs = this.n * o.d;
      const rhs = o.n * this.d;
      return lhs < rhs ? -1 : lhs > rhs ? 1 : 0;
    }
    abs() { return new Q(bigAbs(this.n), this.d); }
    floor() { return floorDiv(this.n, this.d); }
    isZero() { return this.n === 0n; }
    toNumber() { return Number(this.n) / Number(this.d); }
  }

  const ZERO = new Q(0);
  const HALF = new Q(1, 2);

  /** Exact rational value of a JS double (every finite double is a dyadic rational). */
  function floatToQ(x) {
    if (!Number.isFinite(x)) {
      throw new RangeError("non-finite number");
    }
    if (Number.isInteger(x)) {
      return new Q(BigInt(x));
    }
    let scaled = x;
    let exp = 0n;
    while (!Number.isInteger(scaled)) {
      scaled *= 2;
      exp += 1n;
    }
    return new Q(BigInt(scaled), 1n << exp);
  }

  /** Port of CPython's Fraction.limit_denominator (3.12). */
  function limitDenominator(q, maxDen) {
    const maxD = BigInt(maxDen);
    if (q.d <= maxD) {
      return q;
    }
    let p0 = 0n;
    let q0 = 1n;
    let p1 = 1n;
    let q1 = 0n;
    let n = q.n;
    let d = q.d;
    for (;;) {
      const a = floorDiv(n, d);
      const q2 = q0 + a * q1;
      if (q2 > maxD) {
        break;
      }
      const np1 = p0 + a * p1;
      p0 = p1;
      q0 = q1;
      p1 = np1;
      q1 = q2;
      const nd = n - a * d;
      n = d;
      d = nd;
    }
    const k = floorDiv(maxD - q0, q1);
    if (2n * d * (q0 + k * q1) <= q.d) {
      return new Q(p1, q1);
    }
    return new Q(p0 + k * p1, q0 + k * q1);
  }

  /** Mirror of rs_daw.quantize._to_fraction for JSON numbers. */
  function toFraction(value) {
    if (value instanceof Q) {
      return value;
    }
    const x = Number(value);
    if (Number.isInteger(x)) {
      return new Q(BigInt(x));
    }
    return limitDenominator(floatToQ(x), MAX_DEN);
  }

  /** Half-up rounding to an integer (BigInt). */
  function roundHalfUp(q) {
    return q.add(HALF).floor();
  }

  function parseGrid(grid, ticksPerBeat) {
    const m = GRID_RE.exec(String(grid || "").trim());
    if (!m) {
      throw new RangeError("Unsupported grid " + grid);
    }
    let step = new Q(4 * ticksPerBeat, Number(m[1]));
    if (m[2]) {
      step = step.mul(new Q(2, 3));
    }
    return step;
  }

  function normalizeTimeSignatures(list) {
    const sigs = (list || [])
      .map((ts) => ({
        tick: Number(ts.tick) || 0,
        numerator: Number(ts.numerator) || 4,
        denominator: Number(ts.denominator) || 4,
      }))
      .sort((a, b) => a.tick - b.tick);
    if (sigs.length === 0 || sigs[0].tick > 0) {
      sigs.unshift({ tick: 0, numerator: 4, denominator: 4 });
    }
    return sigs;
  }

  // -- grid ----------------------------------------------------------------------------------
  class GrooveGrid {
    constructor(ticksPerBeat, timeSignatures, grid, swing) {
      this.ticksPerBeat = ticksPerBeat;
      this.grid = grid;
      this.step = parseGrid(grid, ticksPerBeat);
      this.swing = toFraction(swing === undefined ? 0.5 : swing);
      if (this.swing.cmp(new Q(1, 2)) < 0 || this.swing.cmp(new Q(3, 4)) > 0) {
        throw new RangeError("swing must be within [0.5, 0.75]");
      }
      this.swingOffset = this.swing.mul(new Q(2)).sub(new Q(1)).mul(this.step);
      const sigs = normalizeTimeSignatures(timeSignatures);
      this.segments = [];
      for (let i = 0; i < sigs.length; i += 1) {
        const ts = sigs[i];
        if (i + 1 < sigs.length && sigs[i + 1].tick === ts.tick) {
          continue;
        }
        const barLen = new Q(ts.numerator * 4 * ticksPerBeat, ts.denominator);
        let next = null;
        for (let j = i + 1; j < sigs.length; j += 1) {
          if (sigs[j].tick > ts.tick) {
            next = new Q(sigs[j].tick);
            break;
          }
        }
        this.segments.push({ start: new Q(ts.tick), barLen: barLen, end: next });
      }
    }

    barBounds(tick) {
      const t = tick instanceof Q ? tick : new Q(tick);
      let seg = this.segments[0];
      for (let i = 0; i < this.segments.length; i += 1) {
        if (this.segments[i].start.cmp(t) <= 0) {
          seg = this.segments[i];
        } else {
          break;
        }
      }
      const barIndex = t.cmp(seg.start) >= 0 ? t.sub(seg.start).div(seg.barLen).floor() : 0n;
      const barStart = seg.start.add(seg.barLen.mul(new Q(barIndex)));
      let barEnd = barStart.add(seg.barLen);
      if (seg.end !== null && barEnd.cmp(seg.end) > 0) {
        barEnd = seg.end;
      }
      return [barStart, barEnd];
    }

    point(barStart, barEnd, k) {
      const kq = new Q(k);
      let pos = barStart.add(kq.mul(this.step));
      if (
        k % 2n === 1n &&
        !this.swingOffset.isZero() &&
        barStart.add(new Q(k + 1n).mul(this.step)).cmp(barEnd) <= 0
      ) {
        pos = pos.add(this.swingOffset);
      }
      return pos;
    }

    nearestLine(tick) {
      const t = tick instanceof Q ? tick : new Q(tick);
      const bounds = this.barBounds(t);
      const barStart = bounds[0];
      const barEnd = bounds[1];
      const k0 = t.sub(barStart).div(this.step).floor();
      const candidates = [barEnd];
      for (let k = k0 - 1n; k < k0 + 3n; k += 1n) {
        if (k >= 0n && barStart.add(new Q(k).mul(this.step)).cmp(barEnd) < 0) {
          candidates.push(this.point(barStart, barEnd, k));
        }
      }
      let best = candidates[0];
      let bestDist = best.sub(t).abs();
      for (let i = 1; i < candidates.length; i += 1) {
        const c = candidates[i];
        const dist = c.sub(t).abs();
        const byDist = dist.cmp(bestDist);
        if (byDist < 0 || (byDist === 0 && c.cmp(best) < 0)) {
          best = c;
          bestDist = dist;
        }
      }
      return best;
    }

    /** Rounded grid-line ticks in [startTick, endTick) — for drawing piano-roll/lane grids. */
    lines(startTick, endTick) {
      const out = [];
      let t = new Q(Math.max(0, startTick));
      const end = new Q(endTick);
      let guard = 0;
      while (t.cmp(end) < 0 && guard < 100000) {
        const bounds = this.barBounds(t);
        for (let k = 0n; bounds[0].add(new Q(k).mul(this.step)).cmp(bounds[1]) < 0; k += 1n) {
          const p = this.point(bounds[0], bounds[1], k);
          if (p.cmp(new Q(startTick)) >= 0 && p.cmp(end) < 0) {
            out.push(Number(roundHalfUp(p)));
          }
          guard += 1;
        }
        t = bounds[1];
      }
      return out;
    }
  }

  // -- quantize (mirror of _SpanQuantizer + quantize_notes) ------------------------------------
  function normalizeSettings(settings) {
    const s = settings || {};
    return {
      grid: s.grid || "1/16",
      swing: s.swing === undefined ? 0.5 : s.swing,
      strength: s.strength === undefined ? 1.0 : s.strength,
      window: s.window === undefined ? 1.0 : s.window,
      quantize_ends: Boolean(s.quantize_ends),
      resolve_overlaps: s.resolve_overlaps === undefined ? true : Boolean(s.resolve_overlaps),
    };
  }

  /**
   * Quantize spans {pitch, velocity, start, end, channel, order} (ticks, integers) in place-free
   * fashion. Mirrors rs_daw.quantize.quantize_notes; returns {notes, report}.
   */
  function quantizeNotes(notes, settings, ticksPerBeat, timeSignatures) {
    const cfg = normalizeSettings(settings);
    const grid = new GrooveGrid(ticksPerBeat, timeSignatures, cfg.grid, cfg.swing);
    const strength = toFraction(cfg.strength);
    const catchRange = toFraction(cfg.window).mul(grid.step);
    const report = { notes_total: 0, notes_captured: 0, notes_moved: 0, notes_merged: 0, notes_truncated: 0 };

    function snap(tick) {
      const t = new Q(tick);
      const delta = grid.nearestLine(t).sub(t);
      if (delta.abs().cmp(catchRange) > 0) {
        return [tick, false];
      }
      return [tick + Number(roundHalfUp(strength.mul(delta))), true];
    }

    const spans = notes.map((n, i) => ({
      pitch: n.pitch,
      velocity: n.velocity,
      start: n.start,
      end: n.end,
      channel: n.channel || 0,
      order: i,
      src: n,
      dropped: false,
    }));

    for (let i = 0; i < spans.length; i += 1) {
      const span = spans[i];
      report.notes_total += 1;
      const snapped = snap(span.start);
      const newStart = snapped[0];
      if (snapped[1]) {
        report.notes_captured += 1;
      }
      let newEnd = span.end;
      if (span.end !== null && span.end !== undefined) {
        if (cfg.quantize_ends) {
          let snappedEnd = snap(span.end)[0];
          if (snappedEnd <= newStart) {
            snappedEnd = newStart + Math.max(1, Number(roundHalfUp(grid.step)));
          }
          newEnd = snappedEnd;
        } else {
          newEnd = newStart + (span.end - span.start);
        }
      }
      if (newStart !== span.start || newEnd !== span.end) {
        report.notes_moved += 1;
      }
      span.start = newStart;
      span.end = newEnd;
    }

    if (cfg.resolve_overlaps) {
      const groups = new Map();
      spans.forEach((span) => {
        if (span.end === null || span.end === undefined) {
          return;
        }
        const key = span.channel + ":" + span.pitch;
        if (!groups.has(key)) {
          groups.set(key, []);
        }
        groups.get(key).push(span);
      });
      groups.forEach((group) => {
        group.sort((a, b) => a.start - b.start || a.order - b.order);
        let prev = null;
        group.forEach((cur) => {
          if (prev !== null) {
            if (cur.start === prev.start) {
              prev.end = Math.max(prev.end, cur.end);
              prev.velocity = Math.max(prev.velocity, cur.velocity);
              cur.dropped = true;
              report.notes_merged += 1;
              return;
            }
            if (cur.start < prev.end) {
              prev.end = cur.start;
              report.notes_truncated += 1;
            }
          }
          prev = cur;
        });
      });
    }

    const out = spans
      .filter((span) => !span.dropped)
      .map((span) => ({
        pitch: span.pitch,
        velocity: span.velocity,
        start: span.start,
        end: span.end === null || span.end === undefined ? span.start : span.end,
        channel: span.channel,
        order: span.src.order === undefined ? span.order : span.src.order,
      }));
    out.sort((a, b) => a.start - b.start || a.pitch - b.pitch || a.channel - b.channel || a.order - b.order);
    return { notes: out, report: report };
  }

  /**
   * Preview LoopSession.quantize_track: session notes {pitch, start_tick, duration_ticks,
   * velocity, take_id} -> the notes the server will store after "Apply".
   */
  function quantizeTrackPreview(trackNotes, settings, session, channel) {
    const tpb = session.ticks_per_beat;
    const ts = [{ tick: 0, numerator: session.time_signature[0], denominator: session.time_signature[1] }];
    const loopTicks = session.loop_ticks;
    // Non-destructive, like LoopSession.quantize_track: always quantize from the raw
    // (as-played) timing, and carry the raw timing through unchanged.
    const rawStart = (n) => (n.raw_start_tick != null ? n.raw_start_tick : n.start_tick);
    const rawDur = (n) => (n.raw_duration_ticks != null ? n.raw_duration_ticks : n.duration_ticks);
    const spans = trackNotes.map((n, idx) => ({
      pitch: n.pitch,
      velocity: n.velocity,
      start: rawStart(n),
      end: rawStart(n) + rawDur(n),
      channel: channel || 0,
      order: idx,
    }));
    const result = quantizeNotes(spans, settings, tpb, ts);
    const rebuilt = result.notes.map((q) => {
      const start = ((q.start % loopTicks) + loopTicks) % loopTicks;
      const dur = Math.max(1, Math.min(Math.max(1, q.end - q.start), loopTicks - start));
      const src = trackNotes[q.order];
      return {
        pitch: q.pitch,
        start_tick: start,
        duration_ticks: dur,
        velocity: q.velocity,
        take_id: src.take_id,
        raw_start_tick: rawStart(src),
        raw_duration_ticks: rawDur(src),
      };
    });
    return normalizeSessionNotes(rebuilt);
  }

  /** Mirror of LoopSession.restore_timing: every note back on its raw timing. */
  function restoreTimingPreview(trackNotes) {
    return normalizeSessionNotes(
      trackNotes.map((n) => {
        const s = n.raw_start_tick != null ? n.raw_start_tick : n.start_tick;
        const d = n.raw_duration_ticks != null ? n.raw_duration_ticks : n.duration_ticks;
        return Object.assign({}, n, { start_tick: s, duration_ticks: d, raw_start_tick: s, raw_duration_ticks: d });
      })
    );
  }

  /** True if any note plays away from its raw timing (a quantize is applied). */
  function isQuantized(trackNotes) {
    return trackNotes.some(
      (n) =>
        (n.raw_start_tick != null && n.raw_start_tick !== n.start_tick) ||
        (n.raw_duration_ticks != null && n.raw_duration_ticks !== n.duration_ticks)
    );
  }

  /** Mirror of LoopSession._normalize: later notes win at (pitch, start); same-pitch overlaps truncate. */
  function normalizeSessionNotes(notes) {
    const byKey = new Map();
    notes.forEach((n) => {
      byKey.set(n.pitch + ":" + n.start_tick, Object.assign({}, n));
    });
    const ordered = Array.from(byKey.values()).sort((a, b) => a.start_tick - b.start_tick || a.pitch - b.pitch);
    const lastByPitch = new Map();
    ordered.forEach((n) => {
      const prev = lastByPitch.get(n.pitch);
      if (prev && prev.start_tick + prev.duration_ticks > n.start_tick) {
        prev.duration_ticks = n.start_tick - prev.start_tick;
      }
      lastByPitch.set(n.pitch, n);
    });
    return ordered;
  }

  function gridLines(ticksPerBeat, timeSignatures, startTick, endTick, grid, swing) {
    return new GrooveGrid(ticksPerBeat, timeSignatures, grid, swing).lines(startTick, endTick);
  }

  RSDaw.Groove = {
    SUPPORTED_GRIDS: SUPPORTED_GRIDS,
    Q: Q,
    GrooveGrid: GrooveGrid,
    floatToQ: floatToQ,
    limitDenominator: limitDenominator,
    toFraction: toFraction,
    parseGrid: parseGrid,
    quantizeNotes: quantizeNotes,
    quantizeTrackPreview: quantizeTrackPreview,
    restoreTimingPreview: restoreTimingPreview,
    isQuantized: isQuantized,
    normalizeSessionNotes: normalizeSessionNotes,
    gridLines: gridLines,
  };
})(typeof window !== "undefined" ? window : globalThis);
