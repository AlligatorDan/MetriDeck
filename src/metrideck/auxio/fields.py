"""Reading a description file: what every entry is checked with. `ValueError` says what is wrong, and where."""
from __future__ import annotations

import difflib
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
REPLY = ("reply", "regex", "example", "json", "channels")          # how the answer of a text board is described


def a_table(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a list of `key: value`, not {value!r}")
    return value


def only(data: Mapping, allowed: Iterable[str], where: str) -> None:
    """Refuse a key that is not known: a misspelt `safe` must not go unnoticed."""
    allowed = list(allowed)
    for key in data:
        if key not in allowed:
            near = difflib.get_close_matches(str(key), allowed, 1, 0.5)
            raise ValueError(f"{where}: unknown key {key!r}" + (f"; did you mean {near[0]!r}?" if near else
                                                                f" (known: {', '.join(allowed)})"))


def a_number(data: Mapping, key: str, where: str, default: float | None = None, *, least: float | None = None,
            most: float | None = None) -> float | None:
    value = data.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{where}: {key} must be a number, not {value!r}")
    if least is not None and value < least:
        raise ValueError(f"{where}: {key} must be at least {least:g}, not {value:g}")
    if most is not None and value > most:
        raise ValueError(f"{where}: {key} must be at most {most:g}, not {value:g}")
    return float(value)


def a_choice(data: Mapping, key: str, where: str, default: Any, choices: Iterable[Any]) -> Any:
    value = data.get(key, default)
    if value not in choices or isinstance(value, bool) is not isinstance(default, bool):
        raise ValueError(f"{where}: {key} must be one of {', '.join(map(str, choices))}, not {value!r}")
    return value


def a_word(key: object) -> str:
    """A name of a value. YAML reads a bare on, yes, off or no as true or false."""
    return {True: "on", False: "off"}[key] if isinstance(key, bool) else str(key)


def on_the_wire(value: object, where: str) -> str:
    """A word or number as the board writes it."""
    if isinstance(value, bool):
        raise ValueError(f"{where}: put the board's word in quotes (YAML reads a bare on, off, yes, no, true or false "
                         "as something else)")
    if value is None or isinstance(value, (dict, list)) or not str(value).strip():
        raise ValueError(f"{where}: expected the board's word for it, not {value!r}")
    return digits(value) if isinstance(value, float) else str(value).strip()


def digits(value: float) -> str:
    """A number without an exponent, and without decimals if it is whole."""
    return str(int(value)) if value == int(value) else format(Decimal(repr(float(value))), "f")


def parsed(text: str) -> float | None:
    return float(text) if NUMBER.fullmatch(text) and math.isfinite(float(text)) else None


def alike(a: str, b: str) -> bool:
    """Two words of a board that mean the same: 1 and 1.0, too."""
    number = parsed(a)
    return a == b or number is not None and number == parsed(b)


def rounded(word: str, decimals: int) -> str:
    """As it is sent if the command says how many decimals."""
    number = parsed(word)
    return word if number is None else f"{number:.{decimals}f}"
