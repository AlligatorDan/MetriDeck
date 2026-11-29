"""Qt-free analysis runner shared by the Analyse tab and the report export.

`run` never raises for signal problems (they become `AnalysisResult.error`); an unknown tool/kind or a bad
parameter is a caller bug and raises ValueError.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from hantek_dso2000.analysis import Event, Spectrum, Stats, UnusableSignal
from hantek_dso2000.waveform import Capture, Trace

TOOLS = ("events", "stats", "spectrum", "measurements")
EVENT_KINDS = ("pulses", "gaps", "runts", "outside", "period_outliers")
STAT_KINDS = ("periods", "widths", "duty", "histogram")
DEFAULT_SPECTRUM = {"window": "hann", "unit": "dBV", "peaks": 5, "harmonics": 5}


@dataclass
class AnalysisResult:
    tool: str
    channel: int
    params: dict
    summary: dict[str, float | int | str | None]
    events: list[Event] | None = None
    spectrum: Spectrum | None = None
    histogram: tuple[np.ndarray, np.ndarray] | None = None
    error: str | None = None


def _num(x):
    """A JSON-native number: NaN/inf/None -> None, numpy scalars -> int/float."""
    if x is None:
        return None
    if isinstance(x, (bool, np.bool_)):
        return bool(x)
    if isinstance(x, (int, np.integer)):
        return int(x)
    f = float(x)
    return f if math.isfinite(f) else None


def _stats_summary(s: Stats) -> dict:
    return {"count": int(s.count), "mean": _num(s.mean), "std": _num(s.std), "min": _num(s.min),
            "max": _num(s.max), "pk_pk": _num(s.pk_pk)}


def _call(fn, **kw):
    try:
        return fn(**kw)
    except TypeError as e:                      # unknown / missing keyword: a caller bug
        raise ValueError(f"bad parameters {kw!r}: {e}") from e


def _events(tr: Trace, p: dict) -> AnalysisResult:
    kind = p.get("kind")
    if kind not in EVENT_KINDS:
        raise ValueError(f"unknown event kind {kind!r}; choose from {', '.join(EVENT_KINDS)}")
    kw = {k: v for k, v in p.items() if k != "kind"}
    evs = _call(getattr(tr.find, kind), **kw)
    first = evs[0].time if evs else None
    return AnalysisResult("events", tr.channel, p, {"count": len(evs), "first_time_s": _num(first)}, events=evs)


def _stats(tr: Trace, p: dict) -> AnalysisResult:
    kind = p.get("kind")
    if kind not in STAT_KINDS:
        raise ValueError(f"unknown stats kind {kind!r}; choose from {', '.join(STAT_KINDS)}")
    level = p.get("level")
    if kind == "histogram":
        edges, counts = tr.stats.histogram(bins=p.get("bins"))
        summ = {"bins": int(len(counts)), "min": _num(tr.vmin()), "max": _num(tr.vmax())}
        return AnalysisResult("stats", tr.channel, p, summ, histogram=(edges, counts))
    if kind == "periods":
        s = tr.stats.periods(level)
    elif kind == "widths":
        s = tr.stats.widths(p.get("polarity", "positive"), level)
    else:
        s = tr.stats.duty(level)
    if s.count == 0:
        raise UnusableSignal("no complete cycles (no edges) found")
    summ = _stats_summary(s)
    if kind == "periods":
        summ["freq"] = _num(1.0 / s.mean) if s.mean else None
    return AnalysisResult("stats", tr.channel, p, summ)


def _spectrum(tr: Trace, p: dict) -> AnalysisResult:
    q = {**DEFAULT_SPECTRUM, **p}
    sp = tr.spectrum(window=q["window"], unit=q["unit"])
    n, h = int(q["peaks"]), int(q["harmonics"])
    summ: dict = {}
    for i, (f, a) in enumerate(sp.peaks(n, min_freq=sp.freq[1] / 2 if len(sp.freq) > 1 else 0.0), 1):
        summ[f"peak{i}_hz"], summ[f"peak{i}_amp"] = _num(f), _num(a)
    try:
        summ["thd_pct"] = _num(sp.thd(harmonics=h))
        for k, f, a in sp.harmonics(harmonics=h):   # h1 = the fundamental
            summ[f"h{k}_hz"], summ[f"h{k}_amp"] = _num(f), _num(a)
    except UnusableSignal:
        raise
    except ValueError:                           # no peak / fundamental to measure against
        summ["thd_pct"] = None
    if len(sp.amplitude) > 2:                    # the median level (DC bin left out): peaks near it are noise
        summ["noise_amp"] = _num(np.median(sp.amplitude[1:]))
    return AnalysisResult("spectrum", tr.channel, q, summ, spectrum=sp)


def timing_digits(tr: Trace) -> int:
    """Significant digits the frequency and period really have: edges fall on whole samples, so a period averaged
    over N samples is good to about 1/N. 4 k points: 4 digits ('1 kHz'); 400 k: 6 ('999.997 Hz')."""
    e = tr._edges()
    span = int(e[0][-1] - e[0][0]) if e is not None and len(e[0]) >= 2 else 0
    return min(6, max(4, int(math.log10(span)) + 1)) if span > 0 else 4


def _round_sig(v: float | None, digits: int) -> float | None:
    return float(f"{v:.{digits}g}") if v is not None else None


def _measurements(tr: Trace, p: dict) -> AnalysisResult:
    d = timing_digits(tr)
    return AnalysisResult("measurements", tr.channel, p, {
        "freq": _round_sig(_num(tr.freq()), d), "period": _round_sig(_num(tr.period()), d),
        "vpp": _num(tr.vpp()), "vmin": _num(tr.vmin()),
        "vmax": _num(tr.vmax()), "mean": _num(tr.mean()), "rms": _num(tr.rms()), "duty": _num(tr.duty()),
        "rise_time": _num(tr.rise_time())})


_RUNNERS = {"events": _events, "stats": _stats, "spectrum": _spectrum, "measurements": _measurements}


def run(trace: Trace, tool: str, params: dict) -> AnalysisResult:
    """Run one analysis. Signal problems -> `error` set (never an empty event list); caller bugs -> ValueError."""
    if tool not in _RUNNERS:
        raise ValueError(f"unknown analysis tool {tool!r}; choose from {', '.join(TOOLS)}")
    params = dict(params)
    try:
        return _RUNNERS[tool](trace, params)
    except UnusableSignal as e:
        return AnalysisResult(tool, trace.channel, params, {}, error=f"no usable signal on CH{trace.channel}: {e}")


def entry(result: AnalysisResult) -> dict:
    """The sidecar form of a result (JSON-serialisable)."""
    return {"tool": result.tool, "channel": result.channel, "params": dict(result.params),
            "summary": dict(result.summary), "error": result.error,
            "time": datetime.now().astimezone().isoformat(timespec="seconds")}


def rerun(e: dict, capture: Capture) -> AnalysisResult:
    """Re-run a stored entry's tool and params on `capture`."""
    return run(capture.channel(int(e["channel"])), e["tool"], dict(e.get("params") or {}))


def key_numbers(trace: Trace) -> dict[str, float | None]:
    """The report's key-number table."""
    return {"freq": _round_sig(_num(trace.freq()), timing_digits(trace)), "vpp": _num(trace.vpp()), "vmin": _num(trace.vmin()),
            "vmax": _num(trace.vmax()), "duty": _num(trace.duty()), "rise_time": _num(trace.rise_time())}
