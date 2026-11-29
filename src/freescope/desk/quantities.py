"""Labels, units and number formatting for analysis results, shared by the Analyse tab and the report (no Qt).

Every result key has a human label and a unit that depends on the tool and kind that produced it: the
statistics of `periods` are in seconds, of `duty` in percent, and so on.
"""
from __future__ import annotations

import math
import re

from ..units import eng_scale, format_eng, parse_eng

_PEAK = re.compile(r"^(?:peak|h)(\d+)_(hz|amp)$")

LABELS = {
    "freq": "Frequency", "period": "Period", "vpp": "Peak-to-peak", "vmin": "Minimum", "vmax": "Maximum",
    "mean": "Mean", "rms": "RMS", "duty": "Duty cycle", "rise_time": "Rise time (10–90 %)",
    "count": "Count", "std": "Standard deviation", "min": "Minimum", "max": "Maximum",
    "pk_pk": "Spread (max − min)", "first_time_s": "First event at", "bins": "Bins", "thd_pct": "THD",
    "noise_amp": "Noise floor (median)",
}
TOOL_LABELS = {"events": "Find events", "stats": "Statistics", "spectrum": "Spectrum",
               "measurements": "Measurements"}
KIND_LABELS = {"pulses": "pulses", "gaps": "gaps", "runts": "runts", "outside": "outside limits",
               "period_outliers": "period outliers", "periods": "periods", "widths": "pulse widths",
               "duty": "duty cycle", "histogram": "histogram"}
PARAM_LABELS = {
    "width_lt": ("narrower than", "s"), "width_gt": ("wider than", "s"), "level": ("level", "V"),
    "longer_than": ("longer than", "s"), "low": ("low", "V"), "high": ("high", "V"), "lo": ("below", "V"),
    "hi": ("above", "V"), "tol": ("tolerance", ""), "expected": ("expected period", "s"),
    "polarity": ("polarity", ""), "bins": ("bins", ""), "window": ("window", ""), "unit": ("unit", ""),
    "peaks": ("peaks", ""), "harmonics": ("harmonics above the fundamental", ""),
}
_MEASUREMENT_UNITS = {"freq": "Hz", "period": "s", "vpp": "V", "vmin": "V", "vmax": "V", "mean": "V",
                      "rms": "V", "duty": "%", "rise_time": "s"}
_STAT_UNITS = {"periods": "s", "widths": "s", "duty": "%", "histogram": "V"}


def label(key: str) -> str:
    m = _PEAK.match(key)
    if m:
        what = "frequency" if m.group(2) == "hz" else "level"
        if key.startswith("h"):
            return f"Fundamental {what}" if m.group(1) == "1" else f"Harmonic {m.group(1)} {what}"
        return f"Peak {m.group(1)} {what}"
    return LABELS.get(key, key.replace("_", " ").capitalize())


def unit(tool: str, params: dict | None, key: str) -> str:
    """The unit of `key` in a result of `tool` run with `params` ('' for counts)."""
    p = params or {}
    if key in ("count", "bins"):
        return ""
    if tool == "measurements":
        return _MEASUREMENT_UNITS.get(key, "")
    if tool == "stats":
        if key == "freq":
            return "Hz"
        return _STAT_UNITS.get(p.get("kind"), "")
    if tool == "events":
        return "s" if key == "first_time_s" else ""
    if tool == "spectrum":
        m = _PEAK.match(key)
        if m:
            return "Hz" if m.group(2) == "hz" else str(p.get("unit") or "dBV")
        if key == "noise_amp":
            return str(p.get("unit") or "dBV")
        return "%" if key == "thd_pct" else ""
    return ""


def eng(value: float, u: str = "", digits: int = 4) -> str:
    """format_eng with µ instead of the ASCII u for micro (e.g. '497.4 µs')."""
    text = format_eng(value, u, digits)
    num, _, rest = text.partition(" ")
    if rest.startswith("u") and rest[1:] == u:
        return f"{num} µ{u}"
    return text


def fmt(value, u: str = "", digits: int = 4) -> str:
    """One value for display: None -> '–', ints as is, % and dB plainly, everything else with an SI prefix."""
    if value is None:
        return "–"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, int) and not u:
        return str(value)
    if u == "%":
        return f"{value:.{digits}g} %"
    if u.startswith("dB"):
        return f"{value:.1f} {u}"
    return eng(float(value), u, digits)


_SPREAD_KEYS = ("mean", "min", "max", "freq")       # statistics shown with enough digits to see the spread


def stat_digits(summary: dict | None) -> int:
    """Significant digits that show a statistic's spread: '999.96 µs' and '1.00002 ms', not '1 ms' twice.

    Enough digits to resolve the standard deviation (two digits of it), at least 4 and at most 9."""
    s = summary or {}
    mean, std = s.get("mean"), s.get("std")
    if not isinstance(mean, (int, float)) or not isinstance(std, (int, float)) or not mean or std <= 0:
        return 4
    return max(4, min(9, math.ceil(math.log10(abs(mean) / std)) + 2))


def digits_for(tool: str, key: str, summary: dict | None) -> int:
    if tool == "stats" and key in _SPREAD_KEYS:
        return stat_digits(summary)
    if tool == "measurements" and key in ("freq", "period"):
        return 6                                    # the value is already rounded to its resolution (analyses)
    return 4


