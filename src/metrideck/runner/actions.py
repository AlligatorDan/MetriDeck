"""The actions of a plan. Each knows its entries (`parse`), and what must hold before a run may start (`check`).

A plan has no conditions, so its steps can be gone through in order without any instrument: at each step it is known what
the plan has set before. `Walk` keeps that."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from .. import hardware as hw
from ..instruments.openlcr.protocol import (SUPPORTED_CIRCUITS, SUPPORTED_FREQUENCIES, SUPPORTED_FUNCS, SUPPORTED_SECS,
                                            SUPPORTED_SPEEDS, format_bias_arg, format_freq_arg, format_level_arg)
from ..instruments.scpi_scopes import Hantek2xx2
from ..scope import SAMPLE_ITEMS
from ..units import format_eng, parse_unit
from .bind import BoundReading, BoundRole
from .expand import PlannedStep
from .fields import (LIMITS, Items, Limits, Table, Word, Wrong, a_number, a_switch, a_table, a_word, items, limits, nearest,
                     needed, one_of, only, quantity)

_CHANNEL = re.compile(r"(?i)(?:ch)?([1-9])")
_VOLTS_AMPS = (("volts", "V"), ("amps", "A"))
_MODE_UNITS = {"CC": "A", "CV": "V", "CP": "W", "CR": "Ω"}
_MODE_CEILINGS = {"CC": "max_amps", "CV": "max_volts", "CP": "max_watts"}


@dataclass
class Walk:
    """What is known at a step: the instruments, and what the steps before it have set and measured."""

    roles: Mapping[str, BoundRole]
    can_answer: bool = True                                     # somebody is there for an `operator` step
    names: frozenset[str] = frozenset()                         # of all steps, for a better message
    settings: dict[str, dict[str, Any]] = field(default_factory=dict)   # of each role that switches something
    results: set[str] = field(default_factory=set)              # the numbers that a `compute` can use
    doubtful: set[str] = field(default_factory=set)             # steps with a mistake, and the roles they are about: no
                                                                # second message about what follows from it

    def role(self, name: Word, *kinds: str) -> BoundRole:
        if name not in self.roles:
            raise Wrong(name, f"there is no role {name!r}{nearest(name, self.roles)}")
        found = self.roles[name]
        if kinds and found.role.kind not in kinds:
            raise Wrong(name, f"the role {name} is {found.role.kind}; this needs one that is {' or '.join(kinds)}")
        return found

    def reading(self, name: Word) -> BoundReading:
        role, dot, reading = name.partition(".")
        if not dot or not reading:
            raise Wrong(name, f"{name!r}: a reading is written ROLE.READING, like dmm.primary or rail.CH1.voltage")
        return self.role(Word(role, name.line)).reading(reading, name)

    def number(self, name: Word, step: PlannedStep) -> str:
        """The full name of an earlier result: the one in the same round of the sweep comes first."""
        places = places_of(name, step)
        for place in places:
            if place in self.results:
                return place
        if any(place == step_ or place.startswith(f"{step_}.") for place in places for step_ in self.doubtful):
            return str(name)
        if any(place in self.names for place in places):
            raise Wrong(name, f"{name!r} is not a number that has been measured before this step")
        raise Wrong(name, f"there is no result {name!r}{nearest(name, self.results)}")


def places_of(name: str, step: PlannedStep) -> list[str]:
    """What the result `name` can be called, seen from this step: the first that there is, is meant."""
    return [*(f"{round_}.{name}" for round_ in reversed(step.within)), str(name)]


def fits(found: Limits, reading: BoundReading, at: Word) -> None:
    """Can this reading have these limits?"""
    if found.must_be is not None:
        if reading.words is None:
            raise Wrong(found.must_be, f"{at} is a number: it needs min or max, not must_be")
        if found.must_be.casefold() not in (word.casefold() for word in reading.words):
            raise Wrong(found.must_be, f"{at} is one of {', '.join(reading.words)}, never {found.must_be!r}")
    elif found and reading.words is not None:
        raise Wrong(found.line, f"{at} is one of {', '.join(reading.words)}: it needs must_be, not min or max")
    elif found.unit is not None and reading.never_said:
        raise Wrong(found.line, f"{at}: the instrument does not say which unit that is in, so write its limits without "
                                f"{found.unit}" + (f", or read one of {', '.join(reading.instead)}" if reading.instead else ""))
    elif found.unit is not None and reading.unit is not None:
        known = parse_unit(reading.unit)
        if known is None or known[0] != found.unit:
            raise Wrong(found.line, f"{at} is in {reading.unit or 'plain numbers'}, not {found.unit}")


# ---- the actions ---------------------------------------------------------------------------------------------
class Action:
    """One step's action, read from the plan. `can_fail`: it has a limit, so that `on_fail` means something."""

    name: ClassVar[str]
    reads: ClassVar[bool] = False                   # it only looks, so it may be repeated
    in_teardown: ClassVar[bool] = False
    can_fail: bool = False

    @classmethod
    def parse(cls, args: Table) -> Action:
        raise NotImplementedError

    def check(self, walk: Walk, step: PlannedStep) -> None:
        """Raises `Wrong`. Notes in `walk` what the step sets or measures."""

    def __str__(self) -> str:
        raise NotImplementedError


