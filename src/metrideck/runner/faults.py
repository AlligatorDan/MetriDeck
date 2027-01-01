"""Simulation files: what simulated instruments read, and what goes wrong when.

A simulated instrument knows nothing of the board under test. What a good board would make it read stands in a file of its
own, never in the plan, and so do the faults. They happen in simulated time, at a step or so many seconds after the start, so
that every run is alike."""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..auxio.sim import FAULTS as BOARD_FAULTS
from ..auxio.sim import SimBoard
from ..errors import DsoError
from ..outputs.sim import SimInstrument
from ..scope import SAMPLE_ITEMS
from .actions import _channel_of, fits
from .bind import BoundReading, BoundRole
from .check import CheckedPlan
from .fields import (Limits, PlanError, Problem, Table, Word, Wrong, a_number, a_table, a_word, items, nearest, needed, only,
                     quantity, read_tree)
from .opened import Board, Got, OpenBench, Opened, SupplyOrLoad
from .plan import read_text

SIM_VERSION = 1
NO_VALUE = "no_value"
THE_RUN = "run"
_RUN_FAULTS = ("abort", "emergency_abort", "safe_state")
_ONCE = tuple(name for name in BOARD_FAULTS if name not in ("cable", "restart", "hang"))
_FAULTS = {"supply": ("ovp_trip", "ocp_trip", "no_answer", "cable", "ignores"),
           "load": ("ovp_trip", "ocp_trip", "no_answer", "cable", "ignores"),
           "io": ("cable", "restart", "hang", *_ONCE)}
_OTHER_FAULTS = ("no_answer", "cable")                      # of an instrument that is only read
_PASSES = ("no_answer", "cable")                            # those that `for_s` can end, besides readings
_SETTINGS = {"supply": ("volts", "amps"), "load": ("level",)}
_MOVES_EVERY_S = 0.1                                        # a ramp
_SAME_TIME_S = 1e-9


# ---- the file ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Source:
    """Where a reading comes from: a `value` (None: it has none), or a setting that it `follows`. Without `only_while` being
    on, it is 0."""

    value: float | str | None = None
    unit: str | None = None                                 # None: whatever the instrument says
    follows: Word | None = None
    only_while: Word | None = None


@dataclass(frozen=True)
class Ramp:
    to: float
    over_s: float


@dataclass(frozen=True)
class Fault:
    line: int
    target: str                                             # a role, one of its readings, or `run`
    what: str | Source | Ramp
    at: str | None = None                                   # a step, or a round of a sweep
    after_s: float | None = None
    for_s: float | None = None

    def __str__(self) -> str:
        what = self.what if isinstance(self.what, str) else f"ramps to {self.what.to:g} over {self.what.over_s:g} s" if \
            isinstance(self.what, Ramp) else f"follows {self.what.follows}" if self.what.follows else \
            NO_VALUE if self.what.value is None else f"reads {self.what.value}"
        return f"{self.target} {what}" + (f" for {self.for_s:g} s" if self.for_s is not None else "")


@dataclass(frozen=True)
class Simulation:
    source: str
    text: str
    readings: dict[str, Source]
    faults: tuple[Fault, ...]


def load_simulation(path: str | Path, checked: CheckedPlan) -> Simulation:
    return parse_simulation(read_text(path), checked, source=str(path))


def parse_simulation(text: str, checked: CheckedPlan, *, source: str = "sim") -> Simulation:
    """Raises `PlanError` with everything that is wrong with it for this plan."""
    problems: list[Problem] = []
    readings: dict[str, Source] = {}
    faults: list[Fault] = []
    try:
        top = a_table(read_tree(text), "a simulation file")
        version = a_word(needed(top, "metrideck_sim", "a simulation file"), "metrideck_sim")
        if version != str(SIM_VERSION):
            raise Wrong(version, f"this MetriDeck reads simulation files of version {SIM_VERSION}, not {version!r}")
        only(top, ("metrideck_sim", "readings", "faults"), "a simulation file")
        given = a_table(top["readings"], "readings") if "readings" in top else {}
        happening = items(top["faults"], "faults") if "faults" in top else ()
    except Wrong as exc:
        raise PlanError(source, [exc.problem]) from None
    steps = {name for step in (*checked.steps, *checked.teardown) for name in (step.name, *step.planned.within)}
    for name, value in given.items():
        try:
            key, bound, reading = _reading(name, checked)
            found = _source(value, name, bound, reading, checked)
            if key in readings:
                raise Wrong(name, f"{name} is given twice")
            readings[key] = found
        except Wrong as exc:
            problems.append(exc.problem)
    for entry in happening:
        try:
            faults.append(_fault(entry, checked, steps))
        except Wrong as exc:
            problems.append(exc.problem)
    if problems:
        raise PlanError(source, problems)
    return Simulation(source, text, readings, tuple(faults))


