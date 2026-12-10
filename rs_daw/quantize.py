"""Swing / grid quantizer for MIDI notes and Standard MIDI Files.

All grid math is performed with exact ``fractions.Fraction`` tick arithmetic and only
rounded (half-up) at the very end, so results are deterministic, platform-independent,
and idempotent (quantizing already-quantized material at full strength is a no-op).

Concepts
--------
* **Grid** — a note value such as ``"1/16"`` or a triplet ``"1/8T"``. One grid *step*
  is ``ticks_per_beat * 4 / denominator`` ticks (x 2/3 for triplets).
* **Bar-relative grid** — grid lines restart at every bar line derived from the tempo
  map's time signatures, so odd meters (7/8, 5/4) and mid-song meter changes stay
  musically aligned and swing pairs never straddle a bar line.
* **Swing** — MPC-style ratio in ``[0.5, 0.75]``. Grid steps are grouped in pairs; the
  second (odd) step of each complete pair is delayed to ``pair_start + swing * 2 * step``.
  ``0.5`` is straight, ``2/3`` is a triplet shuffle, ``0.75`` is a dotted feel.
* **Strength** — fraction ``[0, 1]`` of the distance to the grid line a note is moved.
* **Window** — catch range ``[0, 1]`` as a fraction of one grid step; notes further than
  ``window * step`` from their nearest grid line are left untouched. ``1.0`` catches all.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fractions import Fraction

from rs_daw.midi import (
    STATUS_NOTE_OFF,
    STATUS_NOTE_ON,
    ChannelEvent,
    MidiEvent,
    MidiFile,
    MidiNote,
    MidiTrack,
    TempoMap,
)

GRID_RE = re.compile(r"^1/(1|2|4|8|16|32|64)(t?)$", re.IGNORECASE)
SUPPORTED_GRIDS: tuple[str, ...] = (
    "1/1",
    "1/2",
    "1/4",
    "1/8",
    "1/16",
    "1/32",
    "1/64",
    "1/2T",
    "1/4T",
    "1/8T",
    "1/16T",
    "1/32T",
)
MIN_SWING = Fraction(1, 2)
MAX_SWING = Fraction(3, 4)


def _to_fraction(value: float | Fraction) -> Fraction:
    """Convert user-facing floats into compact exact fractions (e.g. 0.6667 -> 2/3 tolerance)."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    return Fraction(value).limit_denominator(10_000)


def round_half_up(value: Fraction) -> int:
    """Deterministic half-up rounding (Python's round() uses banker's rounding)."""
    return math.floor(value + Fraction(1, 2))


def parse_grid(grid: str, ticks_per_beat: int) -> Fraction:
    """Return the exact tick length of one grid step for a note-value string.

    >>> parse_grid("1/16", 480)
    Fraction(120, 1)
    >>> parse_grid("1/8T", 480)
    Fraction(160, 1)
    """
    if ticks_per_beat <= 0:
        raise ValueError(f"ticks_per_beat must be positive, got {ticks_per_beat}")
    match = GRID_RE.match(grid.strip())
    if not match:
        raise ValueError(f"Unsupported grid {grid!r}. Supported: {', '.join(SUPPORTED_GRIDS)}")
    denominator = int(match.group(1))
    step = Fraction(4 * ticks_per_beat, denominator)
    if match.group(2):
        step *= Fraction(2, 3)
    return step


@dataclass(frozen=True)
class QuantizeSettings:
    """User-facing quantize parameters (see module docstring for semantics)."""

    grid: str = "1/16"
    swing: float = 0.5
    strength: float = 1.0
    window: float = 1.0
    quantize_ends: bool = False
    resolve_overlaps: bool = True

    def __post_init__(self) -> None:
        if not GRID_RE.match(self.grid.strip()):
            raise ValueError(f"Unsupported grid {self.grid!r}. Supported: {', '.join(SUPPORTED_GRIDS)}")
        if not (MIN_SWING <= _to_fraction(self.swing) <= MAX_SWING):
            raise ValueError(f"swing must be within [0.5, 0.75] (50%..75%), got {self.swing}")
        if not (0.0 <= self.strength <= 1.0):
            raise ValueError(f"strength must be within [0, 1], got {self.strength}")
        if not (0.0 <= self.window <= 1.0):
            raise ValueError(f"window must be within [0, 1], got {self.window}")

    def to_dict(self) -> dict[str, object]:
        return {
            "grid": self.grid,
            "swing": self.swing,
            "strength": self.strength,
            "window": self.window,
            "quantize_ends": self.quantize_ends,
            "resolve_overlaps": self.resolve_overlaps,
        }