def _role_of(args: Table, action: str) -> Word:
    return a_word(needed(args, "role", action), f"{action}: role")


def _numbers(args: Table, units: Mapping[str, str], what: str, **bounds: Any) -> dict[str, float]:
    return {key: a_number(args[key], f"{what}: {key}", unit, **bounds) for key, unit in units.items() if key in args}


def _shown(settings: Mapping[str, Any], units: Mapping[str, str]) -> str:
    return ", ".join(("on" if value else "off") if isinstance(value, bool) else format_eng(value, units.get(key, "")) if
                     isinstance(value, float) else str(value) for key, value in settings.items() if value is not None)


def _only_off_in_teardown(step: PlannedStep, settings: Mapping[str, Any], action: str) -> None:
    if step.teardown and settings != {"on": False}:
        raise Wrong(step.args, f"{action}: a teardown only switches off (on: off)")


@dataclass(frozen=True)
class SetOutput(Action):
    name = "set_output"
    in_teardown = True
    role: Word
    settings: dict[str, Any]                        # volts, amps, on
    lines: Table = field(repr=False, compare=False)

    @classmethod
    def parse(cls, args: Table) -> SetOutput:
        only(args, ("role", "volts", "amps", "on"), cls.name)
        settings: dict[str, Any] = _numbers(args, dict(_VOLTS_AMPS), cls.name, least=0.0)
        if "on" in args:
            settings["on"] = a_switch(args["on"], f"{cls.name}: on")
        if not settings:
            raise Wrong(args, f"{cls.name} needs volts, amps or on")
        return cls(_role_of(args, cls.name), settings, args)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        bound = walk.role(self.role, "supply")
        _only_off_in_teardown(step, self.settings, self.name)
        assert bound.limits is not None and bound.channel is not None
        for key, unit in _VOLTS_AMPS:
            if (value := self.settings.get(key)) is None:
                continue
            _within(self.lines[key], f"{self.name}: {key}", value, unit, getattr(bound.role, f"max_{key}"), bound,
                    bound.limits.limit(bound.channel, "v_max" if key == "volts" else "i_max"))
        now = walk.settings.setdefault(self.role, {})
        now.update(self.settings)
        volts, amps, most = now.get("volts"), now.get("amps"), bound.role.max_watts
        if most is not None and volts is not None and amps is not None and volts * amps > most * (1 + 1e-9):
            raise Wrong(self.lines, f"{self.name}: {volts:g} V and {amps:g} A are {volts * amps:g} W, more than the max_watts "
                                    f"of {self.role} ({most:g} W)")
        if self.settings.get("on") and (volts is None or amps is None) and self.role not in walk.doubtful:
            raise Wrong(self.lines, f"{self.name}: {self.role} would be switched on without the plan having set its "
                                    f"{'volts' if volts is None else 'amps'}")

    def __str__(self) -> str:
        return f"{self.role}: {_shown(self.settings, dict(_VOLTS_AMPS))}"


def _within(at: Any, what: str, value: float, unit: str, ceiling: float | None, bound: BoundRole, most: float) -> None:
    if ceiling is not None and value > ceiling:
        raise Wrong(at, f"{what}: {value:g} {unit} is above the ceiling of {bound.role.name} ({ceiling:g} {unit}, line "
                        f"{bound.role.line})")
    if value > most:
        raise Wrong(at, f"{what}: {value:g} {unit} is more than {bound.instrument} ({bound.model.display_name}) can do "
                        f"({most:g} {unit})")


