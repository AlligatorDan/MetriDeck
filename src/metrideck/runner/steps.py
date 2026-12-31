"""Carrying out the steps of a plan: one function for each action. What it returns is what was read; what does not work raises
`DsoError`, which ends the run."""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..errors import DsoError, NoTrigger
from ..records.run_record import Value, finite
from ..units import parse_unit
from ..waveform import Capture as Waveform
from .actions import (Action, Capture, Compute, LcrSweep, Measure, Operator, RunIo, SetGenerator, SetIo, SetLoad, SetOutput,
                      SetScope, Wait, WaitUntil, _channel_of, places_of)
from .expand import PlannedStep
from .fields import Limits, Word
from .opened import AScope, Board, Got, Hantek, Lcr, OpenBench, SupplyOrLoad, sampled

_ASK_EVERY_S = 0.2                          # `wait_until`


@dataclass
class Outcome:
    """`failed`: a limit was not met, and why. `files`: what it has saved."""

    values: list[Value] = field(default_factory=list)
    failed: str = ""
    files: list[str] = field(default_factory=list)


class Running(Protocol):
    """What a step can use of the run (`run.Runner`)."""

    bench: OpenBench
    results: dict[str, float | None]        # of the steps so far, in base units. None: it had no value
    generator: dict[str, dict[str, Any]]    # what the plan has set of each

    def pause(self, seconds: float) -> None:
        """Raises if the run is to stop."""

    def elapsed(self) -> float: ...

    def ask(self, text: str, question: bool) -> bool: ...

    def may_be_on(self, name: str) -> None:
        """Goes into the journal before it is switched."""

    def save_capture(self, capture: Waveform, settings: dict[str, str], step: str) -> str: ...

    def save_sweep(self, sweep: Any, step: str, instrument: str) -> str: ...


# ---- readings and limits ----------------------------------------------------------------------------------------
def judged(name: str, got: Got, limits: Limits) -> Value:
    """A reading against its limits. Without a value it never passes. Limits with a unit are in base units, and the reading is
    brought to them; without one they are in whatever the reading is in."""
    value, unit = got.value, got.unit
    if isinstance(value, (int, float)):
        value = finite(value)
        if limits.unit is not None:
            known = parse_unit(unit) if unit else None
            if known is None or known[0] != limits.unit:
                raise DsoError(f"{name} is in {unit or 'a unit that the instrument does not say'}, and its limits are in "
                               f"{limits.unit}")
            unit, value = known[0], None if value is None else float(f"{value * known[1]:.12g}")
    out = Value(name, value, unit, limits.min, limits.max, None if limits.must_be is None else str(limits.must_be))
    if value is None:
        out.why = got.why or "no valid number"
    elif limits:
        if limits.must_be is not None:
            good = str(value).casefold() == limits.must_be.casefold()
        else:
            good = isinstance(value, float) and (limits.min is None or value >= limits.min) and (
                limits.max is None or value <= limits.max)
        out.why = "" if good else f"it has to be {limits}" if limits.must_be is None else str(limits)
    if limits:
        out.ok = not out.why
    return out


def _in_base_units(value: Value) -> float | None:
    if not isinstance(value.value, float):
        return None
    known = parse_unit(value.unit) if value.unit else None
    return value.value * (known[1] if known else 1.0)


def _outcome(values: list[Value], files: list[str] | None = None) -> Outcome:
    return Outcome(values, "; ".join(str(v) for v in values if v.ok is False), files or [])


def _read(run: Running, name: Word) -> Got:
    role, _, reading = name.partition(".")
    opened = run.bench.opened[role]
    return opened.read(next(b for b in opened.roles if b.role.name == role), reading, run.pause)


# ---- one for each action -----------------------------------------------------------------------------------------
def _set_output(a: SetOutput | SetLoad, step: PlannedStep, run: Running) -> Outcome:
    opened = run.bench.opened[a.role]
    assert isinstance(opened, SupplyOrLoad)
    bound = next(b for b in opened.roles if b.role.name == a.role)
    settings = dict(a.settings)
    if settings.get("on"):
        run.may_be_on(f"{a.role}.{bound.channel}" if bound.channel else str(a.role))
    opened.set(bound, settings)
    return Outcome()


def _set_generator(a: SetGenerator, step: PlannedStep, run: Running) -> Outcome:
    opened = run.bench.opened[a.role]
    assert isinstance(opened, Hantek)
    now = run.generator.setdefault(str(a.role), {})
    now.update({k: v for k, v in a.settings.items() if k != "on"})
    if a.settings.get("on"):
        run.may_be_on(f"{a.role}.generator")
    opened.generate(next(b for b in opened.roles if b.role.name == a.role), now, a.settings.get("on"))
    return Outcome()


def _set_io(a: SetIo, step: PlannedStep, run: Running) -> Outcome:
    opened = run.bench.opened[a.role]
    assert isinstance(opened, Board)
    bound = next(b for b in opened.roles if b.role.name == a.role)
    values = a.values(bound)
    for name in values:
        run.may_be_on(f"{a.role}.{name}")
    board = opened.driver.profile
    return Outcome([Value(f"{a.role}.{name}", value if isinstance(value, str) else finite(value), board.channel(name).unit or None)
                    for name, value in opened.set(values).items()])


