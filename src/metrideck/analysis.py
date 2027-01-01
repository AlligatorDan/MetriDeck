"""Analysis of sampled waveforms: edges, event finders, cycle statistics, histograms and spectra.

Plain numpy functions over (volts, srate). Times are seconds relative to the trigger sample, which defaults to
the middle sample (`len(volts) // 2`, where the DSO2D15 puts it). Traces reach these through `trace.find`,
`trace.stats` and `trace.spectrum()`.

No per-sample Python loops: everything runs on 8M-sample records in well under a few seconds.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

MIN_COUNTS = 3          # a signal (or a hysteresis band) narrower than this many ADC counts is unusable
DEFAULT_HYSTERESIS = 0.2   # fraction of the signal span (= +/-10 % about the mid-level)


class UnusableSignal(ValueError):
    """The signal can't be analysed with these thresholds (too small, or a level outside it). A check treats
    this as a failure, like "no signal"; it is a ValueError so plain callers can catch either."""


@dataclass(frozen=True)
class Event:
    """One found event. `index` is the sample it starts at, counted from the first sample of the trace as
    given (non-finite ends included); `time` is seconds from the trigger; `width` is its duration in s
    (0 for instants); `value` is the peak (runts, outside excursions) or the level used."""
    kind: str
    index: int
    time: float
    width: float
    value: float


def trim_nonfinite(volts, trigger_index: int | None = None) -> tuple[np.ndarray, int]:
    """Trim leading and trailing non-finite samples, adjusting `trigger_index` so times stay unchanged."""
    v, tref, _ = _trim(volts, trigger_index)
    return v, tref


def _trim(volts, trigger_index: int | None = None) -> tuple[np.ndarray, int, int]:
    """As `trim_nonfinite`, and also the number of leading samples trimmed: an event's `index` counts from
    the untrimmed trace, so the finders add this offset back before building an `Event`."""
    v = np.asarray(volts, dtype=float)
    tref = _tref(len(v), trigger_index)
    finite = np.isfinite(v)
    if finite.all():
        return v, tref, 0
    if not finite.any():
        return np.zeros(0, dtype=float), 0, 0
    first = int(np.argmax(finite))
    last = len(v) - 1 - int(np.argmax(finite[::-1]))
    return v[first:last + 1], tref - first, first


def _contiguous(volts, trigger_index: int | None = None) -> tuple[np.ndarray, int, int]:
    """Trim outer non-finite tails and require a gap-free interior signal. Returns the trimmed samples,
    the trigger reference in trimmed coordinates, and the leading-trim offset."""
    v, tref, offset = _trim(volts, trigger_index)
    if len(v) == 0:
        raise UnusableSignal("signal has no finite samples")
    if not np.isfinite(v).all():
        raise UnusableSignal("has gaps (division by zero or no data) inside the capture; "
                             "timing, events and Spectrum need a gap-free signal")
    return v, tref, offset


# ---------------------------------------------------------------- levels and edges

def swing_levels(v: np.ndarray) -> tuple[float, float]:
    """(base, top) of a signal without gaps: the two levels it rests at, so that overshoot, ringing and spikes do not
    count. Where it does not rest (sine, triangle), these are its lowest and highest sample.

    A level is the median of the densest 8 % of the span within the lower or upper 40 %, if at least half of the
    samples there lie in it."""
    lo, hi = float(v.min()), float(v.max())
    if not hi > lo:
        return lo, hi

    def rest(near: np.ndarray, otherwise: float) -> float:
        counts, at = np.histogram(near, bins=100, range=(lo, hi))
        dense = np.convolve(counts, np.ones(8, dtype=np.int64), mode="valid")
        k = int(np.argmax(dense))
        if 2 * int(dense[k]) < len(near):
            return otherwise
        return float(np.median(near[(near >= at[k]) & (near <= at[k + 8])]))

    span = hi - lo
    return rest(v[v <= lo + 0.4 * span], lo), rest(v[v >= hi - 0.4 * span], hi)


def _thresholds(v: np.ndarray, level, hysteresis, count, min_counts_span):
    vmax, vmin = float(v.max()), float(v.min())
    span = vmax - vmin
    if span <= 0 or (count is not None and span < min_counts_span * count):
        what = f"{span / count:.1f} counts" if count else f"{span:g} V"
        raise UnusableSignal(f"signal too small for edge detection (spans {what}; need {min_counts_span:g} counts)")
    if level is None:
        level = (vmax + vmin) / 2
    elif not vmin < level < vmax:
        raise UnusableSignal(f"level {level:g} V is outside the signal range ({vmin:g} .. {vmax:g} V)")
    if hysteresis is None:
        hysteresis = DEFAULT_HYSTERESIS * span
    else:
        if not hysteresis >= 0:                             # NaN too
            raise ValueError("hysteresis must be >= 0")
        if count is not None and hysteresis < MIN_COUNTS * count:
            raise ValueError(f"hysteresis {hysteresis:g} V is under {MIN_COUNTS} ADC counts "
                             f"({MIN_COUNTS * count:g} V): noise would make false edges")
    hi, lo = level + hysteresis / 2, level - hysteresis / 2
    if hi >= vmax or lo <= vmin:                # one threshold is never crossed: no edges, and a check would pass
        raise UnusableSignal(f"level {level:g} V is too close to the top or bottom of the signal ({vmin:g} .. "
                             f"{vmax:g} V): an edge has to pass {lo:g} V and {hi:g} V")
    return level, hi, lo


def _filled_state(v: np.ndarray, hi: float, lo: float) -> np.ndarray:
    """+1 above hi, -1 below lo, in between: the last state. A record that starts inside the band starts in the
    state of the side of the mid-level its first sample is on."""
    s = np.zeros(len(v), dtype=np.int8)
    s[v > hi] = 1
    s[v < lo] = -1
    if len(v) and s[0] == 0:
        s[0] = 1 if v[0] > (hi + lo) / 2 else -1
    idx = np.where(s != 0, np.arange(len(v)), 0)
    np.maximum.accumulate(idx, out=idx)
    return s[idx]


def edges(volts, level: float | None = None, hysteresis: float | None = None, *,
          min_counts_span: float = MIN_COUNTS, count: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Rising and falling edge sample indexes (Schmitt trigger).

    A rising edge is the first sample above `level + hysteresis/2` after the signal was below
    `level - hysteresis/2`; falling edges the reverse. Defaults: level = (max+min)/2, hysteresis = 20 % of the
    span. `count` is one ADC count in volts: with it, a signal spanning under 3 counts (or an explicit hysteresis
    under 3 counts) raises ValueError, as does a level outside the signal. A signal that starts between the two
    thresholds counts as high or low by the side of `level` it starts on, so its first edge may come from there.
    """
    v, _, _ = _contiguous(volts)
    _, hi, lo = _thresholds(v, level, hysteresis, count, min_counts_span)
    return _edges_at(v, hi, lo)