@dataclass(frozen=True)
class SetLoad(Action):
    name = "set_load"
    in_teardown = True
    role: Word
    settings: dict[str, Any]                        # mode, on; the level is known once the mode is
    lines: Table = field(repr=False, compare=False)

    @classmethod
    def parse(cls, args: Table) -> SetLoad:
        only(args, ("role", "mode", "level", "on"), cls.name)
        settings: dict[str, Any] = {}
        if "mode" in args:
            settings["mode"] = one_of(args["mode"], _MODE_UNITS, f"{cls.name}: mode")
        if "level" in args:
            settings["level"] = quantity(args["level"], f"{cls.name}: level")[0]
        if "on" in args:
            settings["on"] = a_switch(args["on"], f"{cls.name}: on")
        if not settings:
            raise Wrong(args, f"{cls.name} needs mode, level or on")
        return cls(_role_of(args, cls.name), settings, args)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        bound = walk.role(self.role, "load")
        _only_off_in_teardown(step, self.settings, self.name)
        now = walk.settings.setdefault(self.role, {})
        mode = self.settings.get("mode", now.get("mode"))
        if "mode" in self.settings and mode != now.get("mode") and "level" not in self.settings:
            raise Wrong(self.lines, f"{self.name}: a new mode needs its level, too")
        if "level" in self.settings:
            if mode is None:
                if self.role in walk.doubtful:
                    return
                raise Wrong(self.lines["level"], f"{self.name}: a level needs a mode (CC, CV, CR or CP)")
            self._check_level(bound, mode)
        now.update(self.settings)
        if self.settings.get("on") and "level" not in now and self.role not in walk.doubtful:
            raise Wrong(self.lines, f"{self.name}: {self.role} would be switched on without the plan having set its mode and "
                                    "level")

    def _check_level(self, bound: BoundRole, mode: str) -> None:
        assert bound.limits is not None
        at, what, unit = self.lines["level"], f"{self.name}: level", _MODE_UNITS[mode]
        if mode not in bound.limits.modes:
            raise Wrong(self.lines.get("mode", at), f"{self.name}: {bound.instrument} ({bound.model.display_name}) has no {mode}"
                                                    f"{nearest(mode, bound.limits.modes)}")
        level = a_number(at, what, unit, least=0.0)
        role = bound.role
        if mode == "CR":
            least = self._least_ohms(bound)
            if level < least * (1 - 1e-9):
                raise Wrong(at, f"{what}: {level:g} Ω would take more than {role.name} may at {role.max_volts:g} V (line "
                                f"{role.line}): {least:.4g} Ω are the least")
            _within(at, what, level, unit, None, bound, bound.limits.limit(mode, "max"))
            return
        ceiling = getattr(role, _MODE_CEILINGS[mode])
        if ceiling is None:
            raise Wrong(at, f"{what}: {mode} needs {_MODE_CEILINGS[mode]} at the role {role.name} (line {role.line}), or "
                            "nothing would limit it")
        _within(at, what, level, unit, ceiling, bound, bound.limits.limit(mode, "max"))

    @staticmethod
    def _least_ohms(bound: BoundRole) -> float:
        """A resistance has no ceiling of its own: what it takes depends on the voltage."""
        role = bound.role
        if role.max_volts is None or role.max_amps is None and role.max_watts is None:
            raise Wrong(role.line, f"{role.name}: CR needs max_volts, and max_amps or max_watts: what a resistance takes "
                                   "depends on the voltage")
        return max(0.0 if role.max_amps is None else role.max_volts / role.max_amps,
                   0.0 if role.max_watts is None else role.max_volts ** 2 / role.max_watts)

    def __str__(self) -> str:
        return f"{self.role}: {_shown(self.settings, {'level': _MODE_UNITS.get(self.settings.get('mode', ''), '')})}"