def with_faults(simulation: Simulation | None, faults: Sequence[Mapping[str, Any]], checked: CheckedPlan) -> Simulation:
    """The same with more faults, written as in the file but in Python. Raises `PlanError`, which says which one is wrong."""
    def written(entries: Any) -> str:
        return yaml.safe_dump({"metrideck_sim": SIM_VERSION, **entries}, sort_keys=False, allow_unicode=True)

    problems: list[Problem] = []
    more: list[Fault] = []
    for number, fault in enumerate(faults):
        try:
            more += parse_simulation(written({"faults": [fault]}), checked).faults
        except PlanError as exc:
            problems += [Problem(None, f"faults[{number}]: {p.text}") for p in exc.problems]
        except yaml.YAMLError as exc:                       # (something that YAML has no form for)
            problems.append(Problem(None, f"faults[{number}]: {exc}"))
    if problems:
        raise PlanError("run_plan", problems)
    # The record gets one file with all of it, in which every value is still the text that it was.
    before = {} if simulation is None else yaml.load(simulation.text, Loader=yaml.BaseLoader)
    before.pop("metrideck_sim", None)
    text = written({**before, "faults": [*before.get("faults", ()), *faults]})
    source = f"{len(faults)} fault{'s' if len(faults) > 1 else ''} from Python"
    return Simulation(source if simulation is None else f"{simulation.source} + {source}", text,
                      {} if simulation is None else simulation.readings, (*(simulation.faults if simulation else ()), *more))


def _role(name: Word, checked: CheckedPlan) -> BoundRole:
    if name not in checked.roles:
        raise Wrong(name, f"the plan has no role {name!r}{nearest(name, checked.roles)}")
    return checked.roles[name]


def _key(bound: BoundRole, reading: str) -> str:
    """One name for the same reading, however it is written: `scope.A.vpp` is `scope.ch1.vpp`."""
    if bound.role.kind == "scope":
        channel, _, item = reading.rpartition(".")
        try:
            return f"{bound.role.name}.ch{_channel_of(bound, Word(channel, 0), 'readings')}.{item}"
        except Wrong:
            pass
    return f"{bound.role.name}.{reading}"


def _reading(name: Word, checked: CheckedPlan) -> tuple[str, BoundRole, BoundReading]:
    role, dot, rest = name.partition(".")
    if not dot or not rest:
        raise Wrong(name, f"{name!r}: a reading is written ROLE.READING, like dmm.primary")
    bound = _role(Word(role, name.line), checked)
    channel, _, item = rest.rpartition(".")
    if bound.role.kind == "scope" and item in SAMPLE_ITEMS:
        _channel_of(bound, Word(channel, name.line), name)
        from .. import hardware as hw

        return _key(bound, rest), bound, BoundReading(role, rest, hw.MEASURE_UNITS.get(item, None if bound.is_fluke else "V"))
    return _key(bound, rest), bound, bound.reading(rest, name)


def _source(value: Any, name: Word, bound: BoundRole, reading: BoundReading, checked: CheckedPlan) -> Source:
    if not isinstance(value, Table):
        number, unit = _value(a_word(value, name), name, bound, reading)
        return Source(number, unit)
    only(value, ("is", "follows", "while"), name)
    if _is_board_output(bound, reading) and ("follows" in value or "while" in value):
        raise Wrong(value, f"{name}: {reading.name} is an output of the board, which can only be stuck at a value: "
                           "it takes no follows and no while")
    if ("is" in value) == ("follows" in value):
        raise Wrong(value, f"{name} needs a value: either is or follows")
    if reading.words is not None:
        raise Wrong(value, f"{name} is one of {', '.join(reading.words)}: it has just a value here")
    while_ = a_word(value["while"], f"{name}: while") if "while" in value else None
    if while_ is not None:
        _can_be_on(while_, checked)
    if "follows" in value:
        follows = a_word(value["follows"], f"{name}: follows")
        _setting(follows, checked)
        return Source(follows=follows, only_while=while_)
    number, unit = _value(a_word(value["is"], name), name, bound, reading)
    return Source(number, unit, only_while=while_)


