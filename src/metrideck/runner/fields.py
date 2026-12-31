"""Reading a plan: YAML in which every value still knows its line, and what every entry is checked with.

Every value stays the text that was written. YAML's own guesses (`on` is true, `010` is 8, `1:30` is 90) never happen,
and a sweep over 0.50 is called 0.50 in the results."""
from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import yaml

from ..units import parse_eng, parse_unit

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_QUANTITY = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*(\D.*)")
_SWITCH = {"on": True, "true": True, "yes": True, "off": False, "false": False, "no": False}
_PLAIN_TAGS = {"tag:yaml.org,2002:str", "tag:yaml.org,2002:seq", "tag:yaml.org,2002:map"}
_SHOWN = 30                             # a sweep can repeat one mistake with each of its values
_LARGEST = 1_000_000                    # characters: a plan that somebody wrote has a few thousand


# ---- what is wrong with a plan -------------------------------------------------------------------------------
@dataclass(frozen=True)
class Problem:
    line: int | None                    # None: not in the file (`--bind`)
    text: str


class PlanError(ValueError):
    """Everything that is wrong with a plan, in the order of its lines. Nothing has been switched."""

    def __init__(self, source: str, problems: Iterable[Problem]) -> None:
        self.source = source
        self.problems = tuple(sorted(dict.fromkeys(problems), key=lambda p: p.line or 0))
        lines = [f"{source}{'' if p.line is None else f':{p.line}'}: {p.text}" for p in self.problems]
        if len(lines) > _SHOWN:
            lines[_SHOWN:] = [f"... and {len(lines) - _SHOWN} more"]
        super().__init__("\n".join(lines))


class Wrong(ValueError):
    """One mistake, `at` a value, a key or a line of the file."""

    def __init__(self, at: Any, text: str) -> None:
        super().__init__(text)
        self.problem = Problem(getattr(at, "line", at), text)


# ---- the file ------------------------------------------------------------------------------------------------
class Word(str):
    """A text of the file, and its line."""

    line: int

    def __new__(cls, text: str, line: int) -> Word:
        word = super().__new__(cls, text)
        word.line = line
        return word


class Table(dict):
    """`key: value` entries. The keys are `Word`s, too."""

    def __init__(self, entries: Iterable[tuple[Word, Any]], line: int) -> None:
        super().__init__(entries)
        self.line = line

    def key(self, name: str) -> Word:
        return next(k for k in self if k == name)


class Items(list):
    def __init__(self, items: Iterable[Any], line: int) -> None:
        super().__init__(items)
        self.line = line


class _Loader(yaml.BaseLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):       # (a few lines of them can stand for millions of steps)
            event = self.peek_event()
            raise Wrong(event.start_mark.line + 1, f"*{event.anchor}: a plan cannot refer to another part of itself")
        return super().compose_node(parent, index)


def read_tree(text: str) -> Any:
    """The file as `Table`, `Items` and `Word`. Raises `Wrong`."""
    if len(text) > _LARGEST:
        raise Wrong(None, "the file is too large for a plan")
    try:
        node = yaml.compose(text, _Loader)
        if node is None:
            raise Wrong(None, "the file is empty")
        return _built(node)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        raise Wrong(None if mark is None else mark.line + 1, f"not valid YAML: {exc.problem or exc.context} (a text "
                    "with a colon, comma, bracket, # or ? in it has to be in quotes)") from None
    except yaml.YAMLError as exc:
        raise Wrong(None, f"not valid YAML: {exc}") from None
    except RecursionError:
        raise Wrong(None, "nested too deeply for a plan") from None


def _built(node: yaml.Node) -> Any:
    line = node.start_mark.line + 1
    if node.tag not in _PLAIN_TAGS:
        raise Wrong(line, f"{node.tag}: a plan has no YAML tags")
    if isinstance(node, yaml.ScalarNode):
        return Word(node.value, line)
    if isinstance(node, yaml.SequenceNode):
        return Items(map(_built, node.value), line)
    entries: dict[Word, Any] = {}
    for key_node, value in node.value:
        key = _built(key_node)
        if not isinstance(key, Word):
            raise Wrong(line, "a key must be a name")
        if key in entries:
            first = next(k for k in entries if k == key).line
            raise Wrong(key, f"{key!r} is given twice (first in line {first})")
        entries[key] = _built(value)
    return Table(entries.items(), line)


# ---- entries -------------------------------------------------------------------------------------------------
def nearest(name: str, known: Iterable[str]) -> str:
    """What to say after an unknown name: `; did you mean ...?`, or what there is."""
    known = list(known)
    near = difflib.get_close_matches(name, known, 1, 0.6)
    if near:
        return f"; did you mean {near[0]!r}?"
    return f" (there is: {', '.join(known[:20])}{', ...' if len(known) > 20 else ''})" if known else ""


def a_table(value: Any, what: str) -> Table:
    if not isinstance(value, Table):
        raise Wrong(value, f"{what}: expected `key: value` entries" + (f", not {value!r}" if value else ""))
    return value


def items(value: Any, what: str) -> Items:
    if not isinstance(value, Items):
        raise Wrong(value, f"{what}: expected a list")
    if not value:
        raise Wrong(value, f"{what}: the list is empty")
    return value