@dataclass(frozen=True)
class SetGenerator(Action):
    name = "set_generator"
    in_teardown = True
    role: Word
    settings: dict[str, Any]                        # shape, freq, amplitude, offset, duty, on
    lines: Table = field(repr=False, compare=False)
    _UNITS: ClassVar[dict[str, str]] = {"freq": "Hz", "amplitude": "V", "offset": "V", "duty": "%"}
    _RANGES: ClassVar[dict[str, str]] = {"freq": "dds_freq", "amplitude": "dds_amp", "offset": "dds_offset",
                                         "duty": "dds_duty"}

    @classmethod
    def parse(cls, args: Table) -> SetGenerator:
        only(args, ("role", "shape", *cls._UNITS, "on"), cls.name)
        settings: dict[str, Any] = {}
        if "shape" in args:
            settings["shape"] = one_of(args["shape"], hw.DDS_SHAPES, f"{cls.name}: shape")
        for key, unit in cls._UNITS.items():
            if key in args:
                least, most = hw.RANGES[cls._RANGES[key]]
                settings[key] = a_number(args[key], f"{cls.name}: {key}", unit, least=least, most=most)
        if "on" in args:
            settings["on"] = a_switch(args["on"], f"{cls.name}: on")
        if not settings:
            raise Wrong(args, f"{cls.name} needs shape, freq and amplitude, or on")
        return cls(_role_of(args, cls.name), settings, args)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        walk.role(self.role, "generator")
        _only_off_in_teardown(step, self.settings, self.name)
        now = walk.settings.setdefault(self.role, {})
        now.update(self.settings)
        missing = [key for key in ("shape", "freq", "amplitude") if key not in now]
        if missing and self.settings != {"on": False} and self.role not in walk.doubtful:
            raise Wrong(self.lines, f"{self.name}: the plan has not set {' and '.join(missing)} of {self.role}")

    def __str__(self) -> str:
        return f"{self.role}: {_shown(self.settings, self._UNITS)}"


@dataclass(frozen=True)
class SetIo(Action):
    name = "set_io"
    in_teardown = True
    role: Word
    outputs: dict[Word, Word]

    @classmethod
    def parse(cls, args: Table) -> SetIo:
        role = _role_of(args, cls.name)
        outputs = {key: a_word(value, f"{cls.name}: {key}") for key, value in args.items() if key != "role"}
        if not outputs:
            raise Wrong(args, f"{cls.name} needs at least one output: {{role: {role}, fan: 50}}")
        return cls(role, outputs)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        self.values(walk.role(self.role, "io"))

    def values(self, bound: BoundRole) -> dict[str, float | str]:
        """The outputs in the order of the plan, each value as the board can have it."""
        board = bound.board
        assert board is not None
        for name in self.outputs:
            if name in board.inputs and name in bound.role.uses:
                raise Wrong(name, f"{self.name}: {name} of {self.role} is an input")
            if name not in bound.switches:
                raise Wrong(name, f"{self.name}: {name!r} is not among the outputs in the uses of {self.role} (line "
                                  f"{bound.role.line}){nearest(name, bound.switches)}")
        return {str(name): _for_board(board.outputs[name], value) for name, value in self.outputs.items()}

    def __str__(self) -> str:
        return f"{self.role}: {', '.join(f'{k} {v}' for k, v in self.outputs.items())}"


def _for_board(channel: Any, value: Word) -> float | str:
    """A value as the board's description file allows it. A number can have a suffix, or the unit of the file."""
    wanted: Any = str(value)
    if channel.values is None:
        number, unit = quantity(value, channel.name)
        if unit is not None:
            known = parse_unit(channel.unit)
            if known is None or known[0] != unit:
                raise Wrong(value, f"{channel.name} is in {channel.unit or 'plain numbers'}, not {unit}")
            number = float(f"{number / known[1]:.12g}")
        wanted = number
    try:
        return channel.wanted(wanted)
    except ValueError as exc:
        raise Wrong(value, str(exc)) from None


