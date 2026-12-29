"""Labels, units and number formatting for analysis results, shared by the Analyse tab and the report (no Qt).

Every result key has a human label and a unit that depends on the tool and kind that produced it: the
statistics of `periods` are in seconds, of `duty` in percent, and so on.
"""
from __future__ import annotations

import math
import re
from datetime import datetime

from ..units import eng_scale, format_eng, parse_eng

_PEAK = re.compile(r"^(?:peak|h)(\d+)_(hz|amp)$")


def normalize_channel(ch: object) -> int | None:
    """Normalise a saved analysis channel (int or numeric string such as '1') to int; None if invalid."""
    if isinstance(ch, bool):
        return None
    if isinstance(ch, int):
        return ch
    if isinstance(ch, str):
        try:
            return int(ch.strip())          # what int() accepts ("0_1", " 2 "); a huge digit string raises
        except ValueError:
            return None
    return None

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

# The names a chart axis uses for a trace's unit (G11). Anything not listed, and every dB unit, is its own
# name: 'dBV (dBV)' rather than an invented word, and an unknown unit is shown as the instrument said it.
UNIT_NAMES = {"V": "Volts", "A": "Amps", "Ω": "Ohms", "F": "Farads", "s": "Seconds", "Hz": "Hertz",
              "°": "Degrees", "°C": "Degrees Celsius", "°F": "Degrees Fahrenheit", "%": "Percent"}

# G9: these take no SI prefix - 'm°C' and 'mdBV' are not a thing, in either direction.
NO_PREFIX_UNITS = frozenset({"°", "°C", "°F", "%", "dBm50", "dBm600", "dBV", "dBA"})
_PLAIN = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def unit_name(unit: str) -> str:
    """What an axis is called for values in `unit`: 'A' -> 'Amps', 'dBV' -> 'dBV'."""
    return UNIT_NAMES.get(unit, unit)


def axis_title(unit: str) -> str:
    """A chart axis title for `unit`: 'Volts (V)' (as today), 'Amps (A)', 'Value' when dimensionless."""
    if not unit:
        return "Value"
    return f"{unit_name(unit)} ({unit})"


def short_channel_label(ch: int, settings: dict | None, *, unit: str = "V") -> str:
    """A channel's name: 'A'/'B' for a Fluke input, 'CH1'/'CH2' for everything else.

    `unit` is not part of the name - it keeps this and `plot.channel_label`'s signatures alike (G10), so
    both can be called with the trace's unit wherever a Trace is what is being labelled."""
    explicit = str((settings or {}).get(f"Channel {ch} label") or "").strip()
    if explicit:
        return explicit
    if is_fluke_settings(settings) and ch in (1, 2):
        return "A" if ch == 1 else "B"
    return f"CH{ch}"


_FLUKE_FW = re.compile(r"V\d[\w.-]*$", re.IGNORECASE)
_FLUKE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}$")


def format_fluke_identity(raw: str) -> str:
    """Short form of a Fluke ID reply ('FLUKE 123;V02.04;2009-01-12;English,...'); raw if it does not parse."""
    text = str(raw).strip()
    parts = [p.strip() for p in text.split(";")]
    if len(parts) >= 3 and _FLUKE_FW.match(parts[1]) and _FLUKE_DATE.match(parts[2]):
        model = f"Fluke {parts[0][6:].strip()}" if parts[0].upper().startswith("FLUKE ") else parts[0]
        return f"{model} · firmware {parts[1]} ({parts[2]})"
    if len(parts) in (2, 3) and _FLUKE_FW.match(parts[1]):
        model = f"Fluke {parts[0][6:].strip()}" if parts[0].upper().startswith("FLUKE ") else parts[0]
        return f"{model} · firmware {parts[1]}"
    return text


def is_fluke_settings(settings: dict | None) -> bool:
    """True when `settings` came from a Fluke meter capture."""
    if not settings:
        return False
    instrument = str(settings.get("Instrument") or "").strip().lower()
    if instrument.startswith("fluke"):
        return True
    return any(key.startswith("Fluke ") or (key.startswith("Channel ") and key.endswith(" label"))
               for key in settings)


