"""Math channels: the Qt-free engine (definitions, names, units, evaluation).

A definition is stored in the sidecar as plain JSON (`{"id", "expr", "label"}`). This module parses it,
names it, works out its unit and evaluates it on waveform `Trace`s. It never talks to an instrument.
Two-input ops resample the second input onto the first's time-from-trigger grid, as the A - B view does.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from ..waveform import Trace
from ..quantities import eng

MATH_IDS = ("M1", "M2", "M3", "M4")
MAX_MATH = 4
UNIT_MAX = 8
INPUT_CHANNELS = (1, 2, 3, 4)


@dataclass(frozen=True)
class OpSpec:
    arity: int
    menu_label: str
    params: tuple[str, ...] = ()


OPS: dict[str, OpSpec] = {
    "add": OpSpec(2, "Add (+)"),
    "sub": OpSpec(2, "Subtract (−)"),
    "mul": OpSpec(2, "Multiply (×)"),
    "div": OpSpec(2, "Divide (÷)"),
    "neg": OpSpec(1, "Negate (−x)"),
    "abs": OpSpec(1, "Absolute value (|x|)"),
    "integrate": OpSpec(1, "Integrate (∫)"),
    "derivative": OpSpec(1, "Derivative (d/dt)"),
    "scale": OpSpec(1, "Scale (a·x + b)", ("a", "b", "unit")),
    "lowpass": OpSpec(1, "Low-pass filter", ("fc",)),
    "highpass": OpSpec(1, "High-pass filter", ("fc",)),
}

_MUL_UNITS = {("V", "A"): "W", ("A", "V"): "W", ("V", "V"): "V²", ("A", "A"): "A²"}
_DIV_UNITS = {("V", "A"): "Ω", ("W", "V"): "A", ("W", "A"): "V"}
_INTEGRAL_UNITS = {"W": "J", "A": "C"}
_TWO_INPUT = ("add", "sub", "mul", "div")


@dataclass(frozen=True)
class MathDef:
    id: str
    expr: dict
    label: str = ""
    label_key: bool = False                   # the stored entry had a "label" key (even if empty)
    extra: dict = field(default_factory=dict)  # other top-level keys, kept verbatim for newer readers

    @property
    def op(self) -> str:
        op = self.expr.get("op", "")
        return op if isinstance(op, str) else ""

    @property
    def args(self) -> list[dict]:
        args = self.expr.get("args", [])
        return args if isinstance(args, list) else []

    @property
    def params(self) -> dict:
        params = self.expr.get("params", {})
        return params if isinstance(params, dict) else {}


def _default_name(ch: int) -> str:
    return f"CH{ch}"


def parse_defs(raw: object) -> list[MathDef]:
    """Tolerant parse: drops non-dicts, unknown ids and repeated ids (the first wins). Unknown ops are kept."""
    if not isinstance(raw, list):
        return []
    seen: dict[str, MathDef] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        expr = item.get("expr")
        if not isinstance(mid, str) or mid not in MATH_IDS or mid in seen or not isinstance(expr, dict):
            continue
        label = item.get("label", "")
        label_ok = isinstance(label, str)
        extra = {k: copy.deepcopy(v) for k, v in item.items()
                 if k not in ("id", "expr") and not (k == "label" and label_ok)}
        seen[mid] = MathDef(id=mid, expr=copy.deepcopy(expr), label=label if label_ok else "",
                            label_key=label_ok and "label" in item, extra=extra)
    return sorted(seen.values(), key=lambda d: d.id)


def to_json(defs: list[MathDef]) -> list[dict]:
    out = []
    for d in defs:
        item: dict = {"id": d.id, "expr": copy.deepcopy(d.expr)}
        if d.label or d.label_key:
            item["label"] = d.label
        item.update(copy.deepcopy(d.extra))
        out.append(item)
    return out


def _ref(arg: object) -> int | str | None:
    """A leaf argument: an input channel (int) or a math id (str); None when malformed."""
    if not isinstance(arg, dict):
        return None
    if "ch" in arg:
        ch = arg["ch"]
        ok = isinstance(ch, int) and not isinstance(ch, bool) and ch in INPUT_CHANNELS
        return ch if ok else None
    if "math" in arg:
        mid = arg["math"]
        return mid if isinstance(mid, str) else None
    return None


def _name_ref(ref: int | str | None, name_of: Callable[[int], str]) -> str:
    if ref is None:
        return "?"
    return name_of(ref) if isinstance(ref, int) else ref


def _number(params: dict, key: str) -> float | None:
    v = params.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        v = float(v)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def _scale_unit(params: dict) -> str:
    u = params.get("unit", "")
    return u.strip()[:UNIT_MAX] if isinstance(u, str) else ""


def _generated_name(d: MathDef, name_of: Callable[[int], str]) -> str:
    op = d.op
    if op not in OPS:
        return f"?{op}"
    names = [_name_ref(_ref(a), name_of) for a in d.args]
    x = names[0] if names else "?"
    y = names[1] if len(names) > 1 else "?"
    if op == "add":
        return f"{x} + {y}"
    if op == "sub":
        return f"{x} − {y}"
    if op == "mul":
        return f"{x} × {y}"
    if op == "div":
        return f"{x} ÷ {y}"
    if op == "neg":
        return f"−{x}"
    if op == "abs":
        return f"|{x}|"
    if op == "integrate":
        return f"∫ {x}"
    if op == "derivative":
        return f"d/dt {x}"
    if op == "scale":
        a, b = _number(d.params, "a"), _number(d.params, "b")
        body = x if a == 1 else f"{'?' if a is None else format(a, 'g')}·{x}"
        if b is None:
            return f"{body} + ?"
        if b > 0:
            return f"{body} + {format(b, 'g')}"
        if b < 0:
            return f"{body} − {format(abs(b), 'g')}"
        return body
    fc = _number(d.params, "fc")
    fc_text = "?" if fc is None else eng(fc, "Hz")
    return f"{'LP' if op == 'lowpass' else 'HP'} {fc_text} {x}"


def display_name(d: MathDef, name_of: Callable[[int], str]) -> str:
    return d.label if d.label else _generated_name(d, name_of)


def result_unit(d: MathDef, unit_of: Callable[[int | str], str | None]) -> str | None:
    """The unit the definition produces, or None when the combination is not allowed (or an input is missing)."""
    op = d.op
    if op not in OPS or len(d.args) != OPS[op].arity:
        return None
    refs = [_ref(a) for a in d.args]
    if any(r is None for r in refs):
        return None
    units = [unit_of(r) for r in refs]
    if any(u is None for u in units):
        return None
    u1 = units[0]
    if op in ("add", "sub"):
        return u1 if units[1] == u1 else None
    if op == "mul":
        if not u1:
            return units[1]
        if not units[1]:
            return u1
        return _MUL_UNITS.get((u1, units[1]), f"{u1}·{units[1]}")
    if op == "div":
        if u1 == units[1]:
            return ""
        if not units[1]:
            return u1
        if not u1:
            return f"1/{units[1]}"
        return _DIV_UNITS.get((u1, units[1]), f"{u1}/{units[1]}")
    if op == "integrate":
        if not u1:
            return "s"
        return _INTEGRAL_UNITS.get(u1, f"{u1}·s")
    if op == "derivative":
        if not u1:
            return "1/s"
        return f"{u1}/s"
    if op == "scale":
        return _scale_unit(d.params) or u1
    return u1                                   # neg, abs, lowpass, highpass


def _align(t1: Trace, t2: Trace) -> np.ndarray:
    """The second input's volts on the first's time-from-trigger grid (NaN outside its span)."""
    n1, n2 = len(t1.volts), len(t2.volts)
    if n1 == 0:
        return np.array([], dtype=float)
    v2 = t2.volts.astype(float, copy=False)
    if n2 == 0 or t1.srate <= 0 or t2.srate <= 0:
        return np.full(n1, np.nan)
    if t1.srate == t2.srate and t1.trigger_index == t2.trigger_index and n1 == n2:
        return v2
    t1g = (np.arange(n1) - t1.trigger_index) / t1.srate
    t2g = (np.arange(n2) - t2.trigger_index) / t2.srate
    return np.interp(t1g, t2g, v2, left=np.nan, right=np.nan)


def _integrate(x: np.ndarray, srate: float) -> np.ndarray:
    """The running integral from the first sample with a value. It ends at the next gap: how much the signal added
    in there is not known, so every value after it would be wrong."""
    out = np.full(len(x), np.nan)
    good = ~np.isnan(x)
    if not good.any():
        return out
    a = int(np.argmax(good))
    rest = ~good[a:]
    b = a + int(np.argmax(rest)) if rest.any() else len(x)
    v = x[a:b]
    out[a] = 0.0
    out[a + 1:b] = np.cumsum((v[1:] + v[:-1]) * (0.5 / srate))
    return out


def _derivative(x: np.ndarray, srate: float) -> np.ndarray:
    if len(x) < 2:
        return np.full(len(x), np.nan)
    return np.gradient(x) * srate


def _filter(x: np.ndarray, srate: float, fc: float, highpass: bool) -> np.ndarray:
    """Zero-phase FFT filter with reflect padding; NaNs are interpolated for the filter and restored after."""
    n = len(x)
    out = np.full(n, np.nan)
    gaps = np.isnan(x)
    if n == 0 or gaps.all():
        return out
    v = x.astype(float, copy=True)
    if gaps.any():
        idx = np.arange(n)
        good = ~gaps
        v[gaps] = np.interp(idx[gaps], idx[good], x[good])
    pad = min(n, max(16, n // 10))
    padded = np.pad(v, pad, mode="reflect" if n > 1 else "edge")
    size = padded.size
    f = np.fft.rfftfreq(size, d=1.0 / srate)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ratio = (fc / f) if highpass else (f / fc)
        gain = 1.0 / np.sqrt(1.0 + ratio ** 4)
    y = np.fft.irfft(np.fft.rfft(padded) * gain, n=size)[pad:pad + n]
    y[gaps] = np.nan
    return y


def _compute(d: MathDef, inputs: list[Trace]) -> np.ndarray:
    first = inputs[0]
    x = first.volts.astype(float, copy=False)
    op = d.op
    if op in _TWO_INPUT:
        y = _align(first, inputs[1])
        if op == "add":
            return x + y
        if op == "sub":
            return x - y
        if op == "mul":
            return x * y
        out = np.full(len(x), np.nan)
        np.divide(x, y, out=out, where=y != 0)
        return out
    if op == "neg":
        return -x
    if op == "abs":
        return np.abs(x)
    if op == "integrate":
        return _integrate(x, first.srate)
    if op == "derivative":
        return _derivative(x, first.srate)
    if op == "scale":
        return _number(d.params, "a") * x + _number(d.params, "b")
    return _filter(x, first.srate, _number(d.params, "fc"), highpass=(op == "highpass"))


def _evaluate_one(d: MathDef, traces: dict[int, Trace], results: dict[str, Trace | str],
                  name_of: Callable[[int], str], unit_of: Callable[[int | str], str | None]) -> Trace | str:
    op = d.op
    if op not in OPS:
        return f"made by a newer Scope Desk ({op})"
    spec = OPS[op]
    if len(d.args) != spec.arity:
        return "invalid args"
    refs = [_ref(a) for a in d.args]
    if any(r is None for r in refs):
        return "invalid args"
    inputs: list[Trace] = []
    for ref in refs:
        if isinstance(ref, str):
            res = results.get(ref)
            if not isinstance(res, Trace):
                return f"needs {ref}"
            inputs.append(res)
        else:
            tr = traces.get(ref)
            if tr is None:
                return f"needs {name_of(ref)}"
            inputs.append(tr)
    names = [_name_ref(r, name_of) for r in refs]

    if op == "scale":
        for key in ("a", "b"):
            if _number(d.params, key) is None:
                return f"invalid {key}"
        if not isinstance(d.params.get("unit", ""), str):
            return "invalid unit"
    if op in ("lowpass", "highpass"):
        fc = _number(d.params, "fc")
        if fc is None:
            return "invalid fc"
        nyquist = inputs[0].srate / 2
        if not 0 < fc < nyquist:
            return f"cutoff must be between 0 and {eng(nyquist, 'Hz')}"

    unit = result_unit(d, unit_of)
    if unit is None:
        if op in ("add", "sub"):
            return f"{names[0]} and {names[1]} are in different units"
        return "invalid args"
    first = inputs[0]
    return Trace(channel=0, volts=_compute(d, inputs), srate=first.srate, vdiv=0.0,
                 offset=0.0, trigger_offset=first.trigger_offset,
                 sample_resolution=None, unit=unit, clipped_input=any(t.clipped for t in inputs))


def evaluate(defs: list[MathDef], traces: dict[int, Trace],
             name_of: Callable[[int], str] = _default_name) -> dict[str, Trace | str]:
    """Each def's id maps to its result Trace, or to the reason it has none. Evaluated in id order."""
    results: dict[str, Trace | str] = {}

    def unit_of(ref: int | str) -> str | None:
        if isinstance(ref, str):
            res = results.get(ref)
            return res.unit if isinstance(res, Trace) else None
        tr = traces.get(ref)
        return tr.unit if tr is not None else None

    for d in sorted(defs, key=lambda d: d.id):
        results[d.id] = _evaluate_one(d, traces, results, name_of, unit_of)
    return results