@dataclass(frozen=True)
class RunIo(Action):
    name = "run_io"
    in_teardown = True
    role: Word
    action: Word
    params: dict[Word, Word]

    @classmethod
    def parse(cls, args: Table) -> RunIo:
        action = a_word(needed(args, "action", cls.name), f"{cls.name}: action")
        return cls(_role_of(args, cls.name), action, {k: a_word(v, f"{cls.name}: {k}") for k, v in args.items()
                                                      if k not in ("role", "action")})

    def check(self, walk: Walk, step: PlannedStep) -> None:
        self.values(walk.role(self.role, "io"))

    def values(self, bound: BoundRole) -> dict[str, float | str]:
        assert bound.board is not None
        known = [name for name in bound.role.uses if name in bound.board.actions]
        if self.action not in known:
            raise Wrong(self.action, f"{self.name}: {self.action!r} is not among the actions in the uses of {self.role} "
                                     f"(line {bound.role.line}){nearest(self.action, known)}")
        action = bound.board.actions[self.action]
        for name in self.params:
            if name not in action.params:
                raise Wrong(name, f"{self.name}: {self.action} has no {name!r}{nearest(name, action.params)}")
        for name, channel in action.params.items():
            if name not in self.params:
                raise Wrong(self.action, f"{self.name}: {self.action} needs {name}: {channel.takes()}")
        return {str(name): _for_board(action.params[name], value) for name, value in self.params.items()}

    def __str__(self) -> str:
        return f"{self.role}: {self.action}{''.join(f', {k} {v}' for k, v in self.params.items())}"


# ---- scopes --------------------------------------------------------------------------------------------------
def _channel_of(bound: BoundRole, word: Word, what: str) -> int:
    """`1`, `ch1` or, on a Fluke, `A` -> 1."""
    names = [name.casefold() for name in bound.model.channels]
    text = word.strip().casefold()
    m = _CHANNEL.fullmatch(text)
    number = names.index(text) + 1 if text in names else int(m[1]) if m else 0
    if not 1 <= number <= len(names):
        raise Wrong(word, f"{what}: {bound.role.name} ({bound.model.display_name}) has no channel {word!r} (it has: "
                          f"{', '.join(bound.model.channels)})")
    return number


