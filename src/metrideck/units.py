"""Engineering-notation parsing and formatting (e.g. "500u", "1k", "2M")."""
from __future__ import annotations

import math
import re

# Case-sensitive: m = milli, M = mega.
_SUFFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9}
_NUM = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([pnuµμmkMG]?)$")


def parse_eng(text: str | float) -> float:
    """Parse a number with an optional SI suffix. Raises ValueError on anything else."""
    if isinstance(text, (int, float)):
        return float(text)
    m = _NUM.match(text.strip())
    if not m:
        raise ValueError(f"not a number: {text!r} (examples: 2.5, 500u, 1k, 2M)")
    value = float(m.group(1)) * _SUFFIX[m.group(2)]
    if not math.isfinite(value):
        raise ValueError(f"{text!r} is too large a number")
    return value


def parse_range(text: str) -> tuple[float, float]:
    """Parse 'LOW..HIGH' (each side may use suffixes). Raises ValueError if malformed or reversed."""
    parts = text.split("..")
    if len(parts) != 2:
        raise ValueError(f"range must look like LOW..HIGH, got {text!r}")
    low, high = parse_eng(parts[0]), parse_eng(parts[1])
    if low > high:
        raise ValueError(f"range low {low:g} is above high {high:g}")
    return low, high


_PREFIXES = [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n"), (1e-12, "p")]


def eng_scale(value: float, digits: int = 4) -> tuple[float, str]:
    """The SI (scale, prefix) for `value` shown with `digits` significant digits: 0.0005 -> (1e-6, 'u')."""
    mag = abs(value)
    if mag == 0 or not math.isfinite(mag) or mag < _PREFIXES[-1][0] * 0.9999:
        return 1.0, ""
    for scale, prefix in _PREFIXES:
        if float(f"{mag / scale:.{digits}g}") >= 1:      # 0.99996 ms at 4 digits rounds to 1 ms
            return scale, prefix
    return 1.0, ""


def format_eng(value: float, unit: str = "", digits: int = 4) -> str:
    """Format with an SI prefix and up to `digits` significant digits, e.g. 0.0005,'s' -> '500 us'."""
    if value == 0 or not math.isfinite(value):
        return f"{value:g} {unit}".rstrip()
    if abs(value) < _PREFIXES[-1][0] * 0.9999 or abs(value) >= 1e12:
        return f"{value:.{digits}g} {unit}".rstrip()      # below pico (a jitter of ~0) and from tera: plain exponent
    scale, prefix = eng_scale(value, digits)
    return f"{value / scale:.{digits}g} {prefix}{unit}".rstrip()


# ---- units in the text of files and instruments ---------------------------------------------------

_UNIT_WORDS = {"volt": "V", "volts": "V", "voltage": "V", "amp": "A", "amps": "A", "ampere": "A", "amperes": "A",
               "watt": "W", "watts": "W", "ohm": "Ω", "ohms": "Ω", "hertz": "Hz", "degc": "°C", "degf": "°F"}
_SCALED_UNITS = ("V", "A", "W", "Ω", "Hz", "F", "H", "s", "S")
_PLAIN_UNITS = ("dB", "dBV", "dBm", "%", "°C", "°F", "°", "K", "Pa", "deg")
_PREFIX_WORDS = {"pico": "p", "nano": "n", "micro": "u", "milli": "m", "kilo": "k", "mega": "M", "giga": "G"}
# Units that are often written without their capital, as people type them: "mv", "ma", "khz".
_ANY_CASE = {unit.lower(): unit for unit in ("V", "A", "W", "Hz", "dB", "dBV", "dBm")}
_UNIT_PREFIXES = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9}


def plain_unit(text: str) -> str:
    """Both characters that look like µ become u, and the one that looks like Ω becomes it."""
    return text.strip().replace("µ", "u").replace("μ", "u").replace("\u2126", "Ω")