def _is_board_output(bound: BoundRole, reading: BoundReading) -> bool:
    return bound.board is not None and reading.name in bound.board.outputs


def _value(word: Word, name: Word, bound: BoundRole, reading: BoundReading) -> tuple[float | str | None, str | None]:
    """A value that this instrument can show. None: no value."""
    if bound.board is not None:
        channel = bound.board.channel(reading.name)
        faults = () if reading.name in bound.board.outputs else (*channel.faults, "nan")
        if word in faults:
            return str(word), None
        try:
            return channel.wanted(str(word) if channel.values is not None else a_number(word, str(name), channel.unit)), None
        except Wrong:
            raise
        except ValueError as exc:
            raise Wrong(word, f"{exc}" + (f", or one of its faults: {', '.join(faults)}" if faults else "")) from None
    if word == NO_VALUE:
        return None, None
    number, unit = quantity(word, str(name))
    fits(Limits(min=number, unit=unit, line=word.line), reading, name)
    return number, unit


def _setting(word: Word, checked: CheckedPlan) -> None:
    """`rail.volts`, `sink.level`, `fixture.fan`."""
    role, _, what = word.partition(".")
    bound = _role(Word(role, word.line), checked)
    known = _SETTINGS.get(bound.role.kind, ()) if bound.board is None else \
        tuple(name for name in bound.switches if bound.board.outputs[name].values is None)
    if what not in known:
        raise Wrong(word, f"follows: {role} has no setting {what!r}{nearest(what, known)}")


def _can_be_on(word: Word, checked: CheckedPlan) -> None:
    role, dot, what = word.partition(".")
    bound = _role(Word(role, word.line), checked)
    if bound.board is not None and what in bound.switches or bound.role.kind in ("supply", "load") and not dot:
        return
    raise Wrong(word, f"while: {word!r} is not something that goes on and off (a supply or load: its role; a board: ROLE.OUTPUT)")


def _fault(entry: Any, checked: CheckedPlan, steps: Iterable[str]) -> Fault:
    table = a_table(entry, "a fault")
    targets = [key for key in table if key not in ("at", "after_s", "for_s")]
    if ("at" in table) == ("after_s" in table):
        raise Wrong(table, "a fault needs to know when: either at (a step) or after_s")
    if len(targets) != 1:
        raise Wrong(table, "a fault is about one thing: ROLE: FAULT, or ROLE.READING: VALUE"
                           + (f", not {' and '.join(targets)}" if targets else ""))
    at = a_word(table["at"], "at") if "at" in table else None
    if at is not None and at not in steps:
        raise Wrong(at, f"at: the plan has no step {at!r}{nearest(at, steps)}")
    after_s = a_number(table["after_s"], "after_s", "s", least=0) if "after_s" in table else None
    for_s = a_number(table["for_s"], "for_s", "s", above=0) if "for_s" in table else None
    target, given = targets[0], table[targets[0]]
    what: str | Source | Ramp
    if "." in target:
        key, bound, reading = _reading(target, checked)
        if isinstance(given, Table) and "ramp_to" in given:
            only(given, ("ramp_to", "over_s"), target)
            if _is_board_output(bound, reading):
                raise Wrong(given, f"{target}: {reading.name} is an output of the board, which can only be stuck at a value: "
                                   "it cannot be ramped")
            number, _unit = _value(a_word(given["ramp_to"], target), target, bound, reading)
            if not isinstance(number, float) or not math.isfinite(number):
                raise Wrong(given, f"{target}: ramp_to needs a number")
            what = Ramp(number, a_number(needed(given, "over_s", target), f"{target}: over_s", "s", above=0))
        else:
            what = _source(given, target, bound, reading, checked)
        return Fault(table.line, key, what, at, after_s, for_s)
    if target == THE_RUN:
        known = _RUN_FAULTS
    else:
        known = _FAULTS.get(_role(target, checked).role.kind, _OTHER_FAULTS)
    word = a_word(given, target)
    if word not in known:
        raise Wrong(word, f"{target} has no fault {word!r}{nearest(word, known)}")
    if for_s is not None and (word not in _PASSES or target == THE_RUN):
        raise Wrong(table.key("for_s"), f"for_s: {word} is nothing that passes by itself")
    return Fault(table.line, str(target), str(word), at, after_s, for_s)