@dataclass(frozen=True)
class SetScope(Action):
    """With the names of `metrideck set`: `{ch1: {scale: 2}, timebase: {scale: 500u}, trigger: {level: 2.5}}`."""

    name = "set_scope"
    role: Word
    channels: dict[Word, dict[str, Any]]
    timebase: float | None
    trigger: dict[str, Any]
    lines: Table = field(repr=False, compare=False)

    @classmethod
    def parse(cls, args: Table) -> SetScope:
        channels: dict[Word, dict[str, Any]] = {}
        for key, value in args.items():
            if key in ("role", "timebase", "trigger"):
                continue
            if not re.fullmatch(r"(?i)ch[1-9]", key):
                raise Wrong(key, f"{cls.name} has no {key!r}{nearest(key, ('role', 'ch1', 'ch2', 'timebase', 'trigger'))}")
            channels[key] = cls._channel(key, a_table(value, f"{cls.name}: {key}"))
        timebase = None
        if "timebase" in args:
            table = a_table(args["timebase"], f"{cls.name}: timebase")
            only(table, ("scale",), f"{cls.name}: timebase")
            timebase = a_number(needed(table, "scale", "timebase"), "timebase: scale", "s", above=0.0)
        trigger = cls._trigger(a_table(args["trigger"], f"{cls.name}: trigger")) if "trigger" in args else {}
        if not channels and timebase is None and not trigger:
            raise Wrong(args, f"{cls.name} needs a channel (ch1), timebase or trigger")
        return cls(_role_of(args, cls.name), channels, timebase, trigger, args)

    @staticmethod
    def _channel(name: Word, table: Table) -> dict[str, Any]:
        only(table, ("enabled", "scale", "offset", "coupling", "probe"), name)
        found: dict[str, Any] = {}
        if "enabled" in table:
            found["enabled"] = a_switch(table["enabled"], f"{name}: enabled")
        if "probe" in table:
            found["probe"] = a_number(table["probe"], f"{name}: probe", above=0.0)
        if "scale" in table:
            found["scale"] = a_number(table["scale"], f"{name}: scale", "V", above=0.0)
        if "offset" in table:
            found["offset"] = a_number(table["offset"], f"{name}: offset", "V")
        if "coupling" in table:
            found["coupling"] = one_of(table["coupling"], hw.COUPLINGS, f"{name}: coupling")
        if not found:
            raise Wrong(table, f"{name} has no settings")
        return found

    @staticmethod
    def _trigger(table: Table) -> dict[str, Any]:
        only(table, ("source", "level", "slope", "sweep"), "trigger")
        found: dict[str, Any] = {}
        if "source" in table:
            found["source"] = a_word(table["source"], "trigger: source")
        if "level" in table:
            found["level"] = a_number(table["level"], "trigger: level", "V")
        if "slope" in table:
            found["slope"] = one_of(table["slope"], hw.SLOPES, "trigger: slope")
        if "sweep" in table:
            found["sweep"] = one_of(table["sweep"], hw.SWEEPS, "trigger: sweep")
        if not found:
            raise Wrong(table, "trigger has no settings")
        return found

    def check(self, walk: Walk, step: PlannedStep) -> None:
        bound = walk.role(self.role, "scope")
        if bound.is_fluke:
            raise Wrong(self.role, f"{self.name}: a plan cannot set up a {bound.model.display_name}: set it by hand before the "
                                   "run")
        for name, settings in self.channels.items():
            _channel_of(bound, name, self.name)
            table = self.lines[name]
            if "probe" in settings and bound.model.id == "dso2d15" and settings["probe"] not in hw.PROBES:
                raise Wrong(table["probe"], f"{name}: probe must be one of {', '.join(f'{p:g}' for p in hw.PROBES)}")
            if "scale" in settings and (steps := self._volt_steps(bound, settings.get("probe"))) is not None:
                _one_step(table["scale"], f"{name}: scale", settings["scale"], steps, "V/div")
        if self.timebase is not None and (steps := {
                "dso2d15": hw.TIMEBASES, Hantek2xx2.model_id: Hantek2xx2.timebase_choices}.get(bound.model.id)) is not None:
            _one_step(self.lines["timebase"]["scale"], "timebase: scale", self.timebase, steps, "s/div")
        if "source" in self.trigger:
            _channel_of(bound, self.trigger["source"], "trigger: source")

    @staticmethod
    def _volt_steps(bound: BoundRole, probe: float | None) -> tuple[float, ...] | None:
        """The scales that there are; None if only the scope itself knows. Without `probe`, those of every probe."""
        steps, probes = {"dso2d15": (hw.CH_SCALES_1X, hw.PROBES), Hantek2xx2.model_id: (
            Hantek2xx2.vdiv_choices, Hantek2xx2.probe_choices)}.get(bound.model.id, (None, ()))
        return None if steps is None else tuple(sorted({s * p for s in steps for p in ((probe,) if probe else probes)}))

    def __str__(self) -> str:
        parts = [f"{ch} {_shown(settings, {'scale': 'V/div', 'offset': 'V'})}" for ch, settings in self.channels.items()]
        if self.timebase is not None:
            parts.append(f"timebase {format_eng(self.timebase, 's/div')}")
        if self.trigger:
            parts.append(f"trigger {_shown(self.trigger, {'level': 'V'})}")
        return f"{self.role}: {'; '.join(parts)}"


def _one_step(at: Word, what: str, value: float, steps: tuple[float, ...], unit: str) -> None:
    if not any(math.isclose(value, step, rel_tol=1e-6) for step in steps):
        raise Wrong(at, f"{what} must be a 1-2-5 step from {format_eng(steps[0], unit)} to {format_eng(steps[-1], unit)}, not "
                        f"{format_eng(value, unit)}")


