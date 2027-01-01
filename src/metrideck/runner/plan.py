"""A test plan as it stands in its file: roles, guards, steps, teardown. What needs the instruments comes later (`check`)."""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .fields import (LIMITS, Limits, PlanError, Problem, Table, Word, Wrong, a_count, a_name, a_number, a_table, a_word,
                     items, limits, needed, nearest, one_of, only, read_tree)

VERSION = 1
ACTIONS = ("set_output", "set_load", "set_generator", "set_io", "run_io", "set_scope", "wait", "wait_until", "measure",
           "capture", "lcr_sweep", "compute", "operator")
_CEILINGS = {"max_volts": "V", "max_amps": "A", "max_watts": "W"}
_ROLE_KEYS: dict[str, tuple[str, ...]] = {          # of each kind, besides `is`
    "supply": ("channel", *_CEILINGS), "load": tuple(_CEILINGS), "generator": (), "scope": (), "meter": (), "lcr": (),
    "io": ("uses",)}
KINDS = tuple(_ROLE_KEYS)
_FORBIDDEN_IN_VALUES = "[],="                       # they are in the names of the results: load_regulation[i_out=0.5].vout


@dataclass(frozen=True)
class Role:
    name: str
    kind: str
    line: int
    channel: Word | None = None                     # of a supply
    max_volts: float | None = None
    max_amps: float | None = None
    max_watts: float | None = None
    uses: tuple[Word, ...] = ()                     # what of a board the plan reads, sets or starts


@dataclass(frozen=True)
class Guard:
    read: Word
    limits: Limits
    trip: str                                       # the reason that the record gives
    line: int
    every_s: float = 0.5
    readings: int = 2                               # so many in a row beyond the limit count as one; 1 for a named value


@dataclass(frozen=True)
class Step:
    line: int
    id: str | None
    action: str
    args: Table
    on_fail: Literal["stop", "continue"] | int | None = None    # a number: so many retries; None: as the sweep around it


@dataclass(frozen=True)
class Sweep:
    line: int
    id: str | None
    values: dict[str, tuple[Word, ...]]
    steps: tuple[Step | Sweep, ...]
    on_fail: Literal["stop", "continue"] | None = None