# ---- while it runs -------------------------------------------------------------------------------------------
class _NoAnswer:
    """In the place of a driver whose instrument does not answer: whatever is asked of it fails."""

    def __init__(self, why: str) -> None:
        self._why = why

    def __getattr__(self, name: str) -> Any:
        raise DsoError(self._why)


Now = Callable[[], "float | str | None"]


class Scene:
    """A simulation file on the instruments of a run. Used from the thread of the run, except `read`.

    `elapsed`: s since the run has begun. `to_the_run`: what `run: abort` and the like do. `tell`: each fault, as it happens."""

    def __init__(self, simulation: Simulation, checked: CheckedPlan, bench: OpenBench, *, elapsed: Callable[[], float],
                 to_the_run: Mapping[str, Callable[[], None]], tell: Callable[[str], None]) -> None:
        self._roles, self._bench, self._elapsed = checked.roles, bench, elapsed
        self._to_the_run, self._tell = to_the_run, tell
        self._readings: dict[str, tuple[Now, str | None]] = {}      # made up here; those of a board are set in its simulator
        self._moving: dict[str, Now] = {}                           # of a board: set again as time passes
        self._at_steps = [fault for fault in simulation.faults if fault.at is not None]
        self._in_time: list[tuple[float, Callable[[], None]]] = []
        for fault in simulation.faults:
            if fault.after_s is not None:
                self._later(fault.after_s, lambda fault=fault: self._happens(fault))
        for key, source in simulation.readings.items():
            self._set(key, source)

    # ---- time -------------------------------------------------------------------------------------------------
    def _later(self, at: float, what: Callable[[], None]) -> None:
        self._in_time.append((at, what))
        self._in_time.sort(key=lambda each: each[0])

    def run_due(self) -> None:
        while self._in_time and self._in_time[0][0] <= self._elapsed() + _SAME_TIME_S:
            self._in_time.pop(0)[1]()
        self._move()

    def next_at(self) -> float:
        at = self._in_time[0][0] if self._in_time else float("inf")
        return min(at, self._elapsed() + _MOVES_EVERY_S) if self._moving else at

    def at_step(self, name: str, within: tuple[str, ...]) -> None:
        self.run_due()
        due = [fault for fault in self._at_steps if fault.at == name or fault.at in within]
        for fault in due:                                   # (each once: in the first step of its round)
            self._at_steps.remove(fault)
            self._happens(fault)

    # ---- readings ---------------------------------------------------------------------------------------------
    def read(self, name: str, got: Got) -> Got:
        """What the instrument shows, which has just answered with `got`."""
        role, _, reading = name.partition(".")
        made_up = self._readings.get(_key(self._roles[role], reading))
        if made_up is None:
            return got
        now, unit = made_up
        value = now()
        return Got(None, got.unit, "no value (simulated)") if value is None else Got(value, unit or got.unit)

    def _now(self, source: Source) -> Now:
        def value() -> float | str | None:
            if source.only_while is not None and not self._is_on(source.only_while):
                return 0.0
            return source.value if source.follows is None else self._setting(source.follows)
        return value

    def _set(self, key: str, source: Source | None) -> None:
        """None: as the simulator has it by itself."""
        opened, bound, reading = self._bench._with(key)
        self._moving.pop(key, None)
        self._readings.pop(key, None)
        if not isinstance(opened, Board):
            if source is not None:
                self._readings[key] = self._now(source), source.unit
            return
        sim = self._board(opened)
        if reading in bound.switches:
            if source is None:
                sim.stuck.pop(reading, None)
            else:
                assert source.value is not None
                sim.stuck[reading] = source.value
        elif source is not None and source.follows is source.only_while is None:
            assert source.value is not None
            sim.set_input(reading, source.value)
        elif source is not None:
            self._moving[key] = self._now(source)
            self._move()

    def _move(self) -> None:
        for key, now in self._moving.items():
            opened, _bound, reading = self._bench._with(key)
            value = now()
            assert value is not None
            self._board(opened).set_input(reading, value)

    def _ramp(self, key: str, ramp: Ramp) -> None:
        first = self._bench.read(key, lambda _s: None).value
        since, start = self._elapsed(), first if isinstance(first, float) else ramp.to

        def now() -> float:
            part = min(1.0, (self._elapsed() - since) / ramp.over_s)
            return start + (ramp.to - start) * part
        opened = self._bench._with(key)[0]
        self._set(key, None)
        if isinstance(opened, Board):
            self._moving[key] = now
            self._later(since + ramp.over_s, lambda: self._set(key, Source(ramp.to)) if self._moving.get(key) is now else None)
        else:
            self._readings[key] = now, None

    # ---- what the instruments do ------------------------------------------------------------------------------
    @staticmethod
    def _board(opened: Opened) -> SimBoard:
        sim = opened.driver.sim
        assert isinstance(sim, SimBoard)
        return sim

    def _output(self, role: str) -> tuple[SimInstrument, str]:
        opened = self._bench.opened[role]
        assert isinstance(opened, SupplyOrLoad) and isinstance(opened.driver.sim, SimInstrument)
        return opened.driver.sim, self._roles[role].channel or "input"

    def _is_on(self, name: str) -> bool:
        role, _, output = name.partition(".")
        opened = self._bench.opened[role]
        if isinstance(opened, Board):
            return self._board(opened).outputs[output] != opened.driver.profile.outputs[output].safe
        sim, channel = self._output(role)
        return sim.is_on(channel)

    def _setting(self, name: str) -> float:
        role, _, what = name.partition(".")
        opened = self._bench.opened[role]
        if isinstance(opened, Board):
            return float(self._board(opened).outputs[what])
        sim, channel = self._output(role)
        if not sim.is_on(channel):
            return 0.0
        return sim.level(sim.load_mode) if what == "level" else sim.setting(channel)[("volts", "amps").index(what)]

    # ---- faults -----------------------------------------------------------------------------------------------
    def _happens(self, fault: Fault) -> None:
        self._tell(str(fault))
        end: Callable[[], None] | None = None
        if fault.target == THE_RUN:
            self._to_the_run[str(fault.what)]()
        elif isinstance(fault.what, str):
            end = self._break(fault.target, fault.what)
        else:
            before = self._before(fault.target)
            if isinstance(fault.what, Ramp):
                self._ramp(fault.target, fault.what)
            else:
                self._set(fault.target, fault.what)
            end = before
        if fault.for_s is not None and end is not None:
            self._later(self._elapsed() + fault.for_s, end)

    def _before(self, key: str) -> Callable[[], None]:
        """Puts the reading back as it is now."""
        opened, bound, reading = self._bench._with(key)
        if not isinstance(opened, Board) or reading in bound.switches:
            made_up = self._readings.get(key)
            stuck = self._board(opened).stuck.get(reading) if isinstance(opened, Board) else None

            def put_back() -> None:
                self._set(key, None if stuck is None else Source(stuck))
                if made_up is not None:
                    self._readings[key] = made_up
            return put_back
        if (moving := self._moving.get(key)) is not None:
            return lambda: self._moving.update({key: moving})
        now = opened.driver.read(reading)
        value = now.fault if now.value is None else now.value
        return lambda: self._set(key, Source(value)) if value is not None else None

    def _break(self, role: str, what: str) -> Callable[[], None] | None:
        opened = self._bench.opened[role]
        if isinstance(opened, Board):
            return self._break_board(opened, what)
        if not isinstance(opened, SupplyOrLoad):
            works = opened.driver
            if isinstance(works, _NoAnswer):
                return None
            text = "does not answer" if what == "no_answer" else "the connection is gone"
            opened.driver = _NoAnswer(f"{opened.bound.instrument}: {text} (simulated)")
            return lambda: setattr(opened, "driver", works)
        sim, channel = self._output(role)
        if what in ("ovp_trip", "ocp_trip"):
            sim.trip(channel)
        elif what == "ignores":
            sim.deaf = True
        elif what == "cable":
            sim.unplug()
            return sim.plug_in
        else:
            sim.silent = True
            return lambda: setattr(sim, "silent", False)
        return None

    def _break_board(self, opened: Board, what: str) -> Callable[[], None] | None:
        sim = self._board(opened)
        if what == "cable":
            sim.unplug()
            return sim.plug_in
        if what == "restart":
            sim.restart()
        elif what == "hang":
            sim.hang()
        else:                                               # the next thing that it is sent, whatever is due anyway left aside
            opened.driver.view()
            sim.faults[len(sim.received)] = what
        return None


__all__ = ["Fault", "Ramp", "Scene", "Simulation", "Source", "load_simulation", "parse_simulation"]