def parse_typed(text: str, unit: str = "") -> float:
    """A typed number, as the app prints it or shorter: '100 µs', '100us', '100u', '1e-4' (unit `s`)."""
    t = text.strip().replace(" ", "").replace("µ", "u")
    tail = t[-len(unit):] if unit else ""
    if unit and len(t) > len(unit) and (tail == unit or unit in ("V", "Hz") and tail.lower() == unit.lower()):
        t = t[: -len(unit)]                         # 'v' and 'hz' too; never 's' for 'S' ('ms' is not 'Ms')
    return parse_eng(t)


def fmt_result(tool: str, params: dict | None, key: str, value, summary: dict | None = None) -> str:
    return fmt(value, unit(tool, params, key), digits_for(tool, key, summary))


def scaled(value: float, u: str, digits: int = 4) -> tuple[float, str]:
    """A number for a spreadsheet cell, in the unit it is shown in: (497.4, 'µs'), (49.75, '%')."""
    if not u or u == "%" or u.startswith("dB") or value == 0 or not math.isfinite(value):
        return float(f"{value:.{max(digits, 6)}g}") if math.isfinite(value) else value, u
    scale, prefix = eng_scale(value, digits)
    return float(f"{value / scale:.{digits}g}"), ("µ" if prefix == "u" else prefix) + u


def _dbc(amp, fund, u: str) -> float | None:
    if amp is None or fund is None:
        return None
    if u.startswith("dB"):
        return amp - fund
    if amp <= 0 or fund <= 0:
        return None
    return 20 * math.log10(amp / fund)


SPECTRUM_HEADERS = ("", "Frequency", "Level", "Relative to fundamental")


NOISE_MARGIN_DB = 10.0         # a peak less than this far above the median level is "at the noise floor"


def _above_floor_db(amp, floor, u: str) -> float | None:
    if amp is None or floor is None:
        return None
    if u.startswith("dB"):
        return amp - floor
    if amp <= 0 or floor <= 0:
        return None
    return 20 * math.log10(amp / floor)


def _series(summary: dict, prefix: str) -> list[tuple[float, float | None]]:
    out, i = [], 1
    while f"{prefix}{i}_hz" in summary:
        out.append((summary[f"{prefix}{i}_hz"], summary.get(f"{prefix}{i}_amp")))
        i += 1
    return out


def spectrum_rows(summary: dict, u: str) -> list[tuple[str, str, str, str]]:
    """The fundamental, THD, the harmonics, the noise floor, then the strongest other peaks (harmonics left
    out), each with its level relative to the fundamental; peaks close to the noise floor say so."""
    fund = summary.get("h1_amp")
    harmonics = _series(summary, "h")
    rows = []

    def rel(a) -> str:
        r = _dbc(a, fund, u)
        return "–" if r is None else f"{r:.1f} dBc"

    for k, (f, a) in enumerate(harmonics, 1):
        if k == 1:
            rows.append(("Fundamental", fmt(f, "Hz"), fmt(a, u), ""))
            if "thd_pct" in summary:
                rows.append(("THD", "", fmt(summary["thd_pct"], "%"), ""))
        else:
            rows.append((f"Harmonic {k}", fmt(f, "Hz"), fmt(a, u), rel(a)))
    if not harmonics and "thd_pct" in summary:
        rows.append(("THD", "", fmt(summary["thd_pct"], "%"), ""))
    floor = summary.get("noise_amp")
    if floor is not None:
        rows.append(("Noise floor (median)", "", fmt(floor, u), rel(floor)))
    f1 = harmonics[0][0] if harmonics and harmonics[0][0] else None
    n = 0
    for f, a in _series(summary, "peak"):
        if f1 and f is not None and any(abs(f - hf) <= 0.02 * f1 for hf, _a in harmonics if hf is not None):
            continue                                    # already listed as the fundamental or a harmonic
        n += 1
        text = rel(a)
        above = _above_floor_db(a, floor, u)
        if above is not None and above < NOISE_MARGIN_DB:
            text += " (at the noise floor)"
        rows.append((f"Other peak {n}", fmt(f, "Hz"), fmt(a, u), text))
    return rows


def describe(tool: str, params: dict | None, channel) -> str:
    """'Statistics – periods, CH1' (the title of a stored analysis)."""
    p = params or {}
    kind = p.get("kind")
    head = TOOL_LABELS.get(tool, tool) + (f" – {KIND_LABELS.get(kind, kind)}" if kind else "")
    return f"{head}, CH{channel}"


def describe_params(params: dict | None) -> str:
    """'wider than 100 µs, level 2.5 V' (kind left out: it is in the title)."""
    parts = []
    for k, v in (params or {}).items():
        if k == "kind":
            continue
        name, u = PARAM_LABELS.get(k, (k.replace("_", " "), ""))
        parts.append(f"{name} {fmt(v, u) if isinstance(v, (int, float)) and not isinstance(v, bool) else v}")
    return ", ".join(parts)


def points(n: int) -> str:
    """One points format everywhere: 4 k, 40 k, 400 k, 4 M, 8 M."""
    if n >= 1_000_000 and n % 1_000_000 == 0:
        return f"{n // 1_000_000} M"
    if n >= 1000 and n % 1000 == 0:
        return f"{n // 1000} k"
    return str(n)
