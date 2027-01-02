"""WaveformView: a pyqtgraph plot of a Capture, one voltage axis per channel, two time cursors and trigger marks.

Like the scope's screen, each channel is drawn on 8 vertical divisions of its own V/div around its own
offset (CH1 against the left axis, CH2 against the right one), so one grid serves both channels and each
trace sits where the scope draws it. "Fit signals" scales each channel to its own signal instead. The axis
labels carry the channel colour and its V/div and coupling, and say what the trace measures and how the
capture names it ("A (A)" for a Fluke input in amperes). A title says what is shown (a Live frame or a
saved capture) and a horizontal dashed line marks the edge-trigger level on its channel. A min/max
trace (a Fluke envelope) draws its band as well as the midpoint line, and Fit scales to the band.
"""
from __future__ import annotations

import copy
import dataclasses
import math
import time
from itertools import zip_longest

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics
from PySide6.QtWidgets import (QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QLayoutItem,
                               QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)
from pyqtgraph.graphicsItems.PlotDataItem import PlotDataset

from ..units import eng_scale
from ..waveform import Capture, Trace
from .. import colours
from ..records import math_channels as mc
from .math_bar import MathBar
from ..colours import math_colour, trace_colours
from ..quantities import (NO_PREFIX_UNITS, edge_trigger, eng, is_edge_trigger, is_fluke_settings, points,
                         short_channel_label)

CH_COLOURS = trace_colours(True)                       # on the dark plot background
CH_COLOURS_LIGHT = trace_colours(False)                # darker: readable on white
DIM = 0.3                                              # strength of a channel that is not the one analysed
DIM_LIGHT = 0.55                                       # on white: 0.3 left a pale ghost (about 1.5:1)
DIVS = 4                                               # divisions above and below the centre line
EMPTY_TEXT = "No capture yet. Press Capture (Space) or Live (L)."
MAX_PAIRS = 20_000                                     # (min, max) pairs per channel on the screen
NO_LIMIT = 1e307                                       # pyqtgraph's own "no limit" (None breaks log axes)
_CHUNK_SAMPLES = 250_000                               # ~2 MiB per float64 chunk during decimation


def _chunk_extrema_indices(blocks: np.ndarray, base_offset: int) -> np.ndarray:
    """Per-row extrema indices for a chunk of `(r, k)` blocks, keeping NaN separators in mixed blocks."""
    r, k = blocks.shape
    lo_i = blocks.argmin(axis=1)
    hi_i = blocks.argmax(axis=1)
    bad = np.isnan(blocks[np.arange(r), lo_i])
    if not bad.any():
        first = np.minimum(lo_i, hi_i)
        second = np.maximum(lo_i, hi_i)
        base = base_offset + np.arange(r, dtype=np.int64) * k
        out = np.empty(2 * r, dtype=np.int64)
        out[0::2] = base + first
        out[1::2] = base + second
        return out

    keep = np.zeros((r, 5), dtype=bool)
    pos = np.zeros((r, 5), dtype=np.int64)
    finite_rows = ~bad
    if finite_rows.any():
        keep[finite_rows, 1] = True
        pos[finite_rows, 1] = np.minimum(lo_i[finite_rows], hi_i[finite_rows])
        keep[finite_rows, 3] = True
        pos[finite_rows, 3] = np.maximum(lo_i[finite_rows], hi_i[finite_rows])

    bad_blocks = blocks[bad]
    nan_mask = np.isnan(bad_blocks)
    all_nan = nan_mask.all(axis=1)
    bad_idx = np.flatnonzero(bad)
    if all_nan.any():
        keep[bad_idx[all_nan], 0] = True
    mixed = ~all_nan
    if mixed.any():
        m_blocks = bad_blocks[mixed]
        m_nan = nan_mask[mixed]
        m_lo = np.nanargmin(m_blocks, axis=1)
        m_hi = np.nanargmax(m_blocks, axis=1)
        first = np.minimum(m_lo, m_hi)
        second = np.maximum(m_lo, m_hi)
        cols = np.arange(k, dtype=np.int64)[None, :]
        m_before = m_nan & (cols < first[:, None])
        m_between = m_nan & (cols > first[:, None]) & (cols < second[:, None])
        m_after = m_nan & (cols > second[:, None])
        mix_idx = bad_idx[mixed]
        keep[mix_idx, 0] = m_before.any(axis=1)
        pos[mix_idx, 0] = m_before.argmax(axis=1)
        keep[mix_idx, 1] = True
        pos[mix_idx, 1] = first
        keep[mix_idx, 2] = m_between.any(axis=1)
        pos[mix_idx, 2] = m_between.argmax(axis=1)
        keep[mix_idx, 3] = True
        pos[mix_idx, 3] = second
        keep[mix_idx, 4] = m_after.any(axis=1)
        pos[mix_idx, 4] = m_after.argmax(axis=1)

    row_bases = (base_offset + np.arange(r, dtype=np.int64) * k)[:, None]
    return (row_bases + pos)[keep]