def _run_io(a: RunIo, step: PlannedStep, run: Running) -> Outcome:
    opened = run.bench.opened[a.role]
    assert isinstance(opened, Board)
    answer = opened.driver.run(str(a.action), **a.values(opened.bound))
    return Outcome([Value(f"{a.role}.{a.action}.{name}", str(text)) for name, text in answer.items()])


def _scope(run: Running, role: Word) -> AScope:
    opened = run.bench.opened[role]
    assert isinstance(opened, AScope)
    return opened


def _set_scope(a: SetScope, step: PlannedStep, run: Running) -> Outcome:
    opened = _scope(run, a.role)
    trigger = dict(a.trigger)
    if "source" in trigger:
        trigger["source"] = _channel_of(opened.bound, trigger["source"], "trigger: source")
    opened.setup({_channel_of(opened.bound, name, a.name): settings for name, settings in a.channels.items()}, a.timebase, trigger)
    return Outcome()


def _capture(a: Capture, step: PlannedStep, run: Running) -> Outcome:
    opened = _scope(run, a.role)
    checks = {key: (*a.item(opened.bound, key), limits) for key, limits in a.checks.items()}
    try:
        capture, settings = opened.capture(a.numbers(opened.bound), a.timeout_s, run.pause)
    except NoTrigger as exc:
        if not a.can_fail:
            raise
        values = [judged(str(key), Got(None, None, f"no signal, or no trigger: {exc}"), limits)
                  for key, (_ch, _item, limits) in checks.items()]
        for channel, item, _limits in checks.values():
            run.results[f"{step.name}.ch{channel}.{item}"] = None
        return _outcome(values)
    values = []
    for key, (channel, item, limits) in checks.items():
        values.append(judged(str(key), sampled(capture, channel, item), limits))
        run.results[f"{step.name}.ch{channel}.{item}"] = _in_base_units(values[-1])
    return _outcome(values, [run.save_capture(capture, settings, step.name)])


def _wait(a: Wait, step: PlannedStep, run: Running) -> Outcome:
    run.pause(a.seconds)
    return Outcome()


def _wait_until(a: WaitUntil, step: PlannedStep, run: Running) -> Outcome:
    until = run.elapsed() + a.timeout_s
    while True:
        value = judged(str(a.read), _read(run, a.read), a.limits)
        if value.ok:
            return Outcome([value])
        if (left := until - run.elapsed()) <= 0:
            break
        run.pause(min(_ASK_EVERY_S, left))
    why = f"not within {a.timeout_s:g} s: {value}"
    if not a.can_fail:
        raise StepError(why, [value])
    return Outcome([value], why)


def _measure(a: Measure, step: PlannedStep, run: Running) -> Outcome:
    value = judged(str(a.read), _read(run, a.read), a.limits)
    if not isinstance(value.value, str):
        run.results[step.name] = _in_base_units(value)
    return _outcome([value])


def _lcr_sweep(a: LcrSweep, step: PlannedStep, run: Running) -> Outcome:
    opened = run.bench.opened[a.role]
    assert isinstance(opened, Lcr)
    with opened.driver.hold():
        sweep = opened.driver.sweep(**{**a.settings, "freqs": list(a.settings["freqs"])}, name=step.name,
                                    on_point=lambda _point: run.pause(0.0))
    return Outcome(files=[run.save_sweep(sweep, step.name, opened.bound.instrument)])


def _compute(a: Compute, step: PlannedStep, run: Running) -> Outcome:
    numbers = []
    for name in a.of:
        place = next(place for place in places_of(name, step) if place in run.results)
        if (number := run.results[place]) is None:
            got = Got(None, None, f"{place} has no value")
            break
        numbers.append(number)
    else:
        first, second = numbers
        if a.how == "ratio" and second == 0:
            got = Got(None, None, f"{a.of[1]} is 0")
        else:
            number = first / second if a.how == "ratio" else first - second if a.how == "difference" else first * second
            got = Got(number if math.isfinite(number) else None, None, "the result is too large")
    value = judged(a.how, got, a.limits)
    run.results[step.name] = _in_base_units(value)
    return _outcome([value])


def _operator(a: Operator, step: PlannedStep, run: Running) -> Outcome:
    good = run.ask(a.text, a.can_fail)
    return Outcome(failed="" if good or not a.can_fail else "answered with failed")


class StepError(DsoError):
    """A step that did not work, with what was read until then."""

    def __init__(self, message: str, values: list[Value]) -> None:
        super().__init__(message)
        self.values = values


_HOW: dict[type[Action], Callable[[Any, PlannedStep, Running], Outcome]] = {
    SetOutput: _set_output, SetLoad: _set_output, SetGenerator: _set_generator, SetIo: _set_io, RunIo: _run_io,
    SetScope: _set_scope, Wait: _wait, WaitUntil: _wait_until, Measure: _measure, Capture: _capture, LcrSweep: _lcr_sweep,
    Compute: _compute, Operator: _operator}


def carry_out(action: Action, step: PlannedStep, run: Running) -> Outcome:
    return _HOW[type(action)](action, step, run)


__all__ = ["Outcome", "Running", "StepError", "carry_out", "judged"]
