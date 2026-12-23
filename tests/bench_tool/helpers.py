"""What the tests of `tools/bench_outputs.py` look at."""
from __future__ import annotations

import json


def run(tool, b, *steps) -> tuple[int, dict[str, dict]]:
    """The exit code, and the results that were saved, by step."""
    code = tool.run(b, list(steps))
    return code, {r["step"]: r for r in json.loads((b.folder / "results.json").read_text("utf-8"))}


def writes(b) -> list[str]:
    return [e.detail for e in b.sim.trace if e.kind == "recv" and "?" not in e.detail]


def switched_on(b) -> set[str]:
    """What the tool switched on (not what was pressed at the front panel)."""
    return {e.channel for e in b.sim.trace if e.kind == "physical" and e.on}


def bad(result: dict) -> list[str]:
    return [c["what"] for c in result["checks"] if c["ok"] is not True]


def after_each_step(b, do) -> None:
    """`do` runs whenever a step is over (its results are being saved)."""
    real = b.save
    b.save = lambda: (do(), real())[1]


def only_the_first(times: int, answer):
    """Yes, that many times; then `answer`."""
    left = iter([True] * times)
    return lambda: next(left, answer)