def a_word(value: Any, what: str) -> Word:
    if not isinstance(value, Word):
        raise Wrong(value, f"{what}: expected one value, not a list")
    if not value.strip():
        raise Wrong(value, f"{what} has no value")
    return value


def only(table: Table, allowed: Iterable[str], what: str) -> None:
    """Refuse a key that is not known: a misspelt `max` must not go unnoticed."""
    allowed = list(allowed)
    for key in table:
        if key not in allowed:
            raise Wrong(key, f"{what} has no {key!r}{nearest(key, allowed)}")


def needed(table: Table, key: str, what: str) -> Any:
    if key not in table:
        raise Wrong(table, f"{what} needs {key!r}")
    return table[key]


def a_name(value: Any, what: str) -> Word:
    word = a_word(value, what)
    if not NAME.fullmatch(word):
        raise Wrong(word, f"{what}: {word!r} is not a name (a letter first, then letters, digits, _ or -, 32 at most)")
    return word


def one_of(value: Any, choices: Iterable[str], what: str) -> str:
    """The choice as it is written in `choices`, however it is written in the plan."""
    word, choices = a_word(value, what), list(choices)
    for choice in choices:
        if choice.casefold() == word.strip().casefold():
            return choice
    raise Wrong(word, f"{what} must be one of {', '.join(choices)}, not {word!r}")


def a_switch(value: Any, what: str) -> bool:
    word = a_word(value, what)
    state = _SWITCH.get(word.strip().lower())
    if state is None:
        raise Wrong(word, f"{what} must be on or off, not {word!r}")
    return state


def quantity(value: Any, what: str) -> tuple[float, str | None]:
    """`4.9`, `500u`, `50 mV` -> the number in base units, and its unit if it was written."""
    word = a_word(value, what)
    try:
        return _tidy(parse_eng(word)), None
    except ValueError:
        m = _QUANTITY.fullmatch(word.strip())
        known = parse_unit(m[2]) if m else None
    if m is None or known is None:
        raise Wrong(word, f"{what}: {word!r} is not a number with a unit that is known (examples: 2.5, 500u, 1k, 50 mV)")
    return _tidy(float(m[1]) * known[1]), known[0]


def _tidy(number: float) -> float:
    return float(f"{number:.12g}")                      # 0.07 and not 0.07000000000000001


def a_number(value: Any, what: str, unit: str = "", *, least: float | None = None, most: float | None = None,
             above: float | None = None) -> float:
    """A number of a setting, whose unit is known. It may be written behind it."""
    number, written = quantity(value, what)
    if written is not None and written != unit:
        raise Wrong(value, f"{what} is in {unit or 'plain numbers'}, not {written}")
    tail = f" {unit}" if unit else ""
    if above is not None and number <= above:
        raise Wrong(value, f"{what} must be more than {above:g}{tail}, not {number:g}")
    if least is not None and number < least:
        raise Wrong(value, f"{what} must be at least {least:g}{tail}, not {number:g}")
    if most is not None and number > most:
        raise Wrong(value, f"{what} must be at most {most:g}{tail}, not {number:g}")
    return number


def a_count(value: Any, what: str, least: int, most: int) -> int:
    word = a_word(value, what)
    if not re.fullmatch(r"\d{1,9}", word.strip()) or not least <= int(word) <= most:
        raise Wrong(word, f"{what} must be a whole number from {least} to {most}, not {word!r}")
    return int(word)


# ---- limits --------------------------------------------------------------------------------------------------
LIMITS = ("min", "max", "must_be")


@dataclass(frozen=True)
class Limits:
    """What a reading has to be. Without a `unit`, `min` and `max` are in whatever the reading is in."""

    min: float | None = None
    max: float | None = None
    unit: str | None = None
    must_be: Word | None = None
    line: int | None = None

    def __bool__(self) -> bool:
        return not (self.min is self.max is self.must_be is None)

    def __str__(self) -> str:
        if self.must_be is not None:
            return f"must be {self.must_be}"
        tail = f" {self.unit}" if self.unit else ""
        return " and ".join(f"{word} {number:g}{tail}" for word, number in (("at least", self.min), ("at most", self.max))
                            if number is not None) or "no limits"


def limits(table: Table, what: str) -> Limits:
    """The `min`, `max` and `must_be` of an entry (which can have other keys, too)."""
    given = {key: quantity(table[key], f"{what}: {key}") for key in ("min", "max") if key in table}
    must_be = a_word(table["must_be"], f"{what}: must_be") if "must_be" in table else None
    line = next((k.line for k in table if k in LIMITS), None)
    if must_be is not None and given:
        raise Wrong(line, f"{what}: must_be is for named values, min and max are for numbers: not both")
    units = {unit for _number, unit in given.values() if unit is not None}
    if len(units) > 1:
        raise Wrong(line, f"{what}: min is in {given['min'][1]}, but max in {given['max'][1]}")
    low, high = (given[key][0] if key in given else None for key in ("min", "max"))
    if low is not None and high is not None and low > high:
        raise Wrong(line, f"{what}: min {table['min']} is above max {table['max']}")
    return Limits(low, high, units.pop() if units else None, must_be, line)