class GrooveGrid:
    """Bar-relative swing grid bound to a tempo map's time signatures."""

    def __init__(
        self,
        tempo_map: TempoMap,
        grid: str = "1/16",
        swing: float | Fraction = 0.5,
    ) -> None:
        self.ticks_per_beat = tempo_map.ticks_per_beat
        self.grid = grid
        self.step = parse_grid(grid, self.ticks_per_beat)
        self.swing = _to_fraction(swing)
        if not (MIN_SWING <= self.swing <= MAX_SWING):
            raise ValueError(f"swing must be within [0.5, 0.75], got {swing}")
        # Delay applied to the odd step of each complete pair.
        self.swing_offset = (2 * self.swing - 1) * self.step

        # Precompute meter segments: (segment_start_tick, bar_length_ticks, segment_end_tick|None)
        sigs = list(tempo_map.time_signatures)
        self._segments: list[tuple[Fraction, Fraction, Fraction | None]] = []
        for idx, ts in enumerate(sigs):
            if idx + 1 < len(sigs) and sigs[idx + 1].tick == ts.tick:
                continue  # later signature on same tick wins
            bar_len = Fraction(ts.numerator * 4 * self.ticks_per_beat, ts.denominator)
            nxt = next((Fraction(s.tick) for s in sigs[idx + 1 :] if s.tick > ts.tick), None)
            self._segments.append((Fraction(ts.tick), bar_len, nxt))

    # -- bar geometry -----------------------------------------------------------------
    def bar_bounds(self, tick: Fraction | int) -> tuple[Fraction, Fraction]:
        """Return (bar_start, bar_end) ticks of the bar containing ``tick``."""
        t = Fraction(tick)
        seg_start, bar_len, seg_end = self._segments[0]
        for seg in self._segments:
            if seg[0] <= t:
                seg_start, bar_len, seg_end = seg
            else:
                break
        bar_index = math.floor((t - seg_start) / bar_len) if t >= seg_start else 0
        bar_start = seg_start + bar_index * bar_len
        bar_end = bar_start + bar_len
        if seg_end is not None and bar_end > seg_end:
            bar_end = seg_end  # meter changed mid-bar: truncate the irregular bar
        return bar_start, bar_end

    def _point(self, bar_start: Fraction, bar_end: Fraction, k: int) -> Fraction:
        """Position of the k-th grid line in a bar (odd lines of complete pairs are swung)."""
        pos = bar_start + k * self.step
        if k % 2 == 1 and self.swing_offset and bar_start + (k + 1) * self.step <= bar_end:
            pos += self.swing_offset
        return pos

    def nearest_line(self, tick: Fraction | int) -> Fraction:
        """Return the exact nearest (swung) grid line; ties resolve to the earlier line."""
        t = Fraction(tick)
        bar_start, bar_end = self.bar_bounds(t)
        k0 = math.floor((t - bar_start) / self.step)
        candidates = [bar_end]
        for k in range(k0 - 1, k0 + 3):
            if k >= 0 and bar_start + k * self.step < bar_end:
                candidates.append(self._point(bar_start, bar_end, k))
        return min(candidates, key=lambda p: (abs(p - t), p))

    def lines(self, start_tick: int, end_tick: int) -> list[int]:
        """All grid lines (rounded ticks) in ``[start_tick, end_tick)`` — for piano-roll drawing."""
        out: list[int] = []
        t = Fraction(max(0, start_tick))
        end = Fraction(end_tick)
        while t < end:
            bar_start, bar_end = self.bar_bounds(t)
            k = 0
            while bar_start + k * self.step < bar_end:
                p = self._point(bar_start, bar_end, k)
                if start_tick <= p < end:
                    out.append(round_half_up(p))
                k += 1
            t = bar_end
        return out

    def warp(self, tick: Fraction | int) -> Fraction:
        """Piecewise-linear swing time-warp of an arbitrary (straight-feel) tick.

        Even grid lines are fixed points; the straight odd line maps onto its swung position,
        and everything in between is linearly stretched/compressed. Monotonic and continuous,
        so small performance offsets (e.g. strum staggers) survive the warp.
        """
        t = Fraction(tick)
        if not self.swing_offset:
            return t
        bar_start, bar_end = self.bar_bounds(t)
        pair_len = 2 * self.step
        pair_idx = math.floor((t - bar_start) / pair_len)
        pair_start = bar_start + pair_idx * pair_len
        if pair_start + pair_len > bar_end:
            return t  # incomplete trailing pair stays straight
        p = t - pair_start
        swung_mid = self.step + self.swing_offset
        if p <= self.step:
            return pair_start + p * swung_mid / self.step
        return pair_start + swung_mid + (p - self.step) * (pair_len - swung_mid) / self.step


def swing_warp_tick(tick: int, tempo_map: TempoMap, swing: float, grid: str = "1/8") -> int:
    """Convenience wrapper: swing-warp a single straight tick and round to an integer tick."""
    return round_half_up(GrooveGrid(tempo_map, grid=grid, swing=swing).warp(tick))