@dataclass(frozen=True)
class Plan:
    source: str
    name: str
    roles: dict[str, Role]
    guards: tuple[Guard, ...]
    steps: tuple[Step | Sweep, ...]
    teardown: tuple[Step, ...]
    text: str = field(repr=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def load_plan(path: str | Path) -> Plan:
    return parse_plan(read_text(path), source=str(path))


def read_text(path: str | Path) -> str:
    """The text of a YAML file. Raises `PlanError` if it is not text, `OSError` if it cannot be read."""
    try:
        return Path(path).read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise PlanError(str(path), [Problem(None, "is not a text file in UTF-8")]) from None


def parse_plan(text: str, *, source: str = "plan") -> Plan:
    """Raises `PlanError` with every mistake that can be seen without knowing the instruments."""
    problems: list[Problem] = []

    def collect(read: Callable[..., Any], *args: Any) -> Any:
        try:
            return read(*args)
        except Wrong as exc:
            problems.append(exc.problem)
            return None

    top = collect(_top, text)
    if top is None:
        raise PlanError(source, problems)
    name = collect(_plan_name, top)
    collect(only, top, ("metrideck_plan", "name", "roles", "guards", "steps", "teardown"), "a plan")
    roles = {str(key): role for key, value in (collect(a_table, top["roles"], "roles") or {}).items()
             if (role := collect(_role, key, value)) is not None} if "roles" in top else {}
    guards = [collect(_guard, entry) for entry in collect(items, top["guards"], "guards") or ()] if "guards" in top else []
    listed = collect(needed, top, "steps", "a plan")
    steps = () if listed is None else _steps(listed, "steps", collect)
    teardown = _steps(top["teardown"], "teardown", collect, teardown=True) if "teardown" in top else ()
    if problems:
        raise PlanError(source, problems)
    return Plan(source, name, roles, tuple(guards), steps, teardown, text)


def _top(text: str) -> Table:
    top = a_table(read_tree(text), "a plan")
    version = a_word(needed(top, "metrideck_plan", "a plan"), "metrideck_plan")
    if version != str(VERSION):
        raise Wrong(version, f"this MetriDeck reads plans of version {VERSION}, not {version!r}")
    return top


def _plan_name(top: Table) -> str:
    name = a_word(needed(top, "name", "a plan"), "name")
    if len(name) > 100 or not name.isprintable():
        raise Wrong(name, "name must be one line of 100 characters at most")
    return str(name.strip())


def _role(key: Word, value: Any) -> Role:
    name = a_name(key, "a role")
    table = a_table(value, name)
    kind = one_of(needed(table, "is", name), KINDS, f"{name}: is")
    only(table, ("is", *_ROLE_KEYS[kind]), f"{name}, a {kind},")
    ceilings = {key: a_number(table[key], f"{name}: {key}", unit, above=0.0) for key, unit in _CEILINGS.items()
                if key in table}
    if kind in ("supply", "load") and not ceilings:
        raise Wrong(key, f"{name}: a {kind} needs at least one of {', '.join(_CEILINGS)}: the most that the board under test "
                         "may get")
    uses: list[Word] = []
    if kind == "io":
        for entry in items(needed(table, "uses", f"{name}, an I/O board,"), f"{name}: uses"):
            if a_word(entry, f"{name}: uses") in uses:
                raise Wrong(entry, f"{name}: {entry!r} is there twice")
            uses.append(entry)
    channel = a_word(table["channel"], f"{name}: channel") if "channel" in table else None
    return Role(str(name), kind, name.line, channel, uses=tuple(uses), **ceilings)


def _guard(entry: Any) -> Guard:
    table = a_table(entry, "a guard")
    only(table, ("read", *LIMITS, "trip", "every_s", "readings"), "a guard")
    read = a_word(needed(table, "read", "a guard"), "read")
    what = f"the guard on {read}"
    found = limits(table, what)
    if not found:
        raise Wrong(table, f"{what} needs a limit: min, max or must_be")
    trip = a_name(needed(table, "trip", what), f"{what}: trip")
    return Guard(read, found, str(trip), table.line,
                 a_number(table["every_s"], f"{what}: every_s", "s", least=0.1, most=3600) if "every_s" in table else 0.5,
                 a_count(table["readings"], f"{what}: readings", 1, 100) if "readings" in table else
                 1 if found.must_be is not None else 2)     # (an interlock that is open is open)


# ---- steps ---------------------------------------------------------------------------------------------------
def _steps(value: Any, what: str, collect: Callable[..., Any], *, teardown: bool = False,
           outside: Iterable[str] = ()) -> tuple:
    steps, ids = [], {}
    for entry in collect(items, value, what) or ():
        step = collect(_step, entry, collect, teardown, frozenset(outside))
        if step is None:
            continue
        if step.id is not None and step.id in ids:
            collect(_twice, step, ids[step.id])
        elif step.id is not None:
            ids[step.id] = step.line
        steps.append(step)
    return tuple(steps)


def _twice(step: Step | Sweep, first: int) -> None:
    raise Wrong(step.line, f"the id {step.id!r} is given twice (first in line {first})")


def _step(entry: Any, collect: Callable[..., Any], teardown: bool, outside: frozenset[str]) -> Step | Sweep:
    table = a_table(entry, "a step")
    what = f"step {table['id']}" if isinstance(table.get("id"), Word) else "a step"
    actions = [key for key in table if key in ACTIONS or key == "sweep"]
    for key in table:
        if key not in (*ACTIONS, "sweep", "steps", "id", "on_fail"):
            raise Wrong(key, f"unknown action {key!r}{nearest(key, ACTIONS)}")
    if len(actions) != 1:
        raise Wrong(table, f"{what} needs exactly one action" + (f", not {' and '.join(actions)}" if actions else ""))
    action = actions[0]
    ident = str(a_name(table["id"], "id")) if "id" in table else None
    if ident == "teardown":
        raise Wrong(table["id"], "teardown is not free as an id: the steps of the teardown are called that")
    if action == "sweep":
        if teardown:
            raise Wrong(action, "a teardown has no sweeps")
        return _sweep(table, ident, collect, outside)
    if "steps" in table:
        raise Wrong(table.key("steps"), f"{what}: only a sweep has steps of its own")
    on_fail = _on_fail(table["on_fail"]) if "on_fail" in table else None
    if teardown and on_fail is not None:
        raise Wrong(table.key("on_fail"), "a teardown goes on whatever happens: on_fail has no meaning there")
    return Step(table.line, ident, str(action), a_table(table[action], action), on_fail)


def _on_fail(value: Any) -> Literal["stop", "continue"] | int:
    if isinstance(value, Table):
        only(value, ("retry",), "on_fail")
        return a_count(needed(value, "retry", "on_fail"), "retry", 1, 100)
    word = a_word(value, "on_fail")
    if word not in ("stop", "continue"):
        raise Wrong(word, f"on_fail must be stop, continue or {{retry: 2}}, not {word!r}")
    return "stop" if word == "stop" else "continue"


def _sweep(table: Table, ident: str | None, collect: Callable[..., Any], outside: frozenset[str]) -> Sweep:
    values: dict[str, tuple[Word, ...]] = {}
    lists = a_table(table["sweep"], "sweep")
    if not lists:
        raise Wrong(lists, "sweep needs at least one list: {i_out: [0.1, 0.5]}")
    for key, entries in lists.items():
        name = a_name(key, "a sweep")
        if "-" in name:
            raise Wrong(name, f"sweep: {name!r}: the name of a list has only letters, digits and _")
        if name in outside:
            raise Wrong(name, f"sweep: {name!r} is already the name of a sweep around this one")
        found: list[Word] = []
        for value in items(entries, f"sweep: {name}"):
            word = a_word(value, f"sweep: {name}")
            if word.startswith("$") or any(c in _FORBIDDEN_IN_VALUES for c in word) or not word.isprintable():
                raise Wrong(word, f"sweep: {word!r} cannot be a value here (without $, [, ], = and commas)")
            if word in found:
                raise Wrong(word, f"sweep: {name} has {word!r} twice")
            found.append(word)
        values[str(name)] = tuple(found)
    on_fail = _on_fail(table["on_fail"]) if "on_fail" in table else None
    if isinstance(on_fail, int):
        raise Wrong(table.key("on_fail"), "a sweep is not repeated: put retry at the reading that needs it")
    steps = _steps(needed(table, "steps", "a sweep"), "steps", collect, outside=outside | set(values))
    return Sweep(table.line, ident, values, steps, on_fail)