def _edges_at(v: np.ndarray, hi: float, lo: float) -> tuple[np.ndarray, np.ndarray]:
    st = _filled_state(v, hi, lo)
    d = np.diff(st)
    return np.flatnonzero(d == 2) + 1, np.flatnonzero(d == -2) + 1


def _edges_and_level(v, level, count, trigger_index: int | None = None):
    v, tref, offset = _contiguous(v, trigger_index)
    lvl, hi, lo = _thresholds(v, level, None, count, MIN_COUNTS)
    r, f = _edges_at(v, hi, lo)
    return v, lvl, r, f, tref, offset


def _tref(n: int, trigger_index: int | None) -> int:
    return n // 2 if trigger_index is None else int(trigger_index)


def _events(kind, idx, widths, values, srate, tref, offset) -> list[Event]:
    idx = np.asarray(idx, dtype=np.int64)
    widths = np.broadcast_to(np.asarray(widths, dtype=float), idx.shape)
    values = np.broadcast_to(np.asarray(values, dtype=float), idx.shape)
    times = (idx - tref) / srate
    idx = idx + offset                          # the index counts from the untrimmed trace
    return [Event(kind, int(i), float(t), float(w), float(x))
            for i, t, w, x in zip(idx.tolist(), times.tolist(), widths.tolist(), values.tolist())]


