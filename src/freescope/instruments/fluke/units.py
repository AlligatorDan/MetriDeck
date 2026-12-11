"""Shared engineering-unit formatting and unknown-node helpers for Fluke setup maps."""
from __future__ import annotations

from decimal import Decimal

_VOLT_UNITS = [("V", "1"), ("mV", "0.001"), ("µV", "0.000001")]
_TIME_UNITS = [("s", "1"), ("ms", "0.001"), ("µs", "0.000001"), ("ns", "0.000000001")]


def _unknown(data: bytes) -> str:
    return f"unknown (0x{data.hex()})"


def _eng(value: Decimal, units: list[tuple[str, str]]) -> str:
    """`value` with the largest unit it reaches, e.g. 0.0005 -> "500 mV"; `units` run from the
    largest, as (unit, size) pairs. Decimal keeps 0.5 x 10 exactly 5."""
    for unit, size in units:
        if value >= Decimal(size) or (unit, size) == units[-1]:
            return f"{format((value / Decimal(size)).normalize(), 'f')} {unit}"
    raise AssertionError("unreachable")        # pragma: no cover