def readable_fluke_settings(settings: dict | None) -> list[tuple[str, str]]:
    """Turn a Fluke capture record's stored settings dict into readable (name, value) pairs for display."""
    s = settings or {}
    out: dict[str, str] = {}
    has_identity = bool(str(s.get("Fluke identity") or "").strip())
    for key, raw_val in s.items():
        val = str(raw_val)
        if key in ("Channel 1 label", "Channel 2 label"):
            continue
        if key == "Instrument" and has_identity:
            continue
        if key == "Fluke identity":
            if not has_identity:
                continue                # an empty identity: "Instrument" names the meter instead
            out["Meter"] = format_fluke_identity(val)
        elif key == "Fluke first sample (s from trigger)":
            try:
                out["First sample"] = f"{eng(float(val), 's')} from trigger"
            except ValueError:
                out["First sample"] = val
        elif key == "Fluke waveform clock":
            try:
                out["Meter clock"] = datetime.strptime(val.strip(), "%Y%m%d %H%M%S").strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                out["Meter clock"] = val
        elif key.startswith(":CHANnel") and key.endswith(":COUPling"):
            ch = key[len(":CHANnel"):].partition(":")[0]
            label = short_channel_label(int(ch), s) if ch.isdigit() else f"CH{ch}"
            out.setdefault(f"{label} coupling", val.strip().upper())
        elif key.startswith(":CHANnel") and key.endswith(":SCALe"):
            ch = key[len(":CHANnel"):].partition(":")[0]
            label = short_channel_label(int(ch), s) if ch.isdigit() else f"CH{ch}"
            try:
                out.setdefault(f"{label} range", f"{eng(float(val), 'V')}/div")
            except ValueError:
                out.setdefault(f"{label} range", val)
        elif key.startswith(":CHANnel") and key.endswith(":POSition"):
            ch = key[len(":CHANnel"):].partition(":")[0]
            label = short_channel_label(int(ch), s) if ch.isdigit() else f"CH{ch}"
            try:
                rounded = round(float(val), 2)
            except ValueError:
                out.setdefault(f"{label} position", val)
            else:
                out.setdefault(f"{label} position", "0.00 div" if rounded == 0 else f"{rounded:+.2f} div")
        else:
            out[key] = val
    return list(out.items())


def label(key: str) -> str:
    m = _PEAK.match(key)
    if m:
        what = "frequency" if m.group(2) == "hz" else "level"
        if key.startswith("h"):
            return f"Fundamental {what}" if m.group(1) == "1" else f"Harmonic {m.group(1)} {what}"
        return f"Peak {m.group(1)} {what}"
    return LABELS.get(key, key.replace("_", " ").capitalize())


def unit(tool: str, params: dict | None, key: str, trace_unit: str = "V") -> str:
    """The unit of `key` in a result of `tool` run with `params` ('' for counts).

    `trace_unit` is the unit of the trace the result came from: a measurements run on an amperes trace
    reports its peak-to-peak in amperes. It only replaces the keys that are in the trace's own unit."""
    p = params or {}
    if key in ("count", "bins"):
        return ""
    if tool == "measurements":
        u = _MEASUREMENT_UNITS.get(key, "")
        return trace_unit if u == "V" else u
    if tool == "stats":
        if key == "freq":
            return "Hz"
        u = _STAT_UNITS.get(p.get("kind"), "")
        return trace_unit if u == "V" else u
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
    """format_eng with µ instead of the ASCII u for micro (e.g. '497.4 µs').

    Empty `u` (dimensionless) and units in NO_PREFIX_UNITS carry no SI prefix."""
    if not u:
        return f"{value:.{digits}g}"
    if u in NO_PREFIX_UNITS:
        return f"{value:.{digits}g} {u}"
    text = format_eng(value, u, digits)
    num, _, rest = text.partition(" ")
    if rest.startswith("u") and rest[1:] == u:
        return f"{num} µ{u}"
    return text


def fmt(value, u: str = "", digits: int = 4) -> str:
    """One value for display: None or nan -> '–', ints as is, % and dB plainly, a dimensionless value as a
    plain number, everything else with an SI prefix."""
    if value is None:
        return "–"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, int) and not u:
        return str(value)
    if isinstance(value, float) and math.isnan(value):
        return "–"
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


def edge_trigger(settings: dict, name: str) -> str:
    """One setting of the edge trigger ("SOURce", "LEVel", "SLOPe"), "" if it is not there: the Hantek and the LAN scopes
    spell it differently."""
    for key in (f":TRIGger:EDGe:{name}", f":TRIGger:EDGE:{name}"):
        if (value := str((settings or {}).get(key, "")).strip()):
            return value
    return ""