def _runs(mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Start (inclusive) and end (exclusive) indexes of the True runs of `mask`."""
    d = np.diff(mask.astype(np.int8), prepend=0, append=0)
    return np.flatnonzero(d == 1), np.flatnonzero(d == -1)


# ---------------------------------------------------------------- finders

def _no_nan(**given: float | None) -> None:
    """Nothing is narrower, longer or further off than NaN: with such a limit a check would find nothing and pass."""
    for name, value in given.items():
        if value is not None and np.isnan(value):
            raise ValueError(f"{name} is not a number")


def pulses(volts, srate: float, *, trigger_index: int | None = None, polarity: str = "positive",
           width_lt: float | None = None, width_gt: float | None = None, level: float | None = None,
           count: float | None = None) -> list[Event]:
    """Complete pulses narrower than `width_lt` and/or wider than `width_gt` (s). Glitch hunting = width_lt.
    polarity: "positive" (high pulses), "negative" (low pulses) or "either".

    A positive pulse runs from a rising edge to the next falling edge. Pulses cut off by the start or end of the
    record are not reported.
    """
    if width_lt is None and width_gt is None:
        raise ValueError("give width_lt and/or width_gt")
    _no_nan(width_lt=width_lt, width_gt=width_gt, level=level)
    if polarity not in ("positive", "negative", "either"):
        raise ValueError(f"polarity must be 'positive', 'negative' or 'either', not {polarity!r}")
    if polarity == "either":
        both = [pulses(volts, srate, trigger_index=trigger_index, polarity=p, width_lt=width_lt,
                       width_gt=width_gt, level=level, count=count) for p in ("positive", "negative")]
        return sorted(both[0] + both[1], key=lambda e: e.index)
    v, lvl, r, f, tref, offset = _edges_and_level(volts, level, count, trigger_index)
    start, end = (r, f) if polarity == "positive" else (f, r)
    j = np.searchsorted(end, start, side="right")
    ok = j < len(end)
    start, stop = start[ok], end[j[ok]]
    w = (stop - start) / srate
    keep = np.ones(len(w), dtype=bool)
    if width_lt is not None:
        keep &= w < width_lt
    if width_gt is not None:
        keep &= w > width_gt
    return _events("pulse", start[keep], w[keep], lvl, srate, tref, offset)


def gaps(volts, srate: float, *, longer_than: float, trigger_index: int | None = None,
         level: float | None = None, count: float | None = None, include_ends: bool = True) -> list[Event]:
    """Stretches with no edge longer than `longer_than` (s): dropouts, stuck lines.

    The stretch before the first edge and after the last one count too (their width is then a lower bound),
    unless `include_ends=False`: the record is centred on the trigger, so its ends hold no edges whenever the
    signal's half-period is longer than half the record - a stretch there says nothing about the signal.
    """
    _no_nan(longer_than=longer_than, level=level)
    v, lvl, r, f, tref, offset = _edges_and_level(volts, level, count, trigger_index)
    e = np.sort(np.concatenate([r, f]))
    bounds = np.concatenate([[0], e, [len(v)]])
    w = np.diff(bounds) / srate
    keep = w > longer_than
    if not include_ends:
        keep[0] = False                 # the record's ends are not a dropout between two edges
        keep[-1] = False
    return _events("gap", bounds[:-1][keep], w[keep], lvl, srate, tref, offset)


def _span_check(v: np.ndarray, count: float | None) -> None:
    if count is not None and float(v.max() - v.min()) < MIN_COUNTS * count:
        raise UnusableSignal(f"signal too small to analyse (spans {float(v.max() - v.min()) / count:.1f} counts; "
                             f"need {MIN_COUNTS})")


def runts(volts, srate: float, *, low: float, high: float, polarity: str = "positive",
          trigger_index: int | None = None, count: float | None = None) -> list[Event]:
    """Excursions that cross `low` but not `high` (positive), or cross `high` but not `low` (negative).

    `value` is the excursion's peak. Excursions cut off by the record ends are not reported. A signal that
    never crosses the starting threshold (`low` for positive, `high` for negative) raises UnusableSignal, as
    does (with `count`) one spanning under 3 ADC counts.
    """
    if not low < high:
        raise ValueError(f"low ({low:g}) must be below high ({high:g})")
    if polarity not in ("positive", "negative"):
        raise ValueError(f"polarity must be 'positive' or 'negative', not {polarity!r}")
    v, tref, offset = _contiguous(volts, trigger_index)
    _span_check(v, count)
    edge = low if polarity == "positive" else high
    if not v.min() < edge < v.max():
        raise UnusableSignal(f"the signal ({v.min():g} .. {v.max():g} V) never crosses "
                             f"{'low' if polarity == 'positive' else 'high'} = {edge:g} V")
    mask = v > low if polarity == "positive" else v < high
    s, e = _runs(mask)
    # reduceat spans start-to-next-start; masking the gaps confines each reduction to its own run. All runs take
    # part, also those cut off by the ends: the last complete one would otherwise reach into the one after it.
    masked = np.where(mask, v, -np.inf if polarity == "positive" else np.inf)
    peak = (np.maximum.reduceat(masked, s) if polarity == "positive" else np.minimum.reduceat(masked, s))
    bad = peak < high if polarity == "positive" else peak > low
    bad &= (s > 0) & (e < len(v))
    return _events("runt", s[bad], (e - s)[bad] / srate, peak[bad], srate, tref, offset)


def outside(volts, srate: float, *, lo: float, hi: float, trigger_index: int | None = None,
            count: float | None = None) -> list[Event]:
    """Contiguous excursions above `hi` or below `lo` (overshoot, spikes). `value` is the excursion's extreme.
    With `count`, a signal spanning under 3 ADC counts (no signal) raises UnusableSignal."""
    if not lo < hi:
        raise ValueError(f"lo ({lo:g}) must be below hi ({hi:g})")
    v, tref, offset = _contiguous(volts, trigger_index)
    _span_check(v, count)
    out = []
    for mask, red, fill in ((v > hi, np.maximum, -np.inf), (v < lo, np.minimum, np.inf)):
        s, e = _runs(mask)
        if len(s):
            peak = red.reduceat(np.where(mask, v, fill), s)
            out += _events("outside", s, (e - s) / srate, peak, srate, tref, offset)
    return sorted(out, key=lambda ev: ev.index)


def period_outliers(volts, srate: float, *, tol: float = 0.02, expected: float | None = None,
                    trigger_index: int | None = None, level: float | None = None,
                    count: float | None = None) -> list[Event]:
    """Cycles (rising edge to rising edge) whose period differs from `expected` (default: the median period)
    by more than `tol` (relative). `width` is the cycle's period. Without one whole cycle there is nothing to judge:
    that raises `UnusableSignal`, as a check would pass otherwise."""
    _no_nan(tol=tol, expected=expected, level=level)
    v, lvl, r, _f, tref, offset = _edges_and_level(volts, level, count, trigger_index)
    if len(r) < 2:
        raise UnusableSignal("no complete cycle in the record: it needs two rising edges")
    p = np.diff(r) / srate
    ref = float(np.median(p)) if expected is None else float(expected)
    bad = np.abs(p - ref) > tol * ref
    return _events("period", r[:-1][bad], p[bad], lvl, srate, tref, offset)


# ---------------------------------------------------------------- cycle statistics

@dataclass(frozen=True)
class Cycles:
    """Per-cycle measurements, one entry per complete cycle (rising edge to the next rising edge)."""
    rise_index: np.ndarray    # counted from the first sample of the trace as given
    period: np.ndarray        # s
    high_width: np.ndarray    # s
    low_width: np.ndarray     # s
    duty: np.ndarray          # %


@dataclass(frozen=True)
class Stats:
    count: int
    mean: float
    std: float               # RMS deviation (population); for periods this is the RMS jitter
    min: float
    max: float
    pk_pk: float


def describe(values) -> Stats:
    a = np.asarray(values, dtype=float)
    if not len(a):
        nan = float("nan")
        return Stats(0, nan, nan, nan, nan, nan)
    lo, hi = float(a.min()), float(a.max())
    return Stats(len(a), float(a.mean()), float(a.std()), lo, hi, hi - lo)


def cycles(volts, srate: float, *, level: float | None = None, count: float | None = None) -> Cycles:
    _v, _lvl, r, f, _tref, offset = _edges_and_level(volts, level, count)
    if len(r) < 2:
        empty = np.zeros(0)
        return Cycles(np.zeros(0, dtype=np.int64), empty, empty, empty, empty)
    j = np.searchsorted(f, r[:-1], side="right")
    ok = j < len(f)
    ok[ok] &= f[j[ok]] < r[1:][ok]          # the falling edge must lie inside its own cycle
    a, b = r[:-1][ok], r[1:][ok]
    fall = f[j[ok]]
    period = (b - a) / srate
    high = (fall - a) / srate
    return Cycles(a + offset, period, high, period - high, 100.0 * high / period)


MAX_COUNT_BINS = 65_536         # one bin per count up to a 16-bit record; finer ones have several counts in a bin


def histogram(volts, *, bins: int | None = None, count: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """(bin edges, counts). Default: one bin per ADC count (centred on the count) when `count` is given,
    else 256 bins over the range. A record with more than `MAX_COUNT_BINS` counts in its range has the same
    whole number of counts in every bin."""
    v, _ = trim_nonfinite(volts)
    v = v[np.isfinite(v)]
    if len(v) == 0:
        raise UnusableSignal("signal has no finite samples")
    if bins is None and count:
        lo = np.floor(v.min() / count + 0.5) - 0.5
        hi = np.floor(v.max() / count + 0.5) + 0.5
        per_bin = max(1.0, np.ceil((hi - lo) / MAX_COUNT_BINS))
        edges = (lo + per_bin * np.arange(np.ceil((hi - lo) / per_bin) + 1)) * count
        c, e = np.histogram(v, bins=edges)
        return e, c
    c, e = np.histogram(v, bins=bins or 256)
    return e, c


# ---------------------------------------------------------------- spectrum

_FLATTOP = (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368)
_GUARD = {"rect": 1, "hann": 2, "hamming": 2, "blackman": 3, "flattop": 5}   # main-lobe half-width, bins
WINDOWS = tuple(_GUARD)
UNITS = ("dBV", "Vrms", "V")


def _window(name: str, n: int) -> np.ndarray:
    x = 2 * np.pi * np.arange(n) / n           # periodic windows
    if name == "rect":
        return np.ones(n)
    if name == "hann":
        return 0.5 - 0.5 * np.cos(x)
    if name == "hamming":
        return 0.54 - 0.46 * np.cos(x)
    if name == "blackman":
        return 0.42 - 0.5 * np.cos(x) + 0.08 * np.cos(2 * x)
    a = _FLATTOP
    return a[0] - a[1] * np.cos(x) + a[2] * np.cos(2 * x) - a[3] * np.cos(3 * x) + a[4] * np.cos(4 * x)


def _from_vpk(vpk, unit):
    vpk = np.asarray(vpk, dtype=float)
    if unit == "V":
        return vpk
    vrms = vpk / np.sqrt(2)
    if unit == "Vrms":
        return vrms
    return 20 * np.log10(np.maximum(vrms, 1e-15))


def _to_vpk(a, unit):
    a = np.asarray(a, dtype=float)
    if unit == "V":
        return a
    if unit == "Vrms":
        return a * np.sqrt(2)
    return np.sqrt(2) * 10 ** (a / 20)


@dataclass(frozen=True)
class Spectrum:
    """Amplitude spectrum: a sine of A volts peak shows as A/sqrt(2) Vrms (or 20*log10 of that, dBV)."""
    freq: np.ndarray
    amplitude: np.ndarray
    unit: str
    window: str

    def _peak_at(self, k: int) -> tuple[float, float]:
        """Parabolic interpolation on log magnitude around bin k: (freq, amplitude in self.unit)."""
        df = self.freq[1] - self.freq[0] if len(self.freq) > 1 else 0.0
        db = 20 * np.log10(np.maximum(_to_vpk(self.amplitude[max(k - 1, 0):k + 2], self.unit), 1e-15))
        if 0 < k < len(self.freq) - 1 and len(db) == 3:
            a, b, c = db
            den = a - 2 * b + c
            top = b >= a and b >= c and den < 0     # else it is the slope of another peak: there is no top to look for
            p = 0.5 * (a - c) / den if top else 0.0
            # a flat-top window already reads the true amplitude in its top bin; interpolation over-corrects
            peak_db = b if self.window == "flattop" else b - 0.25 * (a - c) * p
        else:
            p, peak_db = 0.0, float(db[1 if k > 0 else 0])
        return float(self.freq[k] + p * df), float(_from_vpk(10 ** (peak_db / 20), self.unit))

    def peaks(self, n: int = 5, min_freq: float = 0.0) -> list[tuple[float, float]]:
        """The n strongest peaks above min_freq as (freq, amplitude), strongest first; side lobes of a
        stronger peak are skipped."""
        mag = _to_vpk(self.amplitude, self.unit)
        after = np.append(mag[2:], -np.inf)          # nothing comes after the last line: it can be a peak too
        loc = np.flatnonzero((mag[1:] >= mag[:-1]) & (mag[1:] > after)) + 1
        loc = loc[self.freq[loc] >= min_freq]
        loc = loc[np.argsort(mag[loc])[::-1]]
        guard = _GUARD[self.window]
        out: list[int] = []
        for k in loc[: max(50 * n, 200)].tolist():
            if all(abs(k - o) > guard for o in out):
                out.append(k)
                if len(out) == n:
                    break
        return [self._peak_at(k) for k in out]

    def thd(self, fundamental: float | None = None, harmonics: int = 5) -> float:
        """Total harmonic distortion in %: RMS of harmonics 2 .. harmonics+1 over the fundamental.
        The fundamental defaults to the strongest peak. Harmonics above Nyquist are left out. A record with too few
        cycles to tell the harmonics apart, or with no harmonic below Nyquist, raises ValueError."""
        levels = self._harmonics_vpk(fundamental, harmonics)
        if all(x is None for _k, _f, x in levels[1:]):
            raise ValueError(f"THD needs at least one harmonic of {levels[0][1]:g} Hz below half the sample rate "
                             f"({self.freq[-1]:g} Hz)")
        fund = levels[0][2]
        return 100.0 * float(np.sqrt(sum(x * x for _k, _f, x in levels[1:] if x))) / fund

    def harmonics(self, fundamental: float | None = None, harmonics: int = 5) -> list[tuple[int, float, float | None]]:
        """[(order, freq, amplitude in self.unit)] for the fundamental (order 1) and harmonics 2 .. harmonics+1
        below Nyquist; amplitude None where nothing could be measured."""
        return [(k, f, None if x is None else float(_from_vpk(x, self.unit)))
                for k, f, x in self._harmonics_vpk(fundamental, harmonics)]

    def _harmonics_vpk(self, fundamental: float | None, harmonics: int) -> list[tuple[int, float, float | None]]:
        df = self.freq[1] - self.freq[0]
        if fundamental is None:
            pk = self.peaks(1, min_freq=df / 2)
            if not pk:
                raise ValueError("no peak to use as the fundamental")
            fundamental = pk[0][0]
        guard = _GUARD[self.window]
        mag = _to_vpk(self.amplitude, self.unit)

        def amp_near(f, reach=guard):
            k = int(round(f / df))
            lo, hi = max(k - reach, 1), min(k + reach + 1, len(mag))
            if lo >= hi:
                return None
            kk = lo + int(np.argmax(mag[lo:hi]))
            return float(_to_vpk(self._peak_at(kk)[1], self.unit))

        fund = amp_near(fundamental)
        if not fund:
            raise ValueError(f"no fundamental at {fundamental:g} Hz")
        cycles = fundamental / df
        if cycles < guard + 0.75:
            raise ValueError(f"harmonics need at least {guard + 1} cycles in the record with the {self.window} "
                                 f"window; there are {cycles:.3g}")
        reach = min(guard, max(1, int(cycles - guard)))         # not as far as the skirt of the line before
        return [(1, float(fundamental), fund)] + [
            (k, float(k * fundamental), amp_near(k * fundamental, reach))
            for k in range(2, harmonics + 2) if k * fundamental < self.freq[-1]]


def spectrum(volts, srate: float, *, window: str = "hann", unit: str = "dBV", remove_dc: bool = True) -> Spectrum:
    """Amplitude spectrum (one-sided, amplitude-correct for sines) with window rect|hann|hamming|blackman|flattop
    and unit dBV|Vrms|V (V = peak volts)."""
    if window not in _GUARD:
        raise ValueError(f"unknown window {window!r}; choose from {', '.join(WINDOWS)}")
    if unit not in UNITS:
        raise ValueError(f"unknown unit {unit!r}; choose from {', '.join(UNITS)}")
    v, _, _ = _contiguous(volts)
    if len(v) < 2:
        raise UnusableSignal("Spectrum needs at least 2 samples")
    if remove_dc:
        v = v - v.mean()
    w = _window(window, len(v))
    vpk = np.abs(np.fft.rfft(v * w)) * 2 / w.sum()
    vpk[0] /= 2                                  # DC is not doubled
    if len(v) % 2 == 0:
        vpk[-1] /= 2                             # the Nyquist bin is one line, not a pair: it is not doubled
    if unit != "V":                              # these two are no sines: their RMS value is their amplitude
        vpk[0] *= np.sqrt(2)
        if len(v) % 2 == 0:
            vpk[-1] *= np.sqrt(2)
    return Spectrum(np.fft.rfftfreq(len(v), 1 / srate), _from_vpk(vpk, unit), unit, window)