@dataclass(frozen=True)
class Capture(Action):
    name = "capture"
    reads = True
    role: Word
    channels: tuple[Word, ...]
    checks: dict[Word, Limits]
    timeout_s: float

    @classmethod
    def parse(cls, args: Table) -> Capture:
        only(args, ("role", "channels", "check", "timeout_s"), cls.name)
        channels = tuple(a_word(ch, f"{cls.name}: channels")
                         for ch in items(needed(args, "channels", cls.name), f"{cls.name}: channels"))
        checks: dict[Word, Limits] = {}
        for key, value in a_table(args.get("check", Table((), args.line)), f"{cls.name}: check").items():
            table = a_table(value, f"{cls.name}: {key}")
            only(table, LIMITS, key)
            checks[key] = limits(table, key)
        timeout_s = a_number(args["timeout_s"], f"{cls.name}: timeout_s", "s", above=0.0) if "timeout_s" in args else 5.0
        return cls(_role_of(args, cls.name), channels, checks, timeout_s)

    @property
    def can_fail(self) -> bool:                     # type: ignore[override]
        return any(self.checks.values())

    def check(self, walk: Walk, step: PlannedStep) -> None:
        bound = walk.role(self.role, "scope")
        numbers = self.numbers(bound)
        for key, found in self.checks.items():
            channel, item = self.item(bound, key)
            if channel not in numbers:
                raise Wrong(key, f"{self.name}: {key} is checked, but channel {channel} is not captured")
            unit = hw.MEASURE_UNITS.get(item, None if bound.is_fluke else "V")
            fits(found, BoundReading(str(self.role), item, unit), key)
            walk.results.add(f"{step.name}.ch{channel}.{item}")

    def numbers(self, bound: BoundRole) -> tuple[int, ...]:
        found: list[int] = []
        for word in self.channels:
            if (number := _channel_of(bound, word, self.name)) in found:
                raise Wrong(word, f"{self.name}: channel {word} is there twice")
            found.append(number)
        return tuple(found)

    def item(self, bound: BoundRole, key: Word) -> tuple[int, str]:
        channel, dot, item = key.rpartition(".")
        if not dot:
            raise Wrong(key, f"{self.name}: a check is written CHANNEL.ITEM, like ch1.vpp, not {key!r}")
        if item not in SAMPLE_ITEMS:
            raise Wrong(key, f"{self.name}: a capture has no {item!r}{nearest(item, SAMPLE_ITEMS)}")
        return _channel_of(bound, Word(channel, key.line), self.name), item

    def __str__(self) -> str:
        checks = "".join(f"; {key} {found}" for key, found in self.checks.items())
        return f"{self.role}: {', '.join(self.channels)}{checks}"


# ---- waiting and measuring ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Wait(Action):
    name = "wait"
    in_teardown = True
    seconds: float

    @classmethod
    def parse(cls, args: Table) -> Wait:
        only(args, ("seconds",), cls.name)
        return cls(a_number(needed(args, "seconds", cls.name), f"{cls.name}: seconds", "s", above=0.0))

    def __str__(self) -> str:
        return format_eng(self.seconds, "s") if self.seconds < 1 else f"{self.seconds:g} s"


@dataclass(frozen=True)
class WaitUntil(Action):
    name = "wait_until"
    in_teardown = True
    read: Word
    limits: Limits
    timeout_s: float
    can_fail: bool = False                          # `on_timeout: fail`

    @classmethod
    def parse(cls, args: Table) -> WaitUntil:
        only(args, ("read", *LIMITS, "timeout_s", "on_timeout"), cls.name)
        read = a_word(needed(args, "read", cls.name), f"{cls.name}: read")
        found = limits(args, cls.name)
        if not found:
            raise Wrong(args, f"{cls.name} needs min, max or must_be")
        timeout = a_number(needed(args, "timeout_s", cls.name), f"{cls.name}: timeout_s", "s", above=0.0)
        fails = "on_timeout" in args and one_of(args["on_timeout"], ("error", "fail"), f"{cls.name}: on_timeout") == "fail"
        return cls(read, found, timeout, fails)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        fits(self.limits, walk.reading(self.read), self.read)

    def __str__(self) -> str:
        return f"{self.read} {self.limits}, for {self.timeout_s:g} s at most"


@dataclass(frozen=True)
class Measure(Action):
    name = "measure"
    reads = True
    read: Word
    limits: Limits

    @classmethod
    def parse(cls, args: Table) -> Measure:
        only(args, ("read", *LIMITS), cls.name)
        return cls(a_word(needed(args, "read", cls.name), f"{cls.name}: read"), limits(args, cls.name))

    @property
    def can_fail(self) -> bool:                     # type: ignore[override]
        return bool(self.limits)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        reading = walk.reading(self.read)
        fits(self.limits, reading, self.read)
        if reading.words is None:
            walk.results.add(step.name)

    def __str__(self) -> str:
        return f"{self.read}, {self.limits}"


