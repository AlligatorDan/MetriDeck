"""Everything that can be wrong with a plan, found before anything is switched, opened or asked."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..units import format_eng
from .actions import _MODE_UNITS, ACTIONS, Action, Capture, RunIo, SetGenerator, SetIo, SetLoad, SetOutput, Walk, fits
from .bind import BoundReading, BoundRole, bind_roles
from .expand import PlannedStep, expand
from .fields import PlanError, Problem, Word, Wrong
from .plan import Guard, Plan, load_plan


@dataclass(frozen=True)
class CheckedStep:
    planned: PlannedStep
    action: Action

    @property
    def name(self) -> str:
        return self.planned.name


@dataclass(frozen=True)
class CheckedGuard:
    guard: Guard
    reading: BoundReading


@dataclass(frozen=True)
class CheckedPlan:
    """A plan that may start on these instruments."""

    plan: Plan
    roles: dict[str, BoundRole]
    guards: tuple[CheckedGuard, ...]
    steps: tuple[CheckedStep, ...]
    teardown: tuple[CheckedStep, ...]
    simulated: bool

    @property
    def checks_anything(self) -> bool:
        """Without a limit in it, a run can be done, but never passed."""
        return any(step.action.can_fail for step in self.steps)

    def switches(self) -> dict[str, str]:
        """What the plan changes that a board under test can feel: role to what, with the highest values. Empty: it only
        measures. (The settings of a scope are put back.)"""
        most: dict[str, dict[tuple[str, str], float]] = {}
        names: dict[str, list[str]] = {}
        modes: dict[str, str] = {}
        for step in (*self.steps, *self.teardown):
            action = step.action
            if isinstance(action, (SetOutput, SetLoad, SetGenerator)):
                what, role = action.settings, str(action.role)
                if isinstance(action, SetOutput):
                    found = {("", unit): what[key] for key, unit in (("volts", "V"), ("amps", "A")) if key in what}
                elif isinstance(action, SetLoad):
                    mode = modes[role] = what.get("mode", modes.get(role, ""))
                    found = {(f"{mode} ", _MODE_UNITS[mode]): what["level"]} if "level" in what else {}
                else:
                    found = {("", "V peak to peak"): what["amplitude"]} if "amplitude" in what else {}
                    found |= {("offset ", "V"): abs(what["offset"])} if what.get("offset") else {}
                highest = most.setdefault(role, {})
                for key, value in found.items():
                    highest[key] = max(highest.get(key, 0.0), float(value))
            elif isinstance(action, (SetIo, RunIo)):
                found_names = [str(name) for name in action.outputs] if isinstance(action, SetIo) else [str(action.action)]
                listed = names.setdefault(str(action.role), [])
                listed += [name for name in found_names if name not in listed]
        said = {role: ", ".join(names_) for role, names_ in names.items()}
        for role, highest in most.items():
            bound = self.roles[role]
            first = bound.channel or {"load": "input", "generator": "generator"}.get(bound.role.kind, "")
            said[role] = ", ".join(filter(None, (first, *(f"{before}up to {format_eng(value, unit)}"
                                                          for (before, unit), value in highest.items()))))
        return {role: said[role] for role in self.roles if role in said}

    def to_json(self) -> dict[str, Any]:
        def steps(of: tuple[CheckedStep, ...]) -> list[dict[str, Any]]:
            return [{"name": s.name, "line": s.planned.line, "action": s.action.name, "what": str(s.action),
                     "on_fail": s.planned.on_fail, "retries": s.planned.retries} for s in of]

        return {"plan": self.plan.name, "file": self.plan.source, "sha256": self.plan.sha256, "simulated": self.simulated,
                "checks_anything": self.checks_anything,
                "roles": {name: {"is": r.role.kind, "instrument": r.instrument, "model": r.model.id, "channel": r.channel,
                                 "tested": None if self.simulated else r.tested}
                          for name, r in self.roles.items()},
                "switches": self.switches(),
                "guards": [{"read": str(g.guard.read), "limits": str(g.guard.limits), "trip": g.guard.trip,
                            "every_s": g.guard.every_s, "readings": g.guard.readings} for g in self.guards],
                "steps": steps(self.steps), "teardown": steps(self.teardown)}


def check_plan(plan: Plan | str | Path, binding: Mapping[str, str] | None = None, *, fake: bool = False,
               can_answer: bool = True) -> CheckedPlan:
    """Raises `PlanError` with everything that is wrong. `binding`: role to instrument id. `can_answer`: a person is there for
    the `operator` steps."""
    if not isinstance(plan, Plan):
        plan = load_plan(plan)
    binding = dict(binding or {})
    planned, teardown = expand(plan)
    roles, problems = bind_roles(plan.roles, binding, fake=fake)

    def collect(check: Callable[..., Any], *args: Any) -> Any:
        try:
            return check(*args)
        except Wrong as exc:
            problems.append(exc.problem)
            return None

    if len(roles) < len(plan.roles):                # (every step with one of the missing roles would be wrong, too)
        for step in (*planned, *teardown):
            collect(ACTIONS[step.action].parse, step.args)
        raise PlanError(plan.source, problems)
    walk = Walk(roles, can_answer or fake, frozenset(step.name for step in planned))

    def checked(step: PlannedStep) -> Any:
        found = collect(_step, step, walk)
        if found is None:
            walk.doubtful |= {step.name, *(role for role in (step.args.get("role"),) if isinstance(role, Word))}
        return found

    steps, done = tuple(map(checked, planned)), tuple(map(checked, teardown))
    captured = {roles[s.action.role].unit for s in steps
                if s is not None and isinstance(s.action, Capture) and s.action.role in roles}
    guards = tuple(collect(_guard, guard, walk, captured) for guard in plan.guards)
    if problems:
        raise PlanError(plan.source, problems)
    return CheckedPlan(plan, roles, guards, steps, done, fake)


def _step(step: PlannedStep, walk: Walk) -> CheckedStep:
    action = ACTIONS[step.action].parse(step.args)
    if step.teardown and not action.in_teardown:
        raise Wrong(step.line, f"{action.name} has no place in a teardown, which only makes things safe (it takes: "
                               f"{', '.join(a.name for a in ACTIONS.values() if a.in_teardown)})")
    action.check(walk, step)
    if step.retries and not (action.reads and action.can_fail):
        raise Wrong(step.line, f"retry is for a measure or capture with limits: {action.name} "
                               + ("has none here" if action.reads else "is never repeated by itself"))
    if step.continues and not action.can_fail:
        raise Wrong(step.line, f"on_fail: continue is for a step with limits. {action.name} has none here, and an instrument "
                               "that fails ends the run whatever on_fail says")
    return CheckedStep(step, action)


def _guard(guard: Guard, walk: Walk, captured: set[str]) -> CheckedGuard:
    reading = walk.reading(guard.read)
    bound = walk.role(Word(reading.role, guard.line), "io", "meter", "supply", "load")
    if bound.is_fluke and bound.unit in captured:
        raise Wrong(guard.line, f"the guard on {guard.read}: {bound.instrument} also takes captures, and cannot be read "
                                "meanwhile")
    fits(guard.limits, reading, guard.read)
    return CheckedGuard(guard, reading)


def problems_as_json(error: PlanError) -> dict[str, Any]:
    def one(problem: Problem) -> dict[str, Any]:
        return {"line": problem.line, "problem": problem.text}

    return {"file": error.source, "ok": False, "problems": [one(p) for p in error.problems]}