def _select_extrema_indices(volts: np.ndarray, k: int) -> np.ndarray:
    """Indices of per-block (min, max) pairs in time order, including NaN separators and final partial block."""
    n = len(volts)
    m = n // k
    rem = n - m * k
    chunk_rows = max(1, _CHUNK_SAMPLES // max(k, 1))
    parts: list[np.ndarray] = []
    for start_row in range(0, m, chunk_rows):
        end_row = min(m, start_row + chunk_rows)
        chunk = volts[start_row * k : end_row * k].reshape(end_row - start_row, k)
        parts.append(_chunk_extrema_indices(chunk, start_row * k))
    if rem:
        parts.append(_chunk_extrema_indices(volts[m * k :][None, :], m * k))
    return parts[0] if len(parts) == 1 else np.concatenate(parts)


def _display_data(tr: Trace) -> tuple[np.ndarray, np.ndarray]:
    """The trace for the screen: at most `MAX_PAIRS` (min, max) pairs (plus NaN separators in mixed
    blocks), in time order within each block, and the time vector for those samples only.

    The raw record is never copied: `Trace.time_from_trigger` builds a new array on every access, and at
    the 8 M depth that is 64 MB per channel (twice per capture) on the GUI thread. The pairs keep the
    true min/max envelope of the whole record (including any final partial block), and NaN-aware
    min/max ensures a NaN never hides finite extrema in its block while gaps stay broken."""
    n = len(tr.volts)
    if n <= 2 * MAX_PAIRS:
        return (np.arange(n) - tr.trigger_index) / tr.srate, tr.volts
    idx = _select_extrema_indices(tr.volts, -(-n // MAX_PAIRS))
    return (idx - tr.trigger_index) / tr.srate, tr.volts[idx]


def _time_span(tr: Trace) -> tuple[float, float]:
    """The first and the last time of the record, relative to the trigger (no array is built)."""
    n = len(tr.volts)
    return (-tr.trigger_index / tr.srate, (n - 1 - tr.trigger_index) / tr.srate)


def _chunk_band_data(lo_b: np.ndarray, hi_b: np.ndarray, base_offset: int,
                     trigger_index: float, srate: float,
                     prev_missing: bool = False, next_missing: bool = False,
                     ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-row `(t, lo, hi)` for a chunk of `(r, k)` envelope blocks, keeping NaN separators in mixed blocks.

    A jointly finite run is a maximal stretch of samples where both sides are finite; an infinite
    sample is missing, exactly like a NaN. Every run of a mixed block is decimated on its own and
    keeps its first and last sample, its own lowest low and highest high at the samples they occur
    on, and the NaN separator that keeps the next run (or the block's trailing edge) apart, so the
    fill keeps its gaps and its width over the valid spans and no peak inside a run is dropped.

    A fully finite block keeps its midpoint representative, plus its first or last sample when the
    run it belongs to actually starts or ends there: `prev_missing` says the sample before this
    chunk is missing (or the chunk opens the record) and `next_missing` the same after it, so a gap
    at a block or chunk boundary never drops the boundary sample that belongs to its run."""
    r, k = lo_b.shape
    joint = np.isfinite(lo_b) & np.isfinite(hi_b)
    row_full = joint.all(axis=1)
    row_has_joint = joint.any(axis=1)
    mixed_rows = ~row_full & row_has_joint
    empty_rows = ~row_has_joint
    mix_idx = np.flatnonzero(mixed_rows)

    # One slot per kept sample of the widest row. A fully finite block needs at most three (its
    # first sample, its midpoint representative and its last sample); a mixed block needs a leading
    # separator plus, per run, up to four samples and one separator. Counting the runs first keeps
    # the grids only as wide as the chunk needs.
    n_runs = np.zeros(r, dtype=np.int64)
    m_joint = None
    if mix_idx.size:
        m_joint = joint[mix_idx]
        m_starts = m_joint.copy()                     # a run starts where the sample before it is missing
        m_starts[:, 1:] &= ~m_joint[:, :-1]
        m_ends = m_joint.copy()                       # a run ends where the sample after it is missing
        m_ends[:, :-1] &= ~m_joint[:, 1:]
        n_runs[mix_idx] = m_starts.sum(axis=1)
    width = max(3, 1 + 5 * int(n_runs.max()))

    keep = np.zeros((r, width), dtype=bool)
    t_grid = np.empty((r, width), dtype=np.float64)
    lo_grid = np.full((r, width), np.nan, dtype=np.float64)
    hi_grid = np.full((r, width), np.nan, dtype=np.float64)

    # ---- fully finite blocks: the midpoint representative, plus run-boundary edge samples ----
    starts = np.empty(r, dtype=bool)                       # the run begins at this block's first sample
    starts[0] = prev_missing
    starts[1:] = ~joint[:-1, k - 1]
    ends = np.empty(r, dtype=bool)                         # the run ends at this block's last sample
    ends[-1] = next_missing
    ends[:-1] = ~joint[1:, 0]
    first = np.flatnonzero(row_full & starts)
    if first.size:
        keep[first, 0] = True                              # the run's first sample, at its time
        t_grid[first, 0] = base_offset + first * k
        lo_grid[first, 0] = lo_b[first, 0]
        hi_grid[first, 0] = hi_b[first, 0]
    mid = np.flatnonzero(row_full & ~ends & ~starts)       # an interior block owes only its midpoint
    if mid.size:
        keep[mid, 0] = True
        t_grid[mid, 0] = base_offset + mid * k + k // 2
        lo_grid[mid, 0] = lo_b[mid].min(axis=1)
        hi_grid[mid, 0] = hi_b[mid].max(axis=1)
    mid2 = np.flatnonzero(row_full & starts & ~ends)       # first sample in slot 0, midpoint in slot 1
    if mid2.size:
        keep[mid2, 1] = True
        t_grid[mid2, 1] = base_offset + mid2 * k + k // 2
        lo_grid[mid2, 1] = lo_b[mid2].min(axis=1)
        hi_grid[mid2, 1] = hi_b[mid2].max(axis=1)
    last = np.flatnonzero(row_full & ends & ~starts)
    if last.size:
        keep[last, 0] = True                               # midpoint representative ...
        t_grid[last, 0] = base_offset + last * k + k // 2
        lo_grid[last, 0] = lo_b[last].min(axis=1)
        hi_grid[last, 0] = hi_b[last].max(axis=1)
        keep[last, 2] = True                               # ... and the run's last sample, at its time
        t_grid[last, 2] = base_offset + last * k + k - 1
        lo_grid[last, 2] = lo_b[last, k - 1]
        hi_grid[last, 2] = hi_b[last, k - 1]
    whole = np.flatnonzero(row_full & starts & ends)       # one block is the whole run
    if whole.size:
        keep[whole, 1] = True                              # its midpoint representative
        t_grid[whole, 1] = base_offset + whole * k + k // 2
        lo_grid[whole, 1] = lo_b[whole].min(axis=1)
        hi_grid[whole, 1] = hi_b[whole].max(axis=1)
        keep[whole, 2] = True                              # its last sample
        t_grid[whole, 2] = base_offset + whole * k + k - 1
        lo_grid[whole, 2] = lo_b[whole, k - 1]
        hi_grid[whole, 2] = hi_b[whole, k - 1]

    # ---- blocks with no jointly finite sample at all: one separator ----
    empty_idx = np.flatnonzero(empty_rows)
    if empty_idx.size:
        keep[empty_idx, 0] = True
        t_grid[empty_idx, 0] = base_offset + empty_idx * k + k // 2

    # ---- mixed blocks: every jointly finite run on its own, all runs at once ----
    if mix_idx.size:
        row_starts = base_offset + mix_idx * k
        keep[mix_idx, 0] = ~m_joint[:, 0]                  # the block opens on a missing sample
        t_grid[mix_idx, 0] = row_starts

        # Every run as (row, first column, last column): the flat positions of the run starts and
        # ends, in row-major order, so a run's rank in its row is its index minus the row's first.
        g_row, g_first = np.divmod(np.flatnonzero(m_starts.ravel()), k)
        g_last = np.divmod(np.flatnonzero(m_ends.ravel()), k)[1]
        n_g = g_row.size
        g_rank = np.arange(n_g) - np.searchsorted(g_row, g_row, side="left")

        # Each run's lowest low and highest high over the record's own flat samples, with no copy
        # of the mixed rows and no per-sample mask: the reduction's segment for a run is exactly
        # the run's samples - [its first sample, the first sample past its last] - so a missing
        # sample, NaN or infinite, sits in a discarded gap segment and can never enter a run's
        # extreme. The run extremes are the reductions at the even segment positions.
        n = r * k
        seg_start = mix_idx[g_row] * k + g_first           # full-flat index of each run's first sample
        seg_end = mix_idx[g_row] * k + g_last + 1          # full-flat index past each run's last
        bounds = np.empty(2 * n_g, dtype=np.int64)
        bounds[0::2] = seg_start
        bounds[1::2] = seg_end
        if bounds[-1] == n:                                # the last run ends at the record's end:
            bounds = bounds[:-1]                           # [seg_start, n) is its segment and the
        flat_lo = lo_b.ravel()                             # dangling end index goes away
        flat_hi = hi_b.ravel()
        lo_min = np.fmin.reduceat(flat_lo, bounds)[0::2]
        hi_max = np.fmax.reduceat(flat_hi, bounds)[0::2]

        # The column is the first sample in the run that attains the extreme. A run whose first
        # sample already attains it needs no search - and where the envelope is constant that is
        # every run, so the per-sample expansion is skipped entirely.
        lo_at = np.empty(n_g, dtype=np.int64)
        hi_at = np.empty(n_g, dtype=np.int64)
        seg = None
        for hits_src, want, out in ((flat_lo, lo_min, lo_at), (flat_hi, hi_max, hi_at)):
            if (hits_src[seg_start] == want).all():        # every run's first sample attains it
                out[:] = seg_start
                continue
            if seg is None:
                # A hit only counts where it falls inside its run's own [seg_start, seg_end): the
                # comparison runs over the samples from the first run's start on, and samples of
                # fully finite or empty rows - finite but no run's - can never stand in for one.
                seg = np.repeat(np.arange(n_g), np.diff(np.concatenate((seg_start, [n]))))
                allowed = (joint & ~row_full[:, None]).ravel()
                lead = int(seg_start[0])
            hits = np.flatnonzero((hits_src[lead:] == want[seg]) & allowed[lead:]) + lead
            run_of_hit = seg[hits - lead]                  # hits are ascending, so they come out
            first = np.ones(hits.size, dtype=bool)         # run by run; the first of each is the
            first[1:] = run_of_hit[1:] != run_of_hit[:-1]
            out[:] = seg_start                             # a run with no hit keeps its first sample
            out[run_of_hit[first]] = hits[first]

        # Each run keeps its first and last sample plus its lowest low and highest high, in time order,
        # deduplicated (a shared column is kept once), so the fill never sees a run out of order.
        cand = np.sort(np.stack([seg_start, lo_at, hi_at, seg_end - 1], axis=1), axis=1)
        distinct = np.ones(cand.shape, dtype=bool)
        distinct[:, 1:] = cand[:, 1:] != cand[:, :-1]
        n_runs_mix = n_runs[mix_idx]
        for j in range(4):
            sel = distinct[:, j]
            flat = cand[sel, j]
            rows = g_row[sel]
            slot = 1 + 5 * g_rank[sel] + j
            keep[mix_idx[rows], slot] = True
            t_grid[mix_idx[rows], slot] = base_offset + flat
            lo_grid[mix_idx[rows], slot] = flat_lo[flat]
            hi_grid[mix_idx[rows], slot] = flat_hi[flat]

        # The separator after each run: the first missing sample past it, kept when another run or the
        # block's own trailing edge follows (so no fill bridges the gap).
        sep = (g_rank + 1 < n_runs_mix[g_row]) | (g_last + 1 < k)
        rows = g_row[sep]
        keep[mix_idx[rows], 5 + 5 * g_rank[sep]] = True
        t_grid[mix_idx[rows], 5 + 5 * g_rank[sep]] = base_offset + mix_idx[rows] * k + g_last[sep] + 1

    return ((t_grid[keep] - trigger_index) / srate, lo_grid[keep], hi_grid[keep])


def _band_data(tr: Trace) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A min/max trace's band for the screen: decimated `(t, lo, hi)` points and their times, with NaN
    separators keeping mixed blocks' gaps.

    Processed in bounded chunks so sparse NaNs never duplicate a deep record on the GUI thread: the
    per-chunk temporaries stay within a few multiples of `_CHUNK_SAMPLES` (the mixed-run grids hold at
    most about 2.5 slots per sample). The *output* is not capped at
    `MAX_PAIRS` pairs: a mixed block keeps each jointly finite run's boundary samples and its own
    lowest low and highest high, so heavily fragmented input can emit several finite points and
    separators per block and the retained output can grow with the record length."""
    lo, hi = (np.asarray(a) for a in tr.envelope)
    n = len(lo)
    if n <= MAX_PAIRS:
        return (np.arange(n) - tr.trigger_index) / tr.srate, lo, hi
    k = -(-n // MAX_PAIRS)                            # the block size (ceil)
    m = n // k
    rem = n - m * k
    chunk_rows = max(1, _CHUNK_SAMPLES // max(k, 1))

    def _missing(i: int) -> bool:
        """Sample `i` is not jointly finite; past either end of the record counts as missing, so a
        run that starts or ends at a chunk or record boundary keeps its boundary sample."""
        return i < 0 or i >= n or not (np.isfinite(lo[i]) and np.isfinite(hi[i]))

    ts: list[np.ndarray] = []
    los: list[np.ndarray] = []
    his: list[np.ndarray] = []
    for start_row in range(0, m, chunk_rows):
        end_row = min(m, start_row + chunk_rows)
        rows = end_row - start_row
        ct, clo, chi = _chunk_band_data(
            lo[start_row * k : end_row * k].reshape(rows, k),
            hi[start_row * k : end_row * k].reshape(rows, k),
            start_row * k, tr.trigger_index, tr.srate,
            prev_missing=_missing(start_row * k - 1),
            next_missing=_missing(end_row * k),
        )
        ts.append(ct)
        los.append(clo)
        his.append(chi)
    if rem:
        ct, clo, chi = _chunk_band_data(
            lo[m * k :][None, :], hi[m * k :][None, :], m * k, tr.trigger_index, tr.srate,
            prev_missing=_missing(m * k - 1),
            next_missing=True,
        )
        ts.append(ct)
        los.append(clo)
        his.append(chi)
    if len(ts) == 1:
        return ts[0], los[0], his[0]
    return np.concatenate(ts), np.concatenate(los), np.concatenate(his)


def _sample_window(tr: Trace, t0: float, t1: float, limit: int) -> tuple[int, int]:
    """The samples `[i0, i1)` to reduce for a view from `t0` to `t1`, one beyond each edge so the line
    runs off the plot. The whole record `(0, n)` when it is short enough to be drawn as it is (`limit`),
    or while a quarter or more of it is in view: its own pairs are then finer than the screen's pixels."""
    n = len(tr.volts)
    if n <= limit:
        return 0, n
    i0 = min(max(math.floor(t0 * tr.srate) + tr.trigger_index - 1, 0), n - 1)
    i1 = max(min(math.ceil(t1 * tr.srate) + tr.trigger_index + 2, n), i0 + 1)
    return (0, n) if 4 * (i1 - i0) >= n else (i0, i1)


def _cut(tr: Trace, i0: int, i1: int) -> Trace:
    """Samples `[i0, i1)` of `tr` at their own times. Views of the record, no copy."""
    envelope = None if tr.envelope is None else tuple(np.asarray(a)[i0:i1] for a in tr.envelope)
    return dataclasses.replace(tr, volts=tr.volts[i0:i1], trigger_offset=tr.trigger_index - i0, envelope=envelope)


def _splice(whole: tuple[np.ndarray, ...], part: tuple[np.ndarray, ...]) -> tuple[np.ndarray, ...]:
    """`whole` (time first) with the stretch that `part` covers replaced by it. The plot's data keeps
    spanning the whole record, so auto-range and panning still see all of it."""
    a = np.searchsorted(whole[0], part[0][0], side="left")
    b = np.searchsorted(whole[0], part[0][-1], side="right")
    return tuple(np.concatenate((w[:a], p, w[b:])) for w, p in zip(whole, part))


def _finite_extreme(arr: np.ndarray, want_min: bool) -> float | None:
    """The smallest (or largest) finite sample of `arr`, scanned in `_CHUNK_SAMPLES` pieces so no
    full-record mask or copy is made on the GUI thread; None when no sample is finite."""
    best: float | None = None
    for start in range(0, len(arr), _CHUNK_SAMPLES):
        finite = arr[start:start + _CHUNK_SAMPLES]
        finite = finite[np.isfinite(finite)]
        if not len(finite):
            continue
        value = float(finite.min() if want_min else finite.max())
        if best is None:
            best = value
        else:
            best = min(best, value) if want_min else max(best, value)
    return best


def _envelope_bounds(tr: Trace) -> tuple[float, float] | None:
    """Fit bounds for a min/max record. Each side's finite samples give that side's bound on their own,
    so a one-sided extreme survives even where the other side of its block is missing. A side with no
    finite sample at all falls back to the midpoint volts on that side only."""
    lo, hi = tr.envelope
    # One candidate per side: its own finite extreme, or on a side with no finite sample the midpoint
    # volts' extreme. The range is the min and max over all candidates, so a surviving bound is always
    # inside it and a fallback can never reverse the pair.
    candidates = [_finite_extreme(lo, want_min=True), _finite_extreme(hi, want_min=False)]
    if candidates[0] is None:
        candidates[0] = _finite_extreme(tr.volts, want_min=True)
    if candidates[1] is None:
        candidates[1] = _finite_extreme(tr.volts, want_min=False)
    found = [c for c in candidates if c is not None]
    if not found:
        return None
    return (min(found), max(found))


def _band_polygon(bt: np.ndarray, blo: np.ndarray, bhi: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
    """Close each finite span of `(bt, blo, bhi)` into its own polygon separated by NaNs."""
    ok = np.isfinite(bt) & np.isfinite(blo) & np.isfinite(bhi)
    if ok.all():
        return np.concatenate([bt, bt[::-1]]), np.concatenate([bhi, blo[::-1]]), True
    if not ok.any():
        return bt, np.full_like(blo, np.nan), False
    padded = np.concatenate(([False], ok, [False]))
    diffs = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(diffs == 1)
    ends = np.flatnonzero(diffs == -1)
    xs: list[np.ndarray] = []
    ys: list[np.ndarray] = []
    nan_pt = np.array([np.nan], dtype=float)
    if starts[0] > 0:
        xs.append(nan_pt)
        ys.append(nan_pt)
    for idx, (s, e) in enumerate(zip(starts, ends)):
        if idx > 0:
            xs.append(nan_pt)
            ys.append(nan_pt)
        tx = bt[s:e]
        xs.append(np.concatenate([tx, tx[::-1]]))
        ys.append(np.concatenate([bhi[s:e], blo[s:e][::-1]]))
    if ends[-1] < len(ok) and len(starts) == 1 and starts[0] == 0:
        xs.append(nan_pt)
        ys.append(nan_pt)
    return np.concatenate(xs), np.concatenate(ys), False


def trace_colours(dark: bool) -> dict[int, str]:
    return CH_COLOURS if dark else CH_COLOURS_LIGHT


def _check_button_style(dark: bool, accent: str, text_colour: str) -> str:
    """Compact checkable button: coloured border and text when checked, muted when unchecked."""
    on_fill = colours.TOGGLE_OFF[dark][0]
    off_fill = colours.WINDOW[dark]
    border = colours.TOGGLE_OFF[dark][2]
    hover = colours.TOGGLE_HOVER[dark]
    muted_txt = colours.muted(dark)
    return (f"QPushButton {{ background-color: {off_fill}; color: {muted_txt}; border: 1px solid {border}; "
            f"padding: 4px 6px; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:checked {{ background-color: {on_fill}; color: {text_colour}; "
            f"border: 1px solid {accent}; font-weight: 600; }}"
            f"QPushButton:focus {{ border: 1px solid {colours.CAPTURE_FILL}; }}"
            f"QPushButton:disabled, QPushButton:checked:disabled {{ background-color: {off_fill}; "
            f"color: {muted_txt}; border-color: {border}; font-weight: normal; }}")


def _capture_span(traces: dict[int, Trace]) -> tuple[float, float]:
    """The time the record covers, over every channel."""
    spans = [_time_span(tr) for tr in traces.values() if len(tr.volts)]
    return (min(a for a, _ in spans), max(b for _, b in spans)) if spans else (0.0, 0.0)


def toggle_style(dark: bool, side: str) -> str:
    """One side ('left' or 'right') of a two-way toggle: the checked side filled (inverted), the other plain."""
    on_fill, on_text = colours.TOGGLE_ON[dark]
    off_fill, off_text, border = colours.TOGGLE_OFF[dark]
    hover = colours.TOGGLE_HOVER[dark]
    corners = ("border-top-left-radius: 3px; border-bottom-left-radius: 3px; border-right: none;"
               if side == "left" else "border-top-right-radius: 3px; border-bottom-right-radius: 3px;")
    return (f"QPushButton {{ background-color: {off_fill}; color: {off_text}; border: 1px solid {border}; "
            f"padding: 4px 12px; {corners} }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:checked {{ background-color: {on_fill}; color: {on_text}; border-color: {on_fill}; "
            f"font-weight: 600; }}"
            f"QPushButton:focus {{ border: 1px solid {colours.CAPTURE_FILL}; }}"
            f"QPushButton:disabled {{ color: {colours.muted(dark)}; }}"
            f"QPushButton:checked:disabled {{ background-color: {border}; border-color: {border}; }}")


def _fit_checked_width(btn: QPushButton, chrome: int, *texts: str) -> None:
    """Give a button whose `:checked` rule uses font-weight 600 a minimum width from bold metrics."""
    base = btn.font()
    max_w = 0
    for weight in (QFont.Weight.DemiBold, QFont.Weight.Bold):
        bf = QFont(base)
        bf.setWeight(weight)
        fm = QFontMetrics(bf)
        for t in (texts or (btn.text(),)):
            max_w = max(max_w, fm.horizontalAdvance(t))
    btn.setMinimumWidth(max_w + chrome)


class _BottomBarLayout(QLayout):
    """Single-row bottom bar that wraps its right-hand toggle onto a second row if the view is narrow."""

    def __init__(self, spacing: int = 4) -> None:
        super().__init__()
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addGroup(self, layout: QLayout) -> None:
        self.addChildLayout(layout)
        self.addItem(layout)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations()

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def _visible_items(self) -> list[QLayoutItem]:
        return [it for it in self._items if not it.isEmpty()]

    def sizeHint(self) -> QSize:
        vis = self._visible_items()
        if not vis:
            return QSize(0, 0)
        w = sum(it.sizeHint().width() for it in vis) + self._spacing * max(len(vis) - 1, 0)
        h = max(it.sizeHint().height() for it in vis)
        return QSize(w, h)

    def minimumSize(self) -> QSize:
        vis = self._visible_items()
        if not vis:
            return QSize(0, 0)
        w = max(it.minimumSize().width() for it in vis)
        h = max(it.minimumSize().height() for it in vis)
        return QSize(w, h)

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        vis = self._visible_items()
        if not vis:
            return 0
        # Flow items into rows; align the trailing item (the view-mode toggle) flush right on its row.
        rows: list[list[tuple[QLayoutItem, QSize]]] = []
        row: list[tuple[QLayoutItem, QSize]] = []
        row_w = 0
        for it in vis:
            sz = it.sizeHint().expandedTo(it.minimumSize())
            if rect.width() > 0 and sz.width() > rect.width():      # a group that can shrink (the math chips)
                sz.setWidth(max(rect.width(), it.minimumSize().width()))
            needed = sz.width() if not row else row_w + self._spacing + sz.width()
            if row and rect.width() > 0 and needed > rect.width():
                rows.append(row)
                row = [(it, sz)]
                row_w = sz.width()
            else:
                row.append((it, sz))
                row_w = needed
        if row:
            rows.append(row)

        y = rect.y()
        for r_idx, r in enumerate(rows):
            row_h = max(sz.height() for _, sz in r)
            if apply:
                x = rect.x()
                is_last_row = r_idx == len(rows) - 1
                for i, (it, sz) in enumerate(r):
                    if is_last_row and i == len(r) - 1 and it is vis[-1]:
                        tx = max(x, rect.x() + rect.width() - sz.width())
                        it.setGeometry(QRect(QPoint(tx, y + (row_h - sz.height()) // 2), sz))
                    else:
                        it.setGeometry(QRect(QPoint(x, y + (row_h - sz.height()) // 2), sz))
                        x += sz.width() + self._spacing
            y += row_h + (self._spacing if r_idx < len(rows) - 1 else 0)
        return y - rect.y()


_THEMES = {True: ("#1e1e1e", "#c8c8c8"), False: ("#ffffff", "#202020")}
_AXIS = {1: "left", 2: "right"}
# A and B differ in lightness (told apart without colour vision), and both stand out from the background
CURSOR_COLOURS = {True: ("#f0f0f0", "#9a9a9a"), False: ("#202020", "#808080")}
_SI_PREFIXES = ("p", "n", "µ", "m", "", "k", "M", "G")


def _tabular_font(base: QFont) -> QFont:
    """Value-cell font with equal-width digits: OpenType tabular figures, or fixed font as fallback."""
    font = QFont(base)
    if hasattr(font, "setFeature") and hasattr(QFont, "Tag"):
        font.setFeature(QFont.Tag("tnum"), 1)
        return font
    return QFontDatabase.systemFont(QFontDatabase.FixedFont)


def _fmt_cursor(value: float | None, unit: str = "", digits: int = 4) -> str:
    """Format `value` with `digits` significant digits, keeping trailing zeros (e.g. '4.510 V', '0.000 V');
    a nonzero dimensionless value is a plain number with no SI prefix, in general format, so it keeps
    no trailing zeros (e.g. '-0.03101')."""
    if value is None or not math.isfinite(value):
        return "–"
    if value == 0:
        return f"{0.0:.{digits - 1}f} {unit}".rstrip()
    if not unit:
        return f"{value:.{digits}g}"                       # dimensionless (F7): a plain number, never an SI prefix
    if unit in NO_PREFIX_UNITS:
        if abs(value) < 1e-3 or abs(value) >= 1e4:
            return f"{value:.{digits - 1}e} {unit}".rstrip()
        mag = abs(float(f"{value:.{digits}g}"))
        decimals = max(0, digits - 1 - math.floor(math.log10(mag))) if mag else digits - 1
        return f"{value:.{decimals}f} {unit}".rstrip()
    scale, prefix = eng_scale(value, digits)
    p = "µ" if prefix == "u" else prefix
    scaled = value / scale
    mag = abs(float(f"{scaled:.{digits}g}"))
    if (scale == 1.0 and abs(value) < 1e-12) or (prefix == "G" and mag >= 1000):
        return f"{value:.{digits - 1}e} {unit}".rstrip()
    decimals = max(0, digits - 1 - math.floor(math.log10(mag))) if mag else digits - 1
    return f"{scaled:.{decimals}f} {p}{unit}".rstrip()


def _column_width(units: tuple[str, ...], header_text: str, value_font: QFont, header_font: QFont) -> int:
    """Fixed minimum width for one readout column: wide enough for its header and the widest value."""
    fm_val = QFontMetrics(value_font)
    fm_hdr = QFontMetrics(header_font)
    widths = [fm_hdr.horizontalAdvance(header_text), fm_val.horizontalAdvance("–")]
    for u in units:
        sci = (f"-8.888e-88 {u}", f"-8.888e+88 {u}", f"-8.888e-888 {u}", f"-8.888e+888 {u}")
        if u in NO_PREFIX_UNITS:
            samples = (f"-888.8 {u}", f"-88.88 {u}", f"-8.888 {u}", f"-8888 {u}",
                       f"-88888 {u}", f"-0.008888 {u}", *sci)
        else:
            samples = tuple(f"{pat} {p}{u}"
                            for p in _SI_PREFIXES
                            for pat in ("-888.8", "-88.88", "-8.888")) + sci
        for s in samples:
            widths.append(fm_val.horizontalAdvance(s.rstrip()))
    return max(widths) + 4


def _channel_header(name: str, unit: str) -> str:
    return f"{name} ({unit})" if unit else name


def _setting(settings: dict, key: str):
    try:
        return float(settings[key])
    except (KeyError, TypeError, ValueError):
        return None


def channel_label(ch: int, settings: dict | None, *, unit: str = "V", name: str | None = None) -> str:
    """'CH1 (V) · 2 V/div · DC' (just 'CH1 (V)' when the settings are unknown).

    A capture that names its inputs, and a trace that is not in volts, say so: 'A (A) · DC'. `name` (the
    view's own name for the channel) wins over the settings' name."""
    s = settings or {}
    parts = [_channel_header(name or short_channel_label(ch, s, unit=unit), unit)]
    vdiv = _setting(s, f":CHANnel{ch}:SCALe")
    if vdiv is not None:
        parts.append(f"{eng(vdiv, 'V')}/div")
    coupling = s.get(f":CHANnel{ch}:COUPling")
    if coupling:
        parts.append(str(coupling).strip().upper())
    return " · ".join(parts)


def _local_timestamp(cap: Capture) -> str:
    ts = cap.timestamp.astimezone() if cap.timestamp.tzinfo is not None else cap.timestamp
    return f"{ts:%Y-%m-%d %H:%M:%S}"


def capture_title(name: str | None, cap: Capture, settings: dict | None = None) -> str:
    """'Cal square 400K · 400 k points · 50 MSa/s' (a saved capture) or 'Live (not saved)' style titles."""
    first = next(iter(cap.traces.values()), None)
    bits = [name] if name else []
    bits.append(f"{points(cap.points)} points")
    if first is not None:
        bits.append(f"{eng(first.srate, 'Sa/s')}")
    if not is_fluke_settings(settings) and cap.fresh is not True:
        bits.append(cap.freshness_label)
    bits.append(_local_timestamp(cap))
    return " · ".join(bits)


def division_range(tr: Trace, settings: dict | None = None) -> tuple[float, float] | None:
    """The voltages at the bottom and top of the instrument's screen for this trace (None: scale unknown)."""
    if tr.vdiv and tr.vdiv > 0:
        centre = -tr.offset                                 # volts = counts * vdiv / 25 - offset
        return centre - DIVS * tr.vdiv, centre + DIVS * tr.vdiv
    s = settings or {}
    scale = _setting(s, f":CHANnel{tr.channel}:SCALe")
    if scale is not None and scale > 0 and tr.unit == "V":
        pos = _setting(s, f":CHANnel{tr.channel}:POSition") or 0.0
        if not math.isfinite(pos):
            pos = 0.0
        # The Fluke 123 places zero markers on whole screen pixels (20 px/div = 0.05 div).
        pos = round(pos * 20) / 20
        # Fluke 123: 0 V sits `pos` divisions above centre (8 divisions total).
        return (-DIVS - pos) * scale, (DIVS - pos) * scale
    return None


def _blend(colour: str, bg: str, strength: float) -> QColor:
    c, b = QColor(colour), QColor(bg)
    return QColor.fromRgbF(*(strength * x + (1 - strength) * y for x, y in zip(c.getRgbF()[:3], b.getRgbF()[:3])))


class _PeakPlotDataItem(pg.PlotDataItem):
    """PlotDataItem whose peak auto-downsampler keeps NaN-adjacent extrema and the final partial block."""

    def _getDisplayDataset(self):
        if self.opts["downsampleMethod"] != "peak" or not self.opts["autoDownsample"]:
            return super()._getDisplayDataset()
        prev = self._datasetDisplay
        self.opts["autoDownsample"] = False
        try:
            res = super()._getDisplayDataset()
        finally:
            self.opts["autoDownsample"] = True
        if res is None or res is prev:
            return res
        x, y = res.x, res.y
        view = self.getViewBox()
        vr = view.viewRect() if view is not None else None
        if vr is not None and len(x) > 2:
            dx = float(x[-1] - x[0]) / (len(x) - 1)
            width = view.width()
            if dx > 0 and width > 0:
                ds_float = max(1.0, abs(vr.width() / dx / (width * self.opts["autoDownsampleFactor"])))
                ds = int(ds_float) if math.isfinite(ds_float) else 1
                if ds > 1 and len(y) > ds:
                    idx = _select_extrema_indices(y, ds)
                    res = PlotDataset(x[idx], y[idx], res.xAllFinite, res.yAllFinite, res.connect)
                    self._datasetDisplay = res
        return res


class _CompactPlotWidget(pg.PlotWidget):
    """PlotWidget for bench lanes: smaller minimum height and sizeHint so two lanes fit at 1280x800."""

    def sizeHint(self) -> QSize:
        return QSize(480, 175)

    def minimumSizeHint(self) -> QSize:
        return QSize(200, 130)


class WaveformView(QWidget):
    math_changed = Signal(list)          # the math definitions after a user edit (set_math never emits)

    def __init__(self, *, compact: bool = False) -> None:
        super().__init__()
        self._compact = bool(compact)
        self.plot = _CompactPlotWidget() if self._compact else pg.PlotWidget()
        if self._compact:
            self.plot.setMinimumHeight(130)
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.setLabel("bottom", "Time, 0 = trigger", units="s")
        item = self.plot.getPlotItem()
        item.showAxis("right")
        for name in ("left", "right"):
            item.getAxis(name).enableAutoSIPrefix(False)
        self.vb2 = pg.ViewBox()                         # CH2's own vertical scale, same time axis
        item.scene().addItem(self.vb2)
        item.getAxis("right").linkToView(self.vb2)
        self.vb2.setXLink(item)
        item.vb.sigResized.connect(self._sync_views)
        item.vb.sigXRangeChanged.connect(self._reduce_for_view)
        self._views = {1: item.vb, 2: self.vb2}
        self._math_sides: list[tuple[pg.AxisItem, pg.ViewBox]] = []    # right of CH2's axis: one for each unit
        self._math_views: dict[str, pg.ViewBox] = {}                   # where the curve of each math channel is
        self._time_limits: dict = {}
        self.curves: dict[int, pg.PlotDataItem] = {}
        self.bands: dict[int, pg.PlotCurveItem] = {}      # min/max traces: the filled band behind the line
        self.colours = CH_COLOURS
        self._dark = True
        self._bg, self._fg = _THEMES[True]
        self._traces: dict[int, Trace] = {}
        self._envelope: dict[int, tuple[float, float] | None] = {}    # the whole record's min and max per channel
        self._settings: dict = {}
        self._channel_names: dict[int, str] = {1: "CH1", 2: "CH2"}   # what a capture's settings do not name
        self._emphasis: int | str | None = None
        self._hidden_channels: set[int] = set()
        self.channel_buttons: dict[int, QPushButton] = {}
        self._math_raw: list[dict] = []                 # the definitions, in their saved (JSON) form
        self._math_results: dict[str, Trace | str] = {}  # each id's result, or the reason it has none
        self._math_curves: dict[str, pg.PlotDataItem] = {}
        self._math_hidden: set[str] = set()              # view-only: not saved anywhere
        self._clock = time.perf_counter                  # injectable, for the live skip rule
        self._live = False
        self._last_frame: float | None = None            # when the previous show_capture began
        self._math_cost = 0.0                            # how long the last math evaluation took (s)
        self._math_skipped = False                       # the previous live frame kept its math curves
        self.fitted = False                             # False: the scope's divisions; True: fitted to signals
        self.trigger_marker = pg.InfiniteLine(pos=0, angle=90, movable=False,
                                              pen=pg.mkPen("#888888", style=Qt.DashLine))
        self.plot.addItem(self.trigger_marker)
        self.level_marker = pg.InfiniteLine(pos=0, angle=0, movable=False)
        self.level_marker.hide()
        self._level_view = None
        self._level_ch: int | None = None
        self.cursors = [pg.InfiniteLine(pos=0.0, angle=90, movable=True, label=n,
                                        labelOpts={"position": 0.95}) for n in ("A", "B")]
        for c in self.cursors:
            c.sigPositionChanged.connect(self._update_readout)
            self.plot.addItem(c)
        self.empty_label = QLabel(EMPTY_TEXT, self.plot)
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.readout = QWidget()
        self.readout.setToolTip("Drag the A and B cursors on the plot")
        self._readout_grid = QGridLayout(self.readout)
        self._readout_grid.setContentsMargins(0, 0, 0, 0)
        self._readout_grid.setHorizontalSpacing(14)
        self._readout_grid.setVerticalSpacing(2)
        self._readout_value_font = _tabular_font(self.readout.font())
        self._readout_cols: tuple[tuple[int | str, str, str], ...] = ()
        self._readout_headers: dict[int | str, QLabel] = {}
        self._readout_cells: dict[tuple[int, int], QLabel] = {}
        self._readout_rows: list[list[QLabel | None]] = []
        self._readout_scroll = QScrollArea()
        self._readout_scroll.setFrameShape(QFrame.NoFrame)
        self._readout_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._readout_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._readout_scroll.setWidgetResizable(True)
        self._readout_scroll.setMinimumWidth(200)
        self._readout_scroll.setWidget(self.readout)
        self._readout_scroll.horizontalScrollBar().rangeChanged.connect(self._sync_readout_height)
        self._readout_scroll.hide()
        self._compact_readout = QLabel()
        self._compact_readout.setWordWrap(False)
        self._compact_readout.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._compact_readout.setFont(self._readout_value_font)
        self._compact_readout.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._compact_readout.hide()
        self._show_label = QLabel("Show:")
        self._show_label.hide()
        self._channel_buttons_layout = QHBoxLayout()
        self._channel_buttons_layout.setContentsMargins(0, 0, 0, 0)
        self._channel_buttons_layout.setSpacing(4)
        self._math_sep = QFrame()
        self._math_sep.setFrameShape(QFrame.NoFrame)
        self._math_sep.setFixedWidth(9)
        self._math_sep.hide()
        self._math_label = QLabel("Math:")
        # one two-way toggle: the filled side is the vertical scaling in use (clicking it again shows the
        # whole capture once more)
        self.reset_button = QPushButton("Scope view")
        self.reset_button.setToolTip("The scope's 8 divisions per channel and the whole capture (Shift+F)")
        self.reset_button.clicked.connect(self.reset_view)
        self.fit_button = QPushButton("Fit signals")
        self.fit_button.setToolTip("Scale each channel to its own signal and show the whole capture (F)")
        self.fit_button.clicked.connect(self.fit)
        self._mode = QButtonGroup(self)
        for b in (self.reset_button, self.fit_button):
            b.setCheckable(True)
            self._mode.addButton(b)
        self.reset_button.setChecked(True)
        self._stats_label = QLabel()
        self._stats_label.setTextFormat(Qt.RichText)
        self._stats_label.setFont(self._readout_value_font)
        self._stats_label.setWordWrap(True)
        self._stats_label.hide()
        self._footer_frame = QFrame()
        self._footer_frame.setObjectName("waveformFooter")
        self._footer_frame.setFrameShape(QFrame.NoFrame)
        footer_lay = QVBoxLayout(self._footer_frame)
        footer_lay.setContentsMargins(0 if self._compact else 10, 0 if self._compact else 7,
                                      0 if self._compact else 10, 0 if self._compact else 7)
        footer_lay.setSpacing(5)
        footer_lay.addWidget(self._stats_label)
        footer_lay.addWidget(self._readout_scroll)
        footer_lay.addWidget(self._compact_readout)
        show_group = QHBoxLayout()
        show_group.setContentsMargins(0, 0, 0, 0)
        show_group.setSpacing(4)
        show_group.addWidget(self._show_label)
        show_group.addLayout(self._channel_buttons_layout)
        show_group.addWidget(self._math_sep)
        math_group = QHBoxLayout()
        math_group.setContentsMargins(0, 0, 0, 0)
        math_group.setSpacing(4)
        math_group.addWidget(self._math_label)
        self.math_bar = MathBar()
        self.math_bar.changed.connect(self.edit_math)
        self.math_bar.visibility_changed.connect(self.set_math_visible)
        math_group.addWidget(self.math_bar)
        toggle = QHBoxLayout()
        toggle.setContentsMargins(0, 0, 0, 0)
        toggle.setSpacing(0)
        toggle.addWidget(self.reset_button)
        toggle.addWidget(self.fit_button)
        bottom = _BottomBarLayout(spacing=4)
        bottom.addGroup(show_group)
        bottom.addGroup(math_group)
        bottom.addGroup(toggle)
        footer_lay.addLayout(bottom)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(self.plot, 1)
        lay.addWidget(self._footer_frame)
        self.apply_theme(True)
        self._sync_channel_buttons()
        self._label_axes()
        self._show_empty()

    def _sync_views(self) -> None:
        item = self.plot.getPlotItem()
        for vb in (self.vb2, *(vb for _ax, vb in self._math_sides)):
            vb.setGeometry(item.vb.sceneBoundingRect())
            vb.linkedViewChanged(item.vb, vb.XAxis)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.empty_label.setGeometry(0, 0, self.plot.width(), self.plot.height())

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_readout_height()
            if hasattr(self, "reset_button"):
                self._sync_button_widths()

    def set_empty_text(self, text: str) -> None:
        self.empty_label.setText(text)

    def _show_empty(self) -> None:
        empty = not self._traces
        self.empty_label.setVisible(empty)
        self.empty_label.setGeometry(0, 0, self.plot.width(), self.plot.height())
        for c in self.cursors:
            c.setVisible(not empty)
        self.trigger_marker.setVisible(not empty)
        for name in ("bottom",):
            self.plot.getAxis(name).setStyle(showValues=not empty)
        self.fit_button.setEnabled(not empty)
        self.reset_button.setEnabled(not empty)
        if empty:
            self._clear_readout()
            self._stats_label.hide()

    # ---- appearance ---------------------------------------------------------------------------
    def apply_theme(self, dark: bool) -> None:
        bg, fg = _THEMES[bool(dark)]
        self._dark, self._bg, self._fg = bool(dark), bg, fg
        self.plot.setBackground(bg)
        frame_border = "#2d323e" if self._dark else "#cfd5df"
        self.plot.setStyleSheet(f"PlotWidget {{ border: 1px solid {frame_border}; border-radius: 6px; }}")
        if self._compact:
            self._footer_frame.setStyleSheet("")
        else:
            foot_bg = "#20232b" if self._dark else "#ffffff"
            self._footer_frame.setStyleSheet(
                f"#waveformFooter {{ background-color: {foot_bg}; border: 1px solid {frame_border}; border-radius: 6px; }}"
                f"#waveformFooter QScrollArea, #waveformFooter QScrollArea > QWidget > QWidget {{ background: transparent; }}"
            )
        for name in ("left", "bottom", "right"):
            ax = self.plot.getAxis(name)
            ax.setPen(fg)
            ax.setTextPen(fg)
        item = self.plot.getPlotItem()
        item.setTitle(item.titleLabel.text or None, color=fg, size="10pt")      # re-rendered in the new colour
        self.empty_label.setStyleSheet(f"color: {fg}; font-size: 13pt; background: transparent;")
        for c, colour in zip(self.cursors, CURSOR_COLOURS[self._dark]):
            c.setPen(pg.mkPen(colour, width=1))
            c.label.setColor(colour)
        self.colours = trace_colours(dark)
        self.reset_button.setStyleSheet(toggle_style(self._dark, "left"))
        self.fit_button.setStyleSheet(toggle_style(self._dark, "right"))
        self._show_label.setStyleSheet(f"color: {self._fg};")
        self._math_label.setStyleSheet(f"color: {self._fg};")
        self._math_sep.setStyleSheet(
            f"QFrame {{ border: none; border-left: 1px solid {colours.TOGGLE_OFF[self._dark][2]}; "
            f"margin: 2px 4px; }}"
        )
        self._style_channel_buttons()
        self._sync_button_widths()
        self._style_math_curves()
        self.math_bar.apply_theme(self._dark)
        self.set_emphasis(self._emphasis)
        self._label_axes()
        self._place_level_marker()
        self._style_readout_headers()
        self._compact_readout.setStyleSheet(f"color: {self._fg};")
        self._update_quick_stats()
        self._sync_readout_height()

    def _style_channel_buttons(self) -> None:
        for ch, btn in self.channel_buttons.items():
            accent = self.colours.get(ch, self._fg)
            text_col = colours.text(ch, self._dark) if ch in self.colours else self._fg
            btn.setStyleSheet(_check_button_style(self._dark, accent, text_col))

    def _sync_button_widths(self) -> None:
        _fit_checked_width(self.reset_button, 26)
        _fit_checked_width(self.fit_button, 28)
        for btn in self.channel_buttons.values():
            _fit_checked_width(btn, 16)

    def _math_colour(self, mid: str) -> QColor:
        colour = QColor(math_colour(mid, self._dark))
        if self._emphasis is not None and mid != self._emphasis:
            colour = _blend(colour.name(), self._bg, self._dim())
        return colour

    def _style_math_curves(self) -> None:
        for mid, curve in self._math_curves.items():
            curve.setPen(pg.mkPen(self._math_colour(mid), width=1, style=Qt.DashLine))

    # ---- math channels ------------------------------------------------------------------------
    def _name_of(self, ch: int) -> str:
        tr = self._traces.get(ch)
        return self._channel_name(ch, tr.unit if tr is not None else "V")

    def math(self) -> list[dict]:
        """The definitions, in their saved (JSON) form."""
        return copy.deepcopy(self._math_raw)

    def math_traces(self) -> dict[str, Trace]:
        """The results that exist (the available math channels), by id."""
        return {mid: r for mid, r in sorted(self._math_results.items()) if isinstance(r, Trace)}

    def math_status(self) -> dict[str, str | None]:
        """Each defined id: None when it has a result, else why it has none."""
        return {mid: (None if isinstance(r, Trace) else r) for mid, r in sorted(self._math_results.items())}

    def math_visible(self, mid: str) -> bool:
        return mid not in self._math_hidden

    def set_math_visible(self, mid: str, visible: bool) -> None:
        """Show or hide a math channel (a view-only choice that is not saved)."""
        if visible:
            self._math_hidden.discard(mid)
        else:
            self._math_hidden.add(mid)
        self._refresh_math_view()

    def set_math(self, math_defs: list[dict]) -> None:
        """Replace the definitions (saved form), recompute and redraw. Does not emit `math_changed`."""
        self._math_raw = copy.deepcopy(list(math_defs))
        self._recompute_math()
        self._refresh_math_view()

    def set_math_editable(self, editable: bool) -> None:
        """Show or hide the + Math button and the chips' edit menus (a Bench lane is not editable)."""
        self._math_editable = bool(editable)
        self.math_bar.set_editable(editable)
        self._math_label.setVisible(self._math_editable)
        self._math_sep.setVisible(bool(self.channel_buttons) and self._math_editable)
        if not editable and self._math_hidden:      # no controls to bring a hidden math channel back
            self._math_hidden.clear()
            self._refresh_math_view()

    def _sync_math_bar(self) -> None:
        bar = getattr(self, "math_bar", None)
        if bar is not None:
            bar.set_state(self._math_raw, self.math_status(),
                          {ch: (self._name_of(ch), tr.unit) for ch, tr in sorted(self._traces.items())},
                          {mid: self.math_visible(mid) for mid in self._math_results})

    def edit_math(self, math_defs: list[dict]) -> None:
        """A user's edit: as `set_math`, and tell whoever saves the definitions."""
        self.set_math(math_defs)
        self.math_changed.emit(self.math())

    def _math_shown(self) -> list[str]:
        """The ids drawn and listed: available and not hidden."""
        return [mid for mid, r in sorted(self._math_results.items())
                if isinstance(r, Trace) and self.math_visible(mid)]

    def _math_header(self, mid: str) -> str:
        defs = {d.id: d for d in mc.parse_defs(self._math_raw)}
        d = defs.get(mid)
        return mid if d is None else f"{mid} {mc.display_name(d, self._name_of)}"

    def _recompute_math(self) -> None:
        """Evaluate every definition on the current traces and bring the curves in line (not the axes)."""
        t0 = self._clock()
        defs = mc.parse_defs(self._math_raw)
        self._math_results = mc.evaluate(defs, self._traces, self._name_of) if defs else {}
        for mid in [m for m in self._math_curves if m not in self._math_results]:
            self._math_views.pop(mid).removeItem(self._math_curves.pop(mid))
        for mid, res in self._math_results.items():
            curve = self._math_curves.get(mid)
            if not isinstance(res, Trace):
                if curve is not None:
                    curve.record = None
                    curve.setData([], [])
                    curve.setVisible(False)
                continue
            self._set_record(curve or self._add_math_curve(mid, self._views[1]), res)
        self._reduce_for_view()
        self._style_math_curves()
        self._math_cost = max(0.0, self._clock() - t0)
        self._sync_math_bar()

    def _math_by_axis(self) -> tuple[list[str], list[list[str]]]:
        """The shown math channels on the left axis, and those on each axis of their own. Volts and watts have no common
        scale: one in another unit than the channels on the left gets an axis, shared only with its like."""
        units = {tr.unit for ch, tr in self._traces.items() if ch != 2 and self.channel_visible(ch)}
        left: list[str] = []
        own: dict[str, list[str]] = {}
        for mid in self._math_shown():
            unit = self._math_results[mid].unit
            units = units or {unit}                     # no channel there: the first one's
            (left if unit in units else own.setdefault(unit, [])).append(mid)
        return left, list(own.values())

    def _place_math(self) -> tuple[list[str], list[list[str]]]:
        """Each shown math curve to its axis. As `_math_by_axis`."""
        (left, own), moved = self._math_by_axis(), False
        while len(self._math_sides) < len(own):
            self._add_math_side()
        for (ax, _vb), mids in zip_longest(self._math_sides, own):
            (ax.show if mids else ax.hide)()
        for mids, vb in [(left, self._views[1]), *((mids, vb) for mids, (_ax, vb) in zip(own, self._math_sides))]:
            for mid in mids:
                if self._math_views[mid] is not vb:             # (pyqtgraph moves no curve that has data)
                    self._math_views[mid].removeItem(self._math_curves[mid])
                    self._set_record(self._add_math_curve(mid, vb), self._math_results[mid])
                    moved = True
        if moved:
            self._reduce_for_view()
            self._style_math_curves()
        return left, own

    def _add_math_curve(self, mid: str, vb: pg.ViewBox) -> pg.PlotDataItem:
        curve = _PeakPlotDataItem(connect="finite")
        curve.setDownsampling(auto=True, method="peak")
        curve.setClipToView(True)
        vb.addItem(curve)
        self._math_curves[mid], self._math_views[mid] = curve, vb
        return curve

    def _add_math_side(self) -> None:
        item = self.plot.getPlotItem()
        ax, vb = pg.AxisItem("right"), pg.ViewBox()
        ax.enableAutoSIPrefix(False)
        item.layout.addItem(ax, 2, 3 + len(self._math_sides))
        vb.setZValue(item.vb.zValue() - 1)              # the mouse goes on moving the channels
        item.scene().addItem(vb)
        ax.linkToView(vb)
        vb.setXLink(item)
        vb.setLimits(**self._time_limits)
        self._math_sides.append((ax, vb))
        self._sync_views()

    def _refresh_math_view(self) -> None:
        """Visibility, names, axes, scaling and readout after the math channels or their visibility changed."""
        shown = set(self._math_shown())
        for mid, curve in self._math_curves.items():
            curve.setVisible(mid in shown)
            curve.opts["name"] = self._math_header(mid)
        self._label_axes()
        if self._traces:
            self._scale_vertical(channels=(1,))
        self._update_readout()
        self._sync_math_bar()

    def set_channel_names(self, names: dict[int, str]) -> None:
        """The names of the channels a capture's settings do not name (a meter's inputs: A to D)."""
        self._channel_names = {int(ch): str(name) for ch, name in names.items()}
        self._sync_channel_buttons()
        self._recompute_math()
        self._refresh_math_view()

    def _channel_name(self, ch: int, unit: str = "V") -> str:
        """'CH1' or 'A': an explicit label in the settings, a Fluke capture's inputs A and B, else the names
        set for this view (CH1 and CH2 on a scope)."""
        explicit = str(self._settings.get(f"Channel {ch} label") or "").strip()
        if explicit or (ch in (1, 2) and is_fluke_settings(self._settings)):
            return short_channel_label(ch, self._settings, unit=unit)
        return self._channel_names.get(ch, f"CH{ch}")

    def channel_visible(self, ch: int) -> bool:
        return ch not in self._hidden_channels

    def set_channel_visible(self, ch: int, visible: bool) -> None:
        visible = bool(visible)
        changed = (ch not in self._hidden_channels) != visible
        if visible:
            self._hidden_channels.discard(ch)
        else:
            self._hidden_channels.add(ch)
        btn = self.channel_buttons.get(ch)
        if btn is not None and btn.isChecked() != visible:
            btn.blockSignals(True)
            btn.setChecked(visible)
            btn.blockSignals(False)
        if changed or ch in self._traces:
            self._apply_visibility()
            self._label_axes()
            self._place_level_marker()
            if self._traces:
                self._scale_vertical(channels=(ch,))
            self._update_readout()
            self._update_quick_stats()

    def _on_channel_toggled(self, ch: int, checked: bool) -> None:
        self.set_channel_visible(ch, checked)

    def _sync_channel_buttons(self) -> None:
        channels = sorted(self._traces)
        if list(self.channel_buttons) != channels:
            for ch in list(self.channel_buttons):
                btn = self.channel_buttons.pop(ch)
                self._channel_buttons_layout.removeWidget(btn)
                btn.hide()
                btn.setParent(None)
                btn.deleteLater()
            for ch in channels:
                btn = QPushButton()
                btn.setCheckable(True)
                btn.toggled.connect(lambda checked, c=ch: self._on_channel_toggled(c, checked))
                self._channel_buttons_layout.addWidget(btn)
                self.channel_buttons[ch] = btn
        for ch, btn in self.channel_buttons.items():
            name = self._channel_name(ch, self._traces[ch].unit)
            btn.setText(name)
            btn.setToolTip(f"Show or hide {name}")
            btn.blockSignals(True)
            btn.setChecked(self.channel_visible(ch))
            btn.blockSignals(False)
        self._show_label.setVisible(bool(channels))
        self._math_sep.setVisible(bool(channels) and getattr(self, "_math_editable", True))
        self._style_channel_buttons()
        self._sync_button_widths()

    def _apply_visibility(self) -> None:
        for ch, curve in self.curves.items():
            curve.setVisible(self.channel_visible(ch))
        for ch, band in self.bands.items():
            band.setVisible(self.channel_visible(ch))

    def _names_header(self, chs: list[int]) -> str:
        """'A, C, D (V)': the channels' names with their shared unit (each with its own when units differ)."""
        units = {self._traces[ch].unit for ch in chs}
        if len(units) == 1:
            return _channel_header(", ".join(self._channel_name(ch) for ch in chs), units.pop())
        return ", ".join(_channel_header(self._channel_name(ch, self._traces[ch].unit), self._traces[ch].unit)
                         for ch in chs)

    def _label_axes(self) -> None:
        math_ids, own = self._place_math()
        math_shown = bool(math_ids)                     # (on the left axis, in the unit of the channels there)
        for (ax, _vb), mids in zip(self._math_sides, own):
            self._label_math_axis(ax, mids)
        ch1_shown = 1 in self._traces and self.channel_visible(1)
        ch2_shown = 2 in self._traces and self.channel_visible(2)
        # the left axis carries CH1 and every channel above 2 (they share its view); the right one CH2
        left_chs = [ch for ch in sorted(self._traces) if ch != 2 and self.channel_visible(ch)]
        right_chs = [2] if ch2_shown else []
        for side, chs in (("left", left_chs), ("right", right_chs)):
            ax = self.plot.getAxis(side)
            if side == "left" and math_shown and not chs:          # the math channels alone on the left axis
                self._label_math_axis(ax, math_ids)
                continue
            if not chs:
                ax.setStyle(showValues=False)
                ax.setLabel("", color=self._fg)
                ax.setPen(pg.mkPen(self._fg))                      # the grid follows the axis pen: keep it neutral
                ax.setTextPen(pg.mkPen(self._fg))
                continue
            if len(chs) == 1:
                ch = chs[0]
                unit = self._traces[ch].unit
                if ch in (1, 2):                                   # V/div and coupling: CH1 and CH2 alone
                    text = channel_label(ch, self._settings, unit=unit, name=self._channel_name(ch, unit))
                else:
                    text = _channel_header(self._channel_name(ch, unit), unit)
                colour = self.colours.get(ch, self._fg)
            else:                                                  # 'A, C, D (V)'
                text = self._names_header(chs)
                colour = self._fg
            if side == "left" and math_shown:
                if not ch1_shown:                                  # 'C, D (V) · M1 A − B': the others stay named
                    text, colour = self._names_header(chs), self._fg
                    text = " · ".join([text, *map(self._math_header, math_ids)])
            ax.setStyle(showValues=True)
            ax.setLabel(text, color=colour)
            ax.setPen(pg.mkPen(self._fg))                          # the grid follows the axis pen: keep it neutral
            ax.setTextPen(pg.mkPen(colour))
        for ch, curve in self.curves.items():                      # the trace's name follows the capture too
            curve.opts["name"] = self._channel_name(ch, self._traces[ch].unit if ch in self._traces else "V")
        for mid, curve in self._math_curves.items():
            curve.opts["name"] = self._math_header(mid)
        # one horizontal grid: left axis when a channel on it or math is shown (or nothing is), else CH2
        left_active = bool(left_chs) or math_shown       # C and D share the left axis too
        grid_ch = 1 if left_active or not ch2_shown else 2
        self.plot.getAxis("left").setGrid(int(0.25 * 255) if grid_ch == 1 else False)
        self.plot.getAxis("right").setGrid(int(0.25 * 255) if grid_ch == 2 else False)

    def _label_math_axis(self, ax: pg.AxisItem, mids: list[str]) -> None:
        """An axis with nothing but math channels on it: one in its colour, several as 'M1 A − B, M2 A + B'."""
        colour = math_colour(mids[0], self._dark) if len(mids) == 1 else self._fg
        ax.setStyle(showValues=True)
        ax.setLabel(", ".join(_channel_header(self._math_header(m), self._math_results[m].unit) for m in mids), color=colour)
        ax.setPen(pg.mkPen(self._fg))
        ax.setTextPen(pg.mkPen(colour))

    def set_title(self, title: str | None) -> None:
        self.plot.setTitle(title or None, color=self._fg, size="10pt")

    def set_info(self, title: str | None = None, settings: dict | None = None, *,
                 recompute: bool = True) -> None:
        """Set the plot title and the reference settings used to draw it."""
        self.set_title(title)
        self.plot.getPlotItem().titleLabel.setToolTip("")
        self._settings = dict(settings or {})
        self._sync_channel_buttons()
        if recompute and not self._live:                # a live frame's show_capture follows at once
            self._recompute_math()
        self._label_axes()
        self._place_level_marker()
        if self._traces:
            self._scale_vertical()
            self._update_readout()

    def set_capture_info(self, name: str | None, cap: Capture, panel_settings: dict | None = None,
                         *, live: bool = False) -> None:
        self._live = bool(live)
        fluke = is_fluke_settings(panel_settings)
        title = capture_title(name, cap, panel_settings)
        if live:
            title = "Live (not saved) · " + title
        if fluke:
            settings = dict(panel_settings or {})
            for ch, trace in cap.traces.items():
                if trace.vdiv > 0:
                    settings[f":CHANnel{ch}:SCALe"] = trace.vdiv
            self.set_info(title, settings, recompute=False)
            self.plot.getPlotItem().titleLabel.setToolTip(f"Meter capture taken {_local_timestamp(cap)}.")
            return
        reference = panel_settings if cap.fresh is True else None
        settings = dict(reference or {})
        for ch, trace in cap.traces.items():
            if trace.vdiv > 0:
                settings[f":CHANnel{ch}:SCALe"] = trace.vdiv
        if reference:
            title += " · Panel reference"
        self.set_info(title, settings, recompute=False)
        if reference:
            tip = ("Coupling and trigger level are panel readings and may differ from acquisition settings. "
                   "Sample rate and V/div come from the waveform.")
        elif cap.fresh is False:
            tip = "The frame may predate the current settings. Voltage conversion uses the current channel offsets."
        elif cap.fresh is None:
            tip = "This capture file has no acquisition freshness metadata."
        else:
            return
        self.plot.getPlotItem().titleLabel.setToolTip(tip)

    def title(self) -> str:
        return self.plot.getPlotItem().titleLabel.text

    def set_emphasis(self, channel: int | str | None) -> None:
        """Dim every channel (and math channel) but `channel` (None: all at full strength), its trigger-level
        line included. A math channel is named by its id ('M1')."""
        self._emphasis = channel
        for ch, curve in self.curves.items():
            colour = QColor(self.colours.get(ch, "#888888"))
            if channel is not None and ch != channel:
                colour = _blend(colour.name(), self._bg, self._dim())  # an opaque pen: overlapping strokes don't add up
            curve.setPen(pg.mkPen(colour, width=1))
        for ch, band in self.bands.items():
            fill = QColor(self.colours.get(ch, "#888888"))
            if channel is not None and ch != channel:
                fill = _blend(fill.name(), self._bg, self._dim())
            fill.setAlpha(70)                     # a pale band: the line and the other channel stay readable
            band.setBrush(pg.mkBrush(fill))
        self._style_math_curves()
        self._colour_level()

    def _dim(self) -> float:
        return DIM if getattr(self, "_dark", True) else DIM_LIGHT

    def _colour_level(self) -> None:
        ch = self._level_ch
        if ch is None:
            return
        colour = QColor(self.colours.get(ch, "#888888"))
        if self._emphasis is not None and ch != self._emphasis:
            colour = _blend(colour.name(), self._bg, self._dim())
        self.level_marker.setPen(pg.mkPen(colour, style=Qt.DashLine, width=1))

    def _place_level_marker(self) -> None:
        try:
            level = float(edge_trigger(self._settings, "LEVel"))
        except ValueError:
            level = None
        src = edge_trigger(self._settings, "SOURce")[-1:]
        ch = int(src) if src in ("1", "2", "3", "4") else None
        if self._level_view is not None:
            self._level_view.removeItem(self.level_marker)
            self._level_view = None
        self._level_ch = None
        if (level is None or ch is None or ch not in self.curves or not self.channel_visible(ch)
                or not is_edge_trigger(self._settings)):
            self.level_marker.hide()                    # another trigger mode (or hidden channel)
            return
        self._level_view = self._views.get(ch, self._views[1])
        self._level_view.addItem(self.level_marker, ignoreBounds=True)
        self._level_ch = ch
        self._colour_level()
        self.level_marker.setValue(level)
        self.level_marker.show()

    # ---- data ---------------------------------------------------------------------------------
    def clear(self) -> None:
        for ch in list(self.curves):
            self._views.get(ch, self._views[1]).removeItem(self.curves.pop(ch))
        for ch in list(self.bands):
            self._views.get(ch, self._views[1]).removeItem(self.bands.pop(ch))
        self._traces = {}
        self._envelope = {}
        self._last_frame = None
        self._math_skipped = False
        self._recompute_math()                          # no inputs: nothing available, curves emptied
        self._sync_channel_buttons()
        self._limit_time(None)
        self.plot.setTitle(None)
        self._label_axes()
        self._place_level_marker()
        self._show_empty()

    def _skip_math_now(self, cap: Capture, started: float) -> bool:
        """Live frames only: when the last evaluation took longer than half the time since the previous frame,
        this frame keeps the previous math curves (the plot would fall behind the instrument otherwise).
        Never two frames in a row: the next frame evaluates and re-measures the cost, so a one-off slow
        evaluation cannot freeze the math for the rest of the session."""
        gap = None if self._last_frame is None else started - self._last_frame
        return bool(self._live and not self._math_skipped and gap is not None and gap > 0
                    and self._math_cost > gap / 2
                    and set(cap.traces) == set(self._traces) and self._math_results)

    # ---- what is drawn of a deep record -------------------------------------------------------
    # Each curve and band keeps its record, the pairs of the whole record and the samples `window` that
    # are drawn in detail. A record longer than the screen's budget is reduced again for the visible range.
    def _set_record(self, curve: pg.PlotDataItem, tr: Trace) -> np.ndarray:
        """Give `curve` a new record, drawn whole. Returns the values drawn."""
        curve.record, curve.window = tr, (0, len(tr.volts))
        curve.whole = t, v = _display_data(tr)
        curve.setData(t, v, skipFiniteCheck=bool(np.isfinite(v).all()))
        return v

    def _set_band(self, band: pg.PlotCurveItem, tr: Trace) -> None:
        band.record, band.window = tr, (0, len(tr.volts))
        band.whole = _band_data(tr)
        self._draw_band(band, band.whole)

    def _draw_band(self, band: pg.PlotCurveItem, data: tuple[np.ndarray, ...]) -> None:
        x, y, finite = _band_polygon(*data)
        band.setData(x, y, skipFiniteCheck=finite)

    def _reduce_for_view(self, *_a) -> None:
        """The time range or a record changed: draw the visible samples of every deep record from the record
        itself. The pairs of the whole record would show a zoomed-in glitch in the wrong shape."""
        t0, t1 = self.plot.getPlotItem().vb.viewRange()[0]
        for curve in (*self.curves.values(), *self._math_curves.values()):
            tr = getattr(curve, "record", None)
            if tr is None:
                continue
            window = _sample_window(tr, t0, t1, 2 * MAX_PAIRS)
            if window == curve.window:
                continue
            curve.window = window
            data = (curve.whole if window == (0, len(tr.volts))
                    else _splice(curve.whole, _display_data(_cut(tr, *window))))
            curve.setData(*data, skipFiniteCheck=bool(np.isfinite(data[1]).all()))
        for band in self.bands.values():
            tr = getattr(band, "record", None)
            if tr is None:
                continue
            window = _sample_window(tr, t0, t1, MAX_PAIRS)
            if window == band.window:
                continue
            band.window = window
            self._draw_band(band, band.whole if window == (0, len(tr.volts))
                            else _splice(band.whole, _band_data(_cut(tr, *window))))

    def show_capture(self, cap: Capture) -> None:
        started = self._clock()
        skip_math = self._skip_math_now(cap, started)
        self._math_skipped = skip_math
        self._last_frame = started
        for ch in [c for c in self.curves if c not in cap.traces]:
            curve = self.curves.pop(ch)
            self._views.get(ch, self._views[1]).removeItem(curve)
        for ch in [c for c in self.bands if c not in cap.traces]:
            band = self.bands.pop(ch)
            self._views.get(ch, self._views[1]).removeItem(band)
        new = set(cap.traces) != set(self._traces)
        self._traces = dict(cap.traces)
        self._envelope = {}
        for ch, tr in cap.traces.items():
            view = self._views.get(ch, self._views[1])
            curve = self.curves.get(ch)
            if curve is None:
                curve = _PeakPlotDataItem(pen=pg.mkPen(self.colours.get(ch, "#888888"), width=1),
                                          name=self._channel_name(ch, tr.unit),
                                          connect="finite")
                curve.setDownsampling(auto=True, method="peak")
                curve.setClipToView(True)
                view.addItem(curve)
                self.curves[ch] = curve
            v = self._set_record(curve, tr)   # decimated: the raw record is never copied here
            if tr.envelope is None:
                finite = v[np.isfinite(v)]
                if len(finite):
                    self._envelope[ch] = (float(finite.min()), float(finite.max()))
                if ch in self.bands:
                    view.removeItem(self.bands.pop(ch))
            else:
                # a min/max record: `volts` is the midpoint, so the line is the midpoint and the band around
                # it is what the instrument really saw; Fit and the axes follow the band, not the midpoint
                self._envelope[ch] = _envelope_bounds(tr)     # each side's finite samples, independently
                band = self.bands.get(ch)
                if band is None:
                    band = pg.PlotCurveItem(pen=pg.mkPen(width=0), fillLevel="enclosed", connect="finite")
                    band.setZValue(-1)                  # the band behind the line, never over it
                    view.addItem(band)
                    self.bands[ch] = band
                self._set_band(band, tr)
        self._sync_channel_buttons()
        if not skip_math:
            self._recompute_math()
        self._apply_visibility()
        shown = set(self._math_shown())
        for mid, curve in self._math_curves.items():
            curve.setVisible(mid in shown)
            curve.opts["name"] = self._math_header(mid)
        self.set_emphasis(self._emphasis)
        self._scale_vertical()
        if cap.traces:
            t0, t1 = _capture_span(cap.traces)
            self._limit_time(None)                      # the last capture's limits must not clip this one
            if t1 > t0:
                self.plot.setXRange(t0, t1, padding=0)
                span = t1 - t0
                if new or all(c.value() == 0.0 for c in self.cursors) or not all(
                        t0 <= c.value() <= t1 for c in self.cursors):
                    for c, f in zip(self.cursors, (-0.1, 0.1)):
                        c.setValue(f * span)
                self._limit_time((t0, t1))
        else:
            self._limit_time(None)
        self._label_axes()
        self._place_level_marker()
        self._show_empty()
        self._update_readout()
        self._update_quick_stats()

    def _update_quick_stats(self) -> None:
        """Compact per-channel summary badges (Vpp, Vrms, Freq) shown in the non-compact plot footer."""
        if self._compact or not self._traces:
            self._stats_label.hide()
            return
        chips: list[str] = []
        muted = colours.muted(self._dark)
        val_fg = "#e6e9ef" if self._dark else "#181c24"
        for ch in sorted(self._traces):
            if not self.channel_visible(ch):
                continue
            tr = self._traces[ch]
            label = self._channel_name(ch, tr.unit)
            accent = colours.text(ch, self._dark)
            bits: list[str] = []
            # a min/max record: `volts` is the middle of each pair, so peak-to-peak comes from the pairs
            # and there is no rms to give
            env = None if tr.envelope is None else self._envelope.get(ch)
            try:
                vpp = tr.vpp() if tr.envelope is None else None if env is None else env[1] - env[0]
                if vpp is not None and np.isfinite(vpp):
                    bits.append(f"{_fmt_cursor(float(vpp), tr.unit, 3)}pp")
            except Exception:  # noqa: BLE001
                pass
            try:
                rms = tr.rms() if tr.envelope is None else None
                if rms is not None and np.isfinite(rms):
                    bits.append(f"{_fmt_cursor(float(rms), tr.unit, 3)} rms")
            except Exception:  # noqa: BLE001
                pass
            try:
                freq = tr.freq()
                if freq is not None and np.isfinite(freq) and freq > 0:
                    bits.append(_fmt_cursor(float(freq), "Hz", 4))
            except Exception:  # noqa: BLE001
                pass
            if bits:
                chips.append(
                    f"<span style='color:{accent};font-weight:600'>{label}</span> "
                    f"<span style='color:{val_fg}'>{' · '.join(bits)}</span>"
                )
        if not chips:
            self._stats_label.hide()
            return
        sep = f" &nbsp;<span style='color:{muted}'>|</span>&nbsp; "
        self._stats_label.setText(sep.join(chips))
        self._stats_label.show()

    def _fit_envelope(self, ch: int, tr: Trace | None) -> tuple[float, float] | None:
        env = self._envelope.get(ch)
        if env is None and tr is not None:
            lo, hi = _finite_extreme(tr.volts, want_min=True), _finite_extreme(tr.volts, want_min=False)
            if lo is not None and hi is not None:
                return lo, hi
        return env

    def _scale_vertical(self, channels: tuple[int, ...] = (1, 2)) -> None:
        """Each channel on the scope's divisions (or fitted to its signal), with ticks on the divisions.
        Channels above 2 share the left view, so a change to one rescales CH1's side."""
        left, own = self._place_math()
        for (_ax, vb), mids in zip(self._math_sides, own):
            self._fit_range(vb, self._math_envelopes(mids))
        for ch in dict.fromkeys(1 if c > 2 else c for c in channels):
            side = _AXIS.get(ch)
            if side is None:
                continue
            ax, vb, tr = self.plot.getAxis(side), self._views[ch], self._traces.get(ch)
            ch_shown = tr is not None and self.channel_visible(ch)
            left_with_math = ch == 1 and bool(left)
            extra = [c for c in sorted(self._traces) if c > 2 and self.channel_visible(c)] if ch == 1 else []
            if not ch_shown and not left_with_math and not extra:
                ax.setTicks(None)
                continue
            in_its_unit = ch_shown or left_with_math and tr is not None and self._math_results[left[0]].unit == tr.unit
            rng = division_range(tr, self._settings) if tr is not None and not self.fitted and in_its_unit else None
            if rng is None:                             # fitted, or the scale is unknown
                ax.setTicks(None)
                envs: list[tuple[float, float]] = []
                if ch_shown:
                    env = self._fit_envelope(ch, tr)
                    if env is not None:
                        envs.append(env)
                for c in extra:
                    env = self._fit_envelope(c, self._traces[c])
                    if env is not None:
                        envs.append(env)
                if left_with_math:
                    envs += self._math_envelopes(left)
                self._fit_range(vb, envs)
                continue
            lo, hi = rng
            vdiv = (hi - lo) / (2 * DIVS)
            vb.setYRange(lo, hi, padding=0.02)
            ticks = [(lo + k * vdiv, f"{lo + k * vdiv:.4g}") for k in range(2 * DIVS + 1)]
            ax.setTicks([ticks, []])

    def _math_envelopes(self, mids: list[str]) -> list[tuple[float, float]]:
        finite = (r.volts[np.isfinite(r.volts)] for r in (self._math_results[m] for m in mids))
        return [(float(v.min()), float(v.max())) for v in finite if len(v)]

    @staticmethod
    def _fit_range(vb: pg.ViewBox, envs: list[tuple[float, float]]) -> None:
        if envs:
            lo = min(a for a, _ in envs)
            hi = max(b for _, b in envs)
            # the margin follows the signal's size; a flat one (to rounding) needs a fixed one
            flat = hi - lo <= 1e-9 * max(abs(lo), abs(hi))
            pad = 1e-3 if flat else (hi - lo) * 0.08
            vb.setYRange(lo - pad, hi + pad, padding=0)

    def _limit_time(self, span: tuple[float, float] | None) -> None:
        """Keep zoom, pan and the cursors within the captured record (None: no limits, nothing shown)."""
        if span is None or not span[1] > span[0]:
            self._time_limits = dict(xMin=-NO_LIMIT, xMax=NO_LIMIT, maxXRange=None)
            bounds = (None, None)
        else:
            t0, t1 = span
            self._time_limits = dict(xMin=t0, xMax=t1, maxXRange=t1 - t0)
            bounds = (t0, t1)
        for vb in (*self._views.values(), *(vb for _ax, vb in self._math_sides)):
            vb.setLimits(**self._time_limits)
        for c in self.cursors:
            c.setBounds(bounds)

    def zoom_to(self, t0: float, t1: float) -> None:
        self.plot.setXRange(t0, t1, padding=0)

    def _full_time(self) -> None:
        if self._traces:
            t0, t1 = _capture_span(self._traces)
            self.plot.setXRange(t0, t1, padding=0)

    def _set_mode(self, fitted: bool) -> None:
        self.fitted = fitted
        (self.fit_button if fitted else self.reset_button).setChecked(True)

    def fit(self) -> None:
        """Whole capture, each channel scaled to its own signal."""
        self._set_mode(True)
        self._full_time()
        self._scale_vertical()

    def reset_view(self) -> None:
        """Whole capture on the scope's divisions."""
        self._set_mode(False)
        self._full_time()
        self._scale_vertical()

    def set_cursors(self, t1: float, t2: float) -> None:
        self.cursors[0].setValue(t1)
        self.cursors[1].setValue(t2)
        self._update_readout()

    def _value_at(self, tr: Trace, t: float) -> float | None:
        if len(tr.volts) == 0 or not math.isfinite(t) or tr.srate <= 0:
            return None
        # Off the record means off the record even within one sample of an endpoint, where
        # rounding to the nearest sample would land on that endpoint's value.
        first = -tr.trigger_index / tr.srate
        last = (len(tr.volts) - 1 - tr.trigger_index) / tr.srate
        if t < first or t > last:
            return None
        i = int(round(t * tr.srate)) + tr.trigger_index
        val = float(tr.volts[i])
        return val if math.isfinite(val) else None

    def _make_readout_label(self, text: str, align: Qt.AlignmentFlag, *,
                            font: QFont | None = None, min_width: int = 0) -> QLabel:
        lbl = QLabel(text)
        lbl.setWordWrap(False)
        lbl.setAlignment(align)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if font is not None:
            lbl.setFont(font)
        if min_width:
            lbl.setMinimumWidth(min_width)
        return lbl

    def _clear_readout(self) -> None:
        while self._readout_grid.count():
            item = self._readout_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        for c in range(self._readout_grid.columnCount()):
            self._readout_grid.setColumnStretch(c, 0)
        self._readout_cols = ()
        self._readout_headers = {}
        self._readout_cells = {}
        self._readout_rows = []
        self.readout.hide()
        self._readout_scroll.hide()
        self._compact_readout.clear()
        self._compact_readout.setToolTip("")
        self._compact_readout.hide()

    def _sync_readout_height(self, *_a) -> None:
        if not self._readout_rows:
            return
        self.readout.ensurePolished()
        self._readout_grid.invalidate()
        self._readout_grid.activate()
        row_h = max(self.readout.fontMetrics().height(), QFontMetrics(self._readout_value_font).height())
        sum_rows = sum(
            max((w.sizeHint().height() for w in row if w is not None), default=row_h)
            for row in self._readout_rows
        )
        n_rows = len(self._readout_rows)
        min_rows_h = max(sum_rows, n_rows * row_h) + max(n_rows - 1, 0) * max(self._readout_grid.verticalSpacing(), 0)
        h = max(self.readout.sizeHint().height(), min_rows_h) + 4
        hbar = self._readout_scroll.horizontalScrollBar()
        if hbar.maximum() > 0:
            h += hbar.sizeHint().height()
        if h != self._readout_scroll.minimumHeight():
            self._readout_scroll.setFixedHeight(h)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_readout_height()

    def _style_readout_headers(self) -> None:
        for ch, lbl in self._readout_headers.items():
            colour = math_colour(ch, self._dark) if isinstance(ch, str) else self.colours.get(ch, self._fg)
            lbl.setStyleSheet(f"color: {colour};")

    def _readout_col_width(self, ch: int | str, name: str, u: str, hdr_font: QFont) -> int:
        return _column_width((u,), _channel_header(name, u), self._readout_value_font, hdr_font)

    def _rebuild_readout(self, cols: tuple[tuple[int | str, str, str], ...]) -> None:
        self._clear_readout()
        self._readout_cols = cols
        hdr_font = self.readout.font()
        time_w = _column_width(("s", "Hz"), "Time", self._readout_value_font, hdr_font)
        col_widths = [time_w] + [self._readout_col_width(ch, name, u, hdr_font) for ch, name, u in cols]
        total_cols = 2 + len(cols)
        rows: list[list[QLabel | None]] = [[None] * total_cols for _ in range(5)]

        # Header row: Time + one per shown channel (and one per shown math channel)
        time_hdr = self._make_readout_label("Time", Qt.AlignRight | Qt.AlignVCenter, min_width=time_w)
        self._readout_grid.addWidget(time_hdr, 0, 1)
        rows[0][1] = time_hdr
        for idx, (ch, name, u) in enumerate(cols):
            col = 2 + idx
            hdr = self._make_readout_label(_channel_header(name, u), Qt.AlignRight | Qt.AlignVCenter,
                                           min_width=col_widths[1 + idx])
            self._readout_grid.addWidget(hdr, 0, col)
            self._readout_headers[ch] = hdr
            rows[0][col] = hdr

        # Row labels + value cells
        for r, title in enumerate(("Cursor A", "Cursor B", "Δ (B − A)", "1/Δt"), start=1):
            rlbl = self._make_readout_label(title, Qt.AlignLeft | Qt.AlignVCenter)
            self._readout_grid.addWidget(rlbl, r, 0)
            rows[r][0] = rlbl
            max_col = 2 if r == 4 else total_cols
            for c in range(1, max_col):
                cell = self._make_readout_label("", Qt.AlignRight | Qt.AlignVCenter,
                                                font=self._readout_value_font, min_width=col_widths[c - 1])
                self._readout_grid.addWidget(cell, r, c)
                self._readout_cells[(r, c)] = cell
                rows[r][c] = cell

        self._readout_grid.setColumnStretch(total_cols, 1)
        self._readout_rows = rows
        self._style_readout_headers()
        if self._compact:
            self.readout.hide()
            self._readout_scroll.hide()
            self._compact_readout.show()
        else:
            self.readout.show()
            self._readout_scroll.show()
            self._sync_readout_height()

    def readout_text(self) -> str:
        """Plain-text table of the cursor readout, one tab-separated line per row ('' when empty)."""
        if not self._readout_rows:
            return ""
        lines = []
        for row in self._readout_rows:
            cells = ["" if w is None else w.text() for w in row]
            while cells and cells[-1] == "":
                cells.pop()
            lines.append("\t".join(cells))
        return "\n".join(lines)

    def readout_value_cells(self) -> list[QLabel]:
        """The value QLabel cells in row-major order."""
        return [self._readout_cells[k] for k in sorted(self._readout_cells)]

    def _update_readout(self, *_a) -> None:
        if not self._traces:
            self._clear_readout()
            return
        col_list: list[tuple[int | str, str, str]] = [
            (ch, self._channel_name(ch, tr.unit), tr.unit)
            for ch, tr in sorted(self._traces.items())
            if self.channel_visible(ch)
        ]
        for mid in self._math_shown():
            col_list.append((mid, self._math_header(mid), self._math_results[mid].unit))
        cols = tuple(col_list)
        if cols != self._readout_cols:
            self._rebuild_readout(cols)
        t1, t2 = (c.value() for c in self.cursors)
        dt = t2 - t1
        self._readout_cells[(1, 1)].setText(_fmt_cursor(t1, "s"))
        self._readout_cells[(2, 1)].setText(_fmt_cursor(t2, "s"))
        self._readout_cells[(3, 1)].setText(_fmt_cursor(dt, "s"))
        self._readout_cells[(4, 1)].setText(_fmt_cursor(abs(1 / dt), "Hz") if dt else "–")
        for idx, (ch, _name, u) in enumerate(cols):
            tr = self._math_results[ch] if isinstance(ch, str) else self._traces[ch]
            assert isinstance(tr, Trace)
            a, b = self._value_at(tr, t1), self._value_at(tr, t2)
            col = 2 + idx
            self._readout_cells[(1, col)].setText(_fmt_cursor(a, u))
            self._readout_cells[(2, col)].setText(_fmt_cursor(b, u))
            self._readout_cells[(3, col)].setText(_fmt_cursor(b - a, u) if a is not None and b is not None else "–")
        if self._compact:
            a_vals = ", ".join(f"{name} {self._readout_cells[(1, 2 + idx)].text()}" for idx, (_c, name, _u) in enumerate(cols))
            b_vals = ", ".join(f"{name} {self._readout_cells[(2, 2 + idx)].text()}" for idx, (_c, name, _u) in enumerate(cols))
            t1_s = self._readout_cells[(1, 1)].text()
            t2_s = self._readout_cells[(2, 1)].text()
            dt_s = self._readout_cells[(3, 1)].text()
            freq_s = self._readout_cells[(4, 1)].text()
            a_part = f"A {t1_s} ({a_vals})" if a_vals else f"A {t1_s}"
            b_part = f"B {t2_s} ({b_vals})" if b_vals else f"B {t2_s}"
            dt_part = f"Δt {dt_s}" + (f" ({freq_s})" if freq_s != "–" else "")
            self._compact_readout.setText(f"{a_part}   {b_part}   {dt_part}")
            self._compact_readout.setToolTip(self.readout_text())
        else:
            self._sync_readout_height()