@dataclass(frozen=True)
class LcrSweep(Action):
    """With the names and defaults of `metrideck lcr sweep`."""

    name = "lcr_sweep"
    role: Word
    settings: dict[str, Any]

    @classmethod
    def parse(cls, args: Table) -> LcrSweep:
        only(args, ("role", "freqs", "func", "sec", "circuit", "level", "speed", "bias"), cls.name)
        settings: dict[str, Any] = {"freqs": tuple(map(str, SUPPORTED_FREQUENCIES))}
        if "freqs" in args:
            settings["freqs"] = tuple(_as_the_meter(format_freq_arg, f, "freqs") for f in items(args["freqs"], "freqs"))
            if "AUTO" in settings["freqs"]:
                raise Wrong(args["freqs"], f"{cls.name}: freqs needs frequencies, not AUTO")
        for key, choices, default in (("func", SUPPORTED_FUNCS, "AUTO"), ("sec", SUPPORTED_SECS, "ESR"),
                                      ("circuit", SUPPORTED_CIRCUITS, "SER"), ("speed", SUPPORTED_SPEEDS, "MED")):
            settings[key] = one_of(args[key], choices, f"{cls.name}: {key}") if key in args else default
        for key, written in (("level", format_level_arg), ("bias", format_bias_arg)):
            settings[key] = _as_the_meter(written, args[key], key) if key in args else None
        return cls(_role_of(args, cls.name), settings)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        walk.role(self.role, "lcr")

    def __str__(self) -> str:
        return f"{self.role}: {self.settings['func']}/{self.settings['sec']} at {', '.join(self.settings['freqs'])} Hz"


def _as_the_meter(written: Any, value: Any, what: str) -> str:
    word = a_word(value, f"lcr_sweep: {what}")
    try:
        return written(str(word))
    except ValueError as exc:
        raise Wrong(word, f"lcr_sweep: {exc}") from None


@dataclass(frozen=True)
class Compute(Action):
    name = "compute"
    how: str                                        # ratio, difference, product
    of: tuple[Word, Word]
    limits: Limits
    HOW: ClassVar[dict[str, str]] = {"ratio": "/", "difference": "-", "product": "*"}

    @classmethod
    def parse(cls, args: Table) -> Compute:
        only(args, (*cls.HOW, "min", "max"), cls.name)
        given = [key for key in args if key in cls.HOW]
        if len(given) != 1:
            raise Wrong(args, f"{cls.name} needs one of {', '.join(cls.HOW)}")
        of: Items = items(args[given[0]], f"{cls.name}: {given[0]}")
        if len(of) != 2:
            raise Wrong(of, f"{cls.name}: {given[0]} needs two results of earlier steps, not {len(of)} (a name with [ ] or a "
                            "comma has to be in quotes)")
        found = limits(args, cls.name)
        if found.unit is not None:
            raise Wrong(found.line, f"{cls.name}: its limits are plain numbers, without {found.unit}")
        first, second = (a_word(name, f"{cls.name}: {given[0]}") for name in of)
        return cls(str(given[0]), (first, second), found)

    @property
    def can_fail(self) -> bool:                     # type: ignore[override]
        return bool(self.limits)

    def check(self, walk: Walk, step: PlannedStep) -> None:
        for name in self.of:
            walk.number(name, step)
        walk.results.add(step.name)

    def __str__(self) -> str:
        return f"{self.of[0]} {self.HOW[self.how]} {self.of[1]}, {self.limits}"


@dataclass(frozen=True)
class Operator(Action):
    """`do`: something to do, answered with done. `ask`: a question, answered with passed or failed."""

    name = "operator"
    text: str
    can_fail: bool

    @classmethod
    def parse(cls, args: Table) -> Operator:
        only(args, ("do", "ask"), cls.name)
        if len(args) != 1:
            raise Wrong(args, f"{cls.name} needs either do (something to do) or ask (a question that is passed or failed)")
        (kind, text), = args.items()
        return cls(str(a_word(text, f"{cls.name}: {kind}").strip()), kind == "ask")

    def check(self, walk: Walk, step: PlannedStep) -> None:
        if not walk.can_answer:
            raise Wrong(step.line, f"{self.name}: nobody can answer here: it needs a terminal, and no --json, or `ask` from "
                                   "Python (with --fake it is answered by itself)")

    def __str__(self) -> str:
        return self.text


ACTIONS: dict[str, type[Action]] = {action.name: action for action in (
    SetOutput, SetLoad, SetGenerator, SetIo, RunIo, SetScope, Wait, WaitUntil, Measure, Capture, LcrSweep, Compute, Operator)}
