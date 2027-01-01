"""Qt-free analysis runner shared by the Analyse tab and the report export.

`run` never raises for signal problems (they become `AnalysisResult.error`); an unknown tool/kind or a bad
parameter is a caller bug and raises ValueError.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import numpy as np

from metrideck.analysis import Event, Spectrum, Stats, UnusableSignal
from metrideck.records.math_channels import MATH_IDS, _default_name, evaluate, parse_defs, to_json
from metrideck.waveform import Capture, Trace

TOOLS = ("events", "stats", "spectrum", "measurements")
EVENT_KINDS = ("pulses", "gaps", "runts", "outside", "period_outliers")
STAT_KINDS = ("periods", "widths", "duty", "histogram")
CLIPPED = "signal clipped (beyond the ADC range at this V/div); capture it again with a larger scale"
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
    warning: str | None = None              # the result stands, but this goes with it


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
    """Event analysis on one trace. The `Event` objects are forwarded unchanged from the finders: `index`
    counts from the first sample of the trace as given (non-finite ends included) and `time` is seconds from
    the trigger; the report export writes both fields as they are (math F4)."""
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
    clipped = trace.clipped
    if clipped and tool == "events" and params.get("kind") in ("runts", "outside"):    # as `check_no_events` does
        return AnalysisResult(tool, trace.channel, params, {}, error=f"no usable signal on CH{trace.channel}: {CLIPPED}")
    try:
        res = _RUNNERS[tool](trace, params)
        if clipped:
            res.warning = f"CH{trace.channel}: {CLIPPED}. Levels and spectrum are not those of the signal"
        return res
    except UnusableSignal as e:
        return AnalysisResult(tool, trace.channel, params, {}, error=f"no usable signal on CH{trace.channel}: {e}")


def entry(result: AnalysisResult, *, channel: int | str | None = None, math: dict | None = None,
          math_inputs: list[dict] | None = None) -> dict:
    """The sidecar form of a result (JSON-serialisable). `channel` overrides the result's (a math id such as
    "M1" for a math channel); `math` is the definition the result was made from, and `math_inputs` the
    definitions of the math channels it is built on (see `math_inputs_for`), both kept with the entry.
    A math entry should always carry `math_inputs`: one without it is re-run by `refresh_math_entries`."""
    out = {"tool": result.tool, "channel": result.channel if channel is None else channel,
           "params": dict(result.params), "summary": dict(result.summary), "error": result.error,
           "time": datetime.now().astimezone().isoformat(timespec="seconds")}
    if result.warning:
        out["warning"] = result.warning
    if math is not None:
        out["math"] = copy.deepcopy(math)
    if math_inputs is not None:
        out["math_inputs"] = copy.deepcopy(list(math_inputs))
    return out


def _is_math(channel: object) -> bool:
    """A stored channel that names a math channel ("M1"..."M4"); anything else is an input channel as before."""
    return isinstance(channel, str) and channel in MATH_IDS


def _math_rerun(e: dict, capture: Capture, math: list[dict],
                name_of: Callable[[int], str] = _default_name) -> AnalysisResult:
    mid, tool, params = e["channel"], e["tool"], dict(e.get("params") or {})
    res = evaluate(parse_defs(list(math)), dict(capture.traces), name_of=name_of).get(mid)
    if res is None:
        return AnalysisResult(tool, mid, params, {}, error=f"{mid} is not defined")
    if not isinstance(res, Trace):
        return AnalysisResult(tool, mid, params, {}, error=res)
    try:
        out = run(res, tool, params)
    except ValueError as err:
        return AnalysisResult(tool, mid, params, {}, error=str(err))
    return name_math(out, mid)


def name_math(result: AnalysisResult, mid: str) -> AnalysisResult:
    """The math trace's own number is a placeholder: name the math id in what the result says."""
    result.channel = mid
    result.error = result.error and result.error.replace("CH0", mid)
    result.warning = result.warning and result.warning.replace("CH0", mid)
    return result


def rerun(e: dict, capture: Capture, math: list[dict] = (),
          name_of: Callable[[int], str] = _default_name) -> AnalysisResult:
    """Re-run a stored entry's tool and params on `capture`. A math channel ("M1") is evaluated from `math`
    first; one that is unavailable comes back as an error result."""
    if _is_math(e["channel"]):
        return _math_rerun(e, capture, list(math), name_of=name_of)
    return run(capture.channel(int(e["channel"])), e["tool"], dict(e.get("params") or {}))


def math_inputs_for(mid: str, math: list[dict]) -> list[dict]:
    """The definitions of every math channel `mid` is built on, directly or through others, in the form
    `refresh_math_entries` compares (sorted by id). Ids not defined are left out: they show as "needs Mk"."""
    defs = parse_defs(list(math))
    by_id = {d.id: d for d in defs}
    seen: set[str] = set()
    stack = [mid]
    while stack:
        d = by_id.get(stack.pop())
        if d is None:
            continue
        for a in d.args:
            ref = a.get("math") if isinstance(a, dict) else None
            if isinstance(ref, str) and ref != mid and ref not in seen:
                seen.add(ref)
                stack.append(ref)
    return [to_json([by_id[i]])[0] for i in sorted(seen) if i in by_id]


def math_entry_current(e: dict, math: list[dict]) -> bool:
    """True when math entry `e` was made from the definition of its channel (and of the channels that is built
    on) as they are in `math` now: a result of an older definition must not be stored."""
    mid = e.get("channel")
    current = {d.id: to_json([d])[0] for d in parse_defs(list(math))}
    return (mid in current and e.get("math") == current[mid]
            and e.get("math_inputs") == math_inputs_for(mid, math))


def refresh_math_entries(entries: list, math: list[dict], capture: Capture,
                         name_of: Callable[[int], str] = _default_name) -> list:
    """The stored analyses after a change to the math definitions. An entry on a math id no longer defined is
    dropped. An entry is re-run and kept with the new snapshot when its own definition or the definitions it
    is built on (directly or through other math channels) differ from the stored ones - so a dependant of a
    changed or removed definition is re-run too. The rest (input channels included) are untouched, in order."""
    current = {d.id: to_json([d])[0] for d in parse_defs(list(math))}
    out = []
    for e in entries:
        if not (isinstance(e, dict) and _is_math(e.get("channel"))):
            out.append(e)
            continue
        mid = e["channel"]
        if mid not in current:
            continue
        inputs = math_inputs_for(mid, math)
        # a math entry saved without its snapshot is of unknown age: it is re-run once
        if "math_inputs" in e and e.get("math") == current[mid] and e["math_inputs"] == inputs:
            out.append(e)
        else:
            out.append(entry(rerun(e, capture, math, name_of=name_of),
                             channel=mid, math=current[mid], math_inputs=inputs))
    return out


def key_numbers(trace: Trace) -> dict[str, float | None]:
    """The report's key-number table. The extremes of a min/max record are those of its pairs, not of the middle
    between them."""
    vpp, vmin, vmax = trace.vpp(), trace.vmin(), trace.vmax()
    if trace.envelope is not None:
        low, high = (np.asarray(side, float) for side in trace.envelope)
        low, high = low[np.isfinite(low)], high[np.isfinite(high)]
        if len(low) and len(high):
            vmin, vmax = float(low.min()), float(high.max())
            vpp = vmax - vmin
    return {"freq": _round_sig(_num(trace.freq()), timing_digits(trace)), "vpp": _num(vpp), "vmin": _num(vmin),
            "vmax": _num(vmax), "duty": _num(trace.duty()), "rise_time": _num(trace.rise_time())}