def grid_lines(tempo_map: TempoMap, start_tick: int, end_tick: int, grid: str = "1/16", swing: float = 0.5) -> list[int]:
    """Return swung grid-line ticks in ``[start_tick, end_tick)``."""
    return GrooveGrid(tempo_map, grid=grid, swing=swing).lines(start_tick, end_tick)


@dataclass
class QuantizeReport:
    """Statistics describing what a quantize pass changed."""

    settings: QuantizeSettings
    step_ticks: float
    notes_total: int = 0
    notes_captured: int = 0
    notes_moved: int = 0
    notes_merged: int = 0
    notes_truncated: int = 0
    shifts: list[int] = field(default_factory=list, repr=False)

    @property
    def mean_abs_shift_ticks(self) -> float:
        return (sum(abs(s) for s in self.shifts) / len(self.shifts)) if self.shifts else 0.0

    @property
    def max_abs_shift_ticks(self) -> int:
        return max((abs(s) for s in self.shifts), default=0)

    def to_dict(self) -> dict[str, object]:
        return {
            "settings": self.settings.to_dict(),
            "step_ticks": round(self.step_ticks, 4),
            "notes_total": self.notes_total,
            "notes_captured": self.notes_captured,
            "notes_moved": self.notes_moved,
            "notes_merged": self.notes_merged,
            "notes_truncated": self.notes_truncated,
            "mean_abs_shift_ticks": round(self.mean_abs_shift_ticks, 3),
            "max_abs_shift_ticks": self.max_abs_shift_ticks,
        }


@dataclass
class _Span:
    """Mutable working copy of one note during quantization."""

    channel: int
    pitch: int
    velocity: int
    start: int
    end: int | None  # None => dangling note-on without a matching note-off
    order: int
    payload: object = None
    dropped: bool = False


class _SpanQuantizer:
    def __init__(self, settings: QuantizeSettings, tempo_map: TempoMap) -> None:
        self.settings = settings
        self.grid = GrooveGrid(tempo_map, grid=settings.grid, swing=settings.swing)
        self.strength = _to_fraction(settings.strength)
        self.catch = _to_fraction(settings.window) * self.grid.step
        self.report = QuantizeReport(settings=settings, step_ticks=float(self.grid.step))

    def _snap(self, tick: int) -> tuple[int, bool]:
        target = self.grid.nearest_line(tick)
        delta = target - tick
        if abs(delta) > self.catch:
            return tick, False
        return tick + round_half_up(self.strength * delta), True

    def apply(self, spans: list[_Span]) -> None:
        rep = self.report
        for span in spans:
            rep.notes_total += 1
            new_start, captured = self._snap(span.start)
            if captured:
                rep.notes_captured += 1
            new_end = span.end
            if span.end is not None:
                if self.settings.quantize_ends:
                    snapped_end, _ = self._snap(span.end)
                    if snapped_end <= new_start:
                        snapped_end = new_start + max(1, round_half_up(self.grid.step))
                    new_end = snapped_end
                else:
                    new_end = new_start + (span.end - span.start)
            if new_start != span.start or new_end != span.end:
                rep.notes_moved += 1
            if captured:
                rep.shifts.append(new_start - span.start)
            span.start, span.end = new_start, new_end

        if self.settings.resolve_overlaps:
            self._resolve_overlaps(spans)

    def _resolve_overlaps(self, spans: list[_Span]) -> None:
        """Merge same-pitch notes snapped onto one tick; truncate same-pitch overlaps."""
        groups: dict[tuple[int, int], list[_Span]] = defaultdict(list)
        for span in spans:
            if span.end is not None:
                groups[(span.channel, span.pitch)].append(span)
        for group in groups.values():
            group.sort(key=lambda s: (s.start, s.order))
            prev: _Span | None = None
            for cur in group:
                if prev is not None and prev.end is not None and cur.end is not None:
                    if cur.start == prev.start:
                        prev.end = max(prev.end, cur.end)
                        prev.velocity = max(prev.velocity, cur.velocity)
                        cur.dropped = True
                        self.report.notes_merged += 1
                        continue
                    if cur.start < prev.end:
                        prev.end = cur.start
                        self.report.notes_truncated += 1
                prev = cur