def is_edge_trigger(settings: dict) -> bool:
    """Whether the scope triggers on an edge, or does not say otherwise. The Hantek calls the kind of trigger its mode;
    for the LAN scopes that is `:TRIGger:TYPE`, and the mode is AUTO, NORMal or SINGle."""
    kind = settings.get(":TRIGger:TYPE")
    if kind is None and ":TRIGger:EDGE:SOURce" not in settings:
        kind = settings.get(":TRIGger:MODE")
    return kind is None or str(kind).strip().upper().startswith("EDGE")


def parse_typed(text: str, unit: str = "") -> float:
    """A typed number, as the app prints it or shorter: '100 µs', '100us', '100u', '1e-4' (unit `s`).

    A unit that carries no SI prefix (G9) takes no prefix here either: '12.3 °C' is a number, '12.3 m°C'
    is not."""
    t = text.strip().replace(" ", "").replace("µ", "u").replace("μ", "u")
    tail = t[-len(unit):] if unit else ""
    if unit and len(t) > len(unit) and (tail == unit or unit in ("V", "Hz") and tail.lower() == unit.lower()):
        t = t[: -len(unit)]                         # 'v' and 'hz' too; never 's' for 'S' ('ms' is not 'Ms')
    if unit in NO_PREFIX_UNITS:
        if not _PLAIN.fullmatch(t):
            raise ValueError(f"{text!r}: {unit} takes no SI prefix (write a number, not m{unit})")
        return float(t)
    return parse_eng(t)


def fmt_result(tool: str, params: dict | None, key: str, value, summary: dict | None = None,
               trace_unit: str = "V") -> str:
    return fmt(value, unit(tool, params, key, trace_unit), digits_for(tool, key, summary))


def scaled(value: float, u: str, digits: int = 4) -> tuple[float, str]:
    """A number for a spreadsheet cell, in the unit it is shown in: (497.4, 'µs'), (49.75, '%')."""
    if not u or u in NO_PREFIX_UNITS or u.startswith("dB") or value == 0 or not math.isfinite(value):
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


def describe(tool: str, params: dict | None, channel, label: str | None = None) -> str:
    """'Statistics – periods, CH1' (the title of a stored analysis).

    `label` is the channel's name as the capture gives it: 'Statistics – periods, A' for a Fluke input."""
    p = params or {}
    kind = p.get("kind")
    head = TOOL_LABELS.get(tool, tool) + (f" – {KIND_LABELS.get(kind, kind)}" if kind else "")
    return f"{head}, {label if label is not None else f'CH{channel}'}"


def describe_params(params: dict | None, trace_unit: str = "V") -> str:
    """'wider than 100 µs, level 2.5 V' (kind left out: it is in the title).

    `trace_unit` is the unit of the trace it was run on: 'below 0.2 A' for an amperes input."""
    parts = []
    for k, v in (params or {}).items():
        if k == "kind":
            continue
        name, u = PARAM_LABELS.get(k, (k.replace("_", " "), ""))
        u = trace_unit if u == "V" else u
        parts.append(f"{name} {fmt(v, u) if isinstance(v, (int, float)) and not isinstance(v, bool) else v}")
    return ", ".join(parts)


def points(n: int) -> str:
    """One points format everywhere: 4 k, 40 k, 400 k, 4 M, 8 M."""
    if n >= 1_000_000 and n % 1_000_000 == 0:
        return f"{n // 1_000_000} M"
    if n >= 1000 and n % 1000 == 0:
        return f"{n // 1000} k"
    return str(n)


# How a reading's name reads in words: 'A.max_time' is 'A Maximum time'. A name without one of these after its
# input ('R1', or a scope's 'ch1.freq') is shown as it is.
_READING_WORDS = {"main": "Main", "sub": "Sub", "max": "Maximum", "avg": "Average", "min": "Minimum",
                  "max_time": "Maximum time", "avg_time": "Average time", "min_time": "Minimum time"}
_MISSING = "–"


def reading_label(name: str) -> str:
    """A reading's name for a person: 'A.main' -> 'A Main', 'B.avg' -> 'B Average', 'R2' -> 'R2'."""
    channel, dot, key = name.partition(".")
    if dot and key in _READING_WORDS:
        return f"{channel} {_READING_WORDS[key]}"
    return name


def reading_text(value: float | None, unit: str | None) -> str:
    """One reading's value for display: '0.699 V', '1000 Hz', '3' when it has no unit, '–' when there is none."""
    if value is None:
        return _MISSING
    return f"{value:g} {unit}" if unit else f"{value:g}"