def parse_unit(text: str, *, typed: bool = False) -> tuple[str, float] | None:
    """"mV" -> ("V", 0.001). None: not a unit. `typed`: where only a unit can stand, "mv" and "millivolts" are one too."""
    unit = plain_unit(text)
    unit = _UNIT_WORDS.get(unit.lower(), unit)
    if unit in _SCALED_UNITS or unit in _PLAIN_UNITS:
        return unit, 1.0
    base = _UNIT_WORDS.get(unit[1:].lower(), unit[1:])
    if unit[:1] in _UNIT_PREFIXES and base in _SCALED_UNITS:
        return base, _UNIT_PREFIXES[unit[0]]
    if not typed:
        return None
    low = unit.lower()
    for word, prefix in _PREFIX_WORDS.items():
        if low.startswith(word) and (found := _UNIT_WORDS.get(low[len(word):])) in _SCALED_UNITS:
            return found, _UNIT_PREFIXES[prefix]
    if low in _ANY_CASE:
        return _ANY_CASE[low], 1.0
    if low == "mhz":                                        # nobody measures millihertz on a scope
        return "Hz", 1e6
    prefix = "k" if unit[:1] == "K" else "u" if unit[:1] == "U" else unit[:1]
    if prefix in _UNIT_PREFIXES and (base := _ANY_CASE.get(low[1:]) or _UNIT_WORDS.get(low[1:])) in _SCALED_UNITS:
        return base, _UNIT_PREFIXES[prefix]
    return None


# "5.0", "CH1:VOLT 5.0", "C1:VDIV 5.00E-01V", "VOLT=5.12 mV"
_REPLY_RE = re.compile(r"""^(?P<head>(?:[:*]?[A-Za-z][\w:*?.+/-]*[\s=,:]+)*)
                           (?P<number>[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)
                           \s*(?P<unit>[^\W\d_°%Ω]*[°%Ω]?[^\W\d_]*(?:/s)?)$""", re.VERBOSE)
_COUPLING_RE = re.compile(r"(?<=[VA])[ _]?(?:dc|ac|rms|pp)$", re.IGNORECASE)
_COUNT_RE = re.compile(r"^([kMG]?)(?:Sa/s|Sa|S/s|pts|points|x|X)$")
NOT_A_NUMBER = 9e36                 # SCPI answers 9.9E37 for "infinite" and 9.91E37 for "not a number"


def parse_reply(text: str) -> tuple[float, str]:
    """The one number in an instrument's reply, in base units, and its unit as "V" or "". ValueError if it isn't sure.

    A reply may start with its header and end with a unit. Error messages, lists and units that are not known are
    refused: half of a reply that was not understood is a wrong reading.
    """
    reply = str(text or "").strip().strip('"\'').rstrip(";").strip()
    m = _REPLY_RE.match(reply)
    if m is None:
        raise ValueError(f"no single number in {reply!r}")
    if re.search(r"(?i)(?<![a-z])(?:err|error|fail\w*)(?![a-z])", m["head"]):
        raise ValueError(f"the instrument reported an error: {reply!r}")
    unit, scale = split_unit(m["unit"])
    return float(m["number"]) * scale, unit


def split_unit(text: str) -> tuple[str, float]:
    """The base unit and the factor of the unit in a reply: "mVDC" -> ("V", 0.001). ValueError if it is not known."""
    unit = _COUPLING_RE.sub("", plain_unit(text))
    if not unit:
        return "", 1.0
    if unit in ("MV", "MA", "MS", "MF", "MH"):              # SCPI writes milli as M, everybody else means mega
        raise ValueError(f"the unit {text!r} can mean milli or mega")
    if m := _COUNT_RE.match(unit):
        return "", _SUFFIX[m[1]]
    if unit in _UNIT_PREFIXES:
        return "", _UNIT_PREFIXES[unit]
    if (known := parse_unit(unit, typed=True)) is None:
        raise ValueError(f"unknown unit {text!r}")
    return known