def quantize_notes(
    notes: Sequence[MidiNote],
    tempo_map: TempoMap,
    settings: QuantizeSettings | None = None,
) -> tuple[list[MidiNote], QuantizeReport]:
    """Quantize in-memory ``MidiNote`` objects; seconds are recomputed from the tempo map."""
    settings = settings or QuantizeSettings()
    quantizer = _SpanQuantizer(settings, tempo_map)
    spans = [
        _Span(channel=n.channel, pitch=n.pitch, velocity=n.velocity, start=n.start_tick, end=n.end_tick, order=i, payload=n)
        for i, n in enumerate(notes)
    ]
    quantizer.apply(spans)
    out: list[MidiNote] = []
    for span in spans:
        if span.dropped:
            continue
        src: MidiNote = span.payload  # type: ignore[assignment]
        end = span.end if span.end is not None else span.start
        out.append(
            MidiNote(
                pitch=span.pitch,
                velocity=span.velocity,
                start_tick=span.start,
                end_tick=end,
                start_sec=tempo_map.tick_to_seconds(span.start),
                end_sec=tempo_map.tick_to_seconds(end),
                channel=span.channel,
                track_index=src.track_index,
            )
        )
    out.sort(key=lambda n: (n.start_tick, n.pitch, n.channel, n.track_index))
    return out, quantizer.report


def _is_note_off(ev: ChannelEvent) -> bool:
    return ev.status == STATUS_NOTE_OFF or (ev.status == STATUS_NOTE_ON and ev.data2 == 0)


def _quantize_track(
    track: MidiTrack,
    quantizer: _SpanQuantizer,
    exclude_channels: frozenset[int],
) -> MidiTrack:
    # Pair note-on/off events FIFO per (channel, pitch), mirroring MidiFile.extract_notes.
    order = sorted(range(len(track.events)), key=lambda i: track.events[i].tick)
    active: dict[tuple[int, int], deque[int]] = defaultdict(deque)
    pairs: list[tuple[int, int | None]] = []
    for idx in order:
        ev = track.events[idx]
        if not isinstance(ev, ChannelEvent) or ev.channel in exclude_channels:
            continue
        key = (ev.channel, ev.data1)
        if ev.status == STATUS_NOTE_ON and ev.data2 > 0:
            active[key].append(idx)
        elif _is_note_off(ev) and active[key]:
            pairs.append((active[key].popleft(), idx))
    for queue in active.values():
        pairs.extend((on_idx, None) for on_idx in queue)
    pairs.sort(key=lambda p: (track.events[p[0]].tick, p[0]))

    spans: list[_Span] = []
    for order_idx, (on_idx, off_idx) in enumerate(pairs):
        on_ev = track.events[on_idx]
        assert isinstance(on_ev, ChannelEvent)
        off_tick = track.events[off_idx].tick if off_idx is not None else None
        spans.append(
            _Span(
                channel=on_ev.channel,
                pitch=on_ev.data1,
                velocity=on_ev.data2,
                start=on_ev.tick,
                end=off_tick,
                order=order_idx,
                payload=(on_idx, off_idx),
            )
        )
    quantizer.apply(spans)

    replaced: set[int] = set()
    regenerated: list[MidiEvent] = []
    for span in spans:
        on_idx, off_idx = span.payload  # type: ignore[misc]
        replaced.add(on_idx)
        if off_idx is not None:
            replaced.add(off_idx)
        if span.dropped:
            continue
        regenerated.append(ChannelEvent.note_on(span.start, span.channel, span.pitch, span.velocity))
        if off_idx is not None and span.end is not None:
            off_ev = track.events[off_idx]
            assert isinstance(off_ev, ChannelEvent)
            regenerated.append(
                ChannelEvent(tick=span.end, status=off_ev.status, channel=span.channel, data1=span.pitch, data2=off_ev.data2)
            )

    kept = [ev for i, ev in enumerate(track.events) if i not in replaced]
    events = sorted([*kept, *regenerated], key=lambda ev: ev.tick)  # stable: keeps meta order
    return MidiTrack(events=events, name=track.name)


def quantize_midi(
    midi: MidiFile,
    settings: QuantizeSettings | None = None,
    track_indices: Iterable[int] | None = None,
    exclude_channels: Iterable[int] = (),
) -> tuple[MidiFile, QuantizeReport]:
    """Return a quantized copy of ``midi`` plus a report.

    Only note on/off events of the selected tracks (default: all) and non-excluded channels
    are moved; meta, controller, program-change, and sysex events are preserved verbatim.
    """
    settings = settings or QuantizeSettings()
    quantizer = _SpanQuantizer(settings, midi.tempo_map())
    selected = set(range(len(midi.tracks))) if track_indices is None else set(track_indices)
    for idx in selected:
        if not (0 <= idx < len(midi.tracks)):
            raise IndexError(f"Track index out of range: {idx}")
    excluded = frozenset(exclude_channels)

    tracks: list[MidiTrack] = []
    for idx, track in enumerate(midi.tracks):
        if idx in selected:
            tracks.append(_quantize_track(track, quantizer, excluded))
        else:
            tracks.append(MidiTrack(events=list(track.events), name=track.name))
    return MidiFile(format=midi.format, ticks_per_beat=midi.ticks_per_beat, tracks=tracks), quantizer.report
