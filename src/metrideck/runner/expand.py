"""A plan written out: every sweep as the steps it stands for, with its values in them."""
from __future__ import annotations

import itertools
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .fields import Items, PlanError, Problem, Table, Word, Wrong, nearest
from .plan import Plan, Step, Sweep

MOST_STEPS = 10_000
_REFERENCE = re.compile(r"\$([A-Za-z_]\w*)")


@dataclass(frozen=True)
class PlannedStep:
    """One step as it will be carried out."""

    name: str                                       # load_regulation[i_out=0.5].vout, or #3 for the third without an id
    line: int
    action: str
    args: Table
    on_fail: Literal["stop", "continue"] = "stop"
    retries: int = 0
    continues: bool = False                         # its own `on_fail: continue`, not that of a sweep around it
    teardown: bool = False
    values: dict[str, str] = field(default_factory=dict)        # of the sweeps around it
    within: tuple[str, ...] = ()                    # the names of the rounds it is in, the outermost first


def count(steps: tuple[Step | Sweep, ...]) -> int:
    return sum(math.prod(map(len, s.values.values())) * count(s.steps) if isinstance(s, Sweep) else 1 for s in steps)


def expand(plan: Plan) -> tuple[tuple[PlannedStep, ...], tuple[PlannedStep, ...]]:
    """Steps and teardown. Raises `PlanError`."""
    total = count(plan.steps)
    if total > MOST_STEPS:
        raise PlanError(plan.source, [Problem(None, f"the plan has {total:,} steps with its sweeps written out; "
                                                    f"{MOST_STEPS:,} are the most")])
    problems: list[Problem] = []
    steps = tuple(_written_out(plan.steps, "", {}, (), "stop", problems))
    teardown = tuple(_written_out(plan.teardown, "teardown.", {}, (), "stop", problems, teardown=True))
    if problems:
        raise PlanError(plan.source, problems)
    return steps, teardown


def _written_out(steps: tuple[Step | Sweep, ...], prefix: str, values: Mapping[str, Word], within: tuple[str, ...],
                 on_fail: Literal["stop", "continue"], problems: list[Problem], *,
                 teardown: bool = False) -> Iterator[PlannedStep]:
    for number, step in enumerate(steps, 1):
        name = f"{prefix}{step.id or f'#{number}'}"
        if isinstance(step, Sweep):
            for combination in itertools.product(*step.values.values()):
                here = dict(zip(step.values, combination))
                round_ = f"{name}[{','.join(f'{k}={v}' for k, v in here.items())}]"
                yield from _written_out(step.steps, f"{round_}.", {**values, **here}, (*within, round_),
                                        step.on_fail or on_fail, problems)
            continue
        try:
            args = _filled(step.args, values)
        except Wrong as exc:
            problems.append(exc.problem)
            continue
        retries = step.on_fail if isinstance(step.on_fail, int) else 0
        yield PlannedStep(name, step.line, step.action, args,
                          step.on_fail if isinstance(step.on_fail, str) else on_fail, retries, step.on_fail == "continue", teardown,
                          {k: str(v) for k, v in values.items()}, within)


def _filled(value: Any, values: Mapping[str, Word]) -> Any:
    """The same with `$name` replaced, which stands for a whole value and never for a part of one."""
    if isinstance(value, Table):
        return Table(((key, _filled(entry, values)) for key, entry in value.items()), value.line)
    if isinstance(value, Items):
        return Items((_filled(entry, values) for entry in value), value.line)
    if (whole := _REFERENCE.fullmatch(value.strip())) is not None:
        if whole[1] not in values:
            raise Wrong(value, f"{value}: no sweep around this step has {whole[1]!r}"
                               f"{nearest(whole[1], values) if values else ''}")
        return Word(values[whole[1]], value.line)
    if any(name in values for name in _REFERENCE.findall(value)):
        raise Wrong(value, f"{value!r}: a value of a sweep can only stand alone, not inside a text")
    return value