def all_traces(traces: dict[int, Trace], defs: list[MathDef],
               name_of: Callable[[int], str] = _default_name) -> dict[int | str, Trace]:
    """The input traces, then the math results that exist, by id."""
    out: dict[int | str, Trace] = dict(traces)
    results = evaluate(defs, traces, name_of)
    for mid in sorted(results):
        res = results[mid]
        if isinstance(res, Trace):
            out[mid] = res
    return out


def next_free_id(defs: list[MathDef]) -> str | None:
    used = {d.id for d in defs}
    return next((mid for mid in MATH_IDS if mid not in used), None)


def users_of(defs: list[MathDef], mid: str) -> list[str]:
    """The ids of the definitions that take `mid` directly as an input."""
    return [d.id for d in sorted(defs, key=lambda d: d.id) if any(_ref(a) == mid for a in d.args)]


def available_math_ids(raw_math: object, channels: list[int] | set[int]) -> list[str]:
    """Math ids (in order) whose op is known and whose leaf inputs are all present in `channels`."""
    ch_set = set(channels)
    avail: set[str] = set()
    out: list[str] = []
    for d in parse_defs(raw_math):
        spec = OPS.get(d.op)
        if spec is None or len(d.args) != spec.arity:
            continue
        refs = [_ref(a) for a in d.args]
        if all((isinstance(r, int) and r in ch_set) or (isinstance(r, str) and r in avail) for r in refs):
            avail.add(d.id)
            out.append(d.id)
    return out


def default_def(mid: str, traces: dict[int, Trace]) -> MathDef:
    """`sub` of the two lowest input channels that share a unit; otherwise `scale` of the lowest input."""
    chs = sorted(traces)
    for j, cj in enumerate(chs):
        for ci in chs[:j]:
            if traces[ci].unit == traces[cj].unit:
                return MathDef(id=mid, expr={"op": "sub", "args": [{"ch": ci}, {"ch": cj}]})
    lowest = chs[0] if chs else 1
    return MathDef(id=mid, expr={"op": "scale", "args": [{"ch": lowest}],
                                 "params": {"a": 1, "b": 0, "unit": ""}})
