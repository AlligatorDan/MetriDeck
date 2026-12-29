"""Model-independent types and value parsing for writable Fluke ScopeMeter settings."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Literal

from ...errors import FlukeError
from .units import _VOLT_UNITS, _eng

_SI_PREFIXES: dict[str, Decimal] = {
    "k": Decimal("1000"),
    "": Decimal("1"),
    "m": Decimal("0.001"),
    "u": Decimal("0.000001"),
    "n": Decimal("0.000000001"),
}

_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([kmuµμn]?)\s*([vs])(?:\s*/\s*div)?\s*$", re.IGNORECASE)
_DIV_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:div)?\s*$", re.IGNORECASE)


class SettingUnavailable(ValueError):
    """The setting cannot be written in the meter's present state; the message says what to change."""


class SetReadbackError(FlukeError):
    """An edited setup node did not read back as written after programming the meter.

    It carries what was asked for (`wanted`, the canonical value sent) and what the meter actually
    reads back for that setting (`readback`, decoded from the post-write setup, or None when the
    post-write setup does not decode), so a caller can show the mismatch without reading the meter
    again (final review finding 6)."""

    def __init__(self, setting: str, node: int, backup: Path | None, message: str | None = None,
                 wanted: str | None = None, readback: str | None = None):
        self.setting = setting
        self.node = node
        self.backup = backup
        self.wanted = wanted
        self.readback = readback
        if message is None:
            backup_note = f" (backup: {backup})" if backup is not None else ""
            asked = f"; asked for {wanted}" if wanted is not None else ""
            has = f"; the meter has {readback}" if readback is not None else ""
            message = f"{setting} (node {node}) did not read back as written{asked}{has}{backup_note}"
        super().__init__(message)


@dataclass(frozen=True)
class WritableSetting:
    """One writable setting of a ScopeMeter family."""

    name: str
    kind: Literal["choice", "step"]
    values: tuple[str, ...]
    encode: Callable[[str, dict[int, bytes]], dict[int, bytes]]
    probe_of: str | None = None
    grid: tuple[Decimal, Decimal, Decimal] | None = None


def parse_unit_value(text: str) -> tuple[Decimal, str] | None:
    """Parse a voltage or timebase text like '200us', '200 µs/div', '2V', '1 kV/div' into (value, unit_letter)."""
    match = _UNIT_RE.match(text)
    if not match:
        return None
    num_str, prefix, unit = match.groups()
    if prefix == "M":
        return None                 # mega: "5 MV" and "1 Ms" are nothing a ScopeMeter has, and not milli either
    norm_prefix = "u" if prefix in ("µ", "μ", "u") else ("k" if prefix in ("k", "K") else prefix.lower())
    if norm_prefix not in _SI_PREFIXES:
        return None
    try:
        num = Decimal(num_str)
    except InvalidOperation:
        return None
    return num * _SI_PREFIXES[norm_prefix], unit.lower()


def format_divs(divs: Decimal) -> str:
    """Canonical division string: '0.00 div', '+1.00 div', '-0.50 div'."""
    rounded = divs.quantize(Decimal("0.01"))
    if rounded == 0:
        return "0.00 div"
    return f"{rounded:+.2f} div"


def _probe_factor(probe_text: str | None) -> int | None:
    if not probe_text or ":" not in probe_text:
        return None
    left, _, right = probe_text.partition(":")
    if not left.isdigit() or right != "1":
        return None
    return int(left)


def choices(setting: WritableSetting, current: dict[str, str]) -> tuple[str, ...]:
    """The allowed picking choices for `setting`, rescaled by the current probe factor when `probe_of` is set.

    When `probe_of` is set and the current probe is missing or not a known voltage ratio (e.g. a current or
    temperature probe), returns `()` so discovery for the rest of the meter still succeeds.
    """
    if setting.probe_of is None:
        return setting.values
    factor = _probe_factor(current.get(setting.probe_of))
    if factor is None:
        return ()
    scaled: list[str] = []
    for text in setting.values:
        parsed = parse_unit_value(text)
        if parsed is None or parsed[1] != "v":
            raise ValueError(f"unexpected 1:1 range value {text!r} in {setting.name}")
        scaled.append(_eng(parsed[0] * factor, _VOLT_UNITS) + "/div")
    return tuple(scaled)


def parse_value(setting: WritableSetting, text: str, current: dict[str, str]) -> str:
    """Validate and canonicalize a user-supplied value for `setting`."""
    stripped = text.strip()
    valid = choices(setting, current)
    if setting.probe_of is not None and not valid:
        raise SettingUnavailable(f"cannot set {setting.name}: {setting.probe_of} is {current.get(setting.probe_of)!r}")

    if setting.grid is not None:
        low, high, step = setting.grid
        match = _DIV_RE.match(stripped)
        if not match:
            raise ValueError(
                f"invalid value {text!r} for {setting.name}; expected a value between {low} and {high} div "
                f"(step {step}), e.g. {', '.join(valid[:5])}"
            )
        try:
            val = Decimal(match.group(1))
        except InvalidOperation as e:
            raise ValueError(f"invalid value {text!r} for {setting.name}") from e
        picking_vals = {Fraction(Decimal(v.removesuffix(" div").strip())) for v in valid}
        val_f, low_f, step_f = Fraction(val), Fraction(low), Fraction(step)
        if val < low or val > high or (val_f not in picking_vals and (val_f - low_f) % step_f != 0):
            raise ValueError(
                f"value {text!r} out of range or off grid for {setting.name}; "
                f"must be {low}..{high} div in {step} div steps (choices: {', '.join(valid)})"
            )
        return format_divs(val)

    for choice in valid:
        if stripped.lower() == choice.lower() and not re.match(r"[-+\d.\s]*M\s*[VvSs]", stripped):   # "5 MV" is not "5 mV"
            return choice

    # Probes: accept bare ratio like "10" for "10:1"
    if stripped.isdigit():
        candidate = f"{stripped}:1"
        if candidate in valid:
            return candidate

    # Unit-scaled values (V/div, s/div)
    parsed = parse_unit_value(stripped)
    if parsed is not None:
        target_val, target_unit = parsed
        for choice in valid:
            c_parsed = parse_unit_value(choice)
            if c_parsed is not None and c_parsed[1] == target_unit and c_parsed[0] == target_val:
                return choice

    raise ValueError(f"invalid value {text!r} for {setting.name}; choose from {', '.join(valid)}")
