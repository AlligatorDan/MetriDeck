"""Engineering-notation parsing and formatting (e.g. "500u", "1k", "2M")."""
from __future__ import annotations

import math
import re

# Case-sensitive: m = milli, M = mega.
_SUFFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9}
_NUM = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([pnuµmkMG]?)$")


def parse_eng(text: str | float) -> float:
    """Parse a number with an optional SI suffix. Raises ValueError on anything else."""
    if isinstance(text, (int, float)):
        return float(text)
    m = _NUM.match(text.strip())
    if not m:
        raise ValueError(f"not a number: {text!r} (examples: 2.5, 500u, 1k, 2M)")
    return float(m.group(1)) * _SUFFIX[m.group(2)]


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
    if abs(value) < _PREFIXES[-1][0] * 0.9999:
        return f"{value:.{digits}g} {unit}".rstrip()      # below pico: plain exponent (e.g. a jitter of ~0)
    scale, prefix = eng_scale(value, digits)
    return f"{value / scale:.{digits}g} {prefix}{unit}".rstrip()
