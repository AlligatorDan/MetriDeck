"""Sweeps, written out."""
from __future__ import annotations

import pytest

from metrideck.runner.expand import expand
from metrideck.runner.fields import PlanError
from metrideck.runner.plan import parse_plan

from .conftest import BUCK, plan


def names(text: str) -> list[str]:
    return [step.name for step in expand(parse_plan(text))[0]]


def test_the_steps_of_a_sweep():
    steps, teardown = expand(parse_plan(BUCK))
    assert [s.name for s in steps[:8]] == ["power", "relay", "warm_up"] + [
        f"load_regulation[i_out=0.1].{s}" for s in ("#1", "#2", "vout", "ripple")] + ["load_regulation[i_out=500m].#1"]
    assert len(steps) == 15 and [s.name for s in teardown] == ["teardown.#1", "teardown.#2"]
    assert [s.args["level"] for s in steps if s.action == "set_load"] == ["0.1", "500m", "1.0"]
    assert steps[7].values == {"i_out": "500m"} and steps[7].within == ("load_regulation[i_out=500m]",)
    assert [s.on_fail for s in steps[2:5]] == ["stop", "continue", "continue"], "what the sweep says holds for its steps"


def test_every_combination_the_first_list_slowest():
    text = plan("""
- id: s
  sweep: {a: [1, 2], b: [x, y]}
  steps:
    - sweep: {c: [7, 8]}
      steps:
        - {id: t, operator: {do: $b}}
""")
    found = names(text)
    assert found[:4] == ["s[a=1,b=x].#1[c=7].t", "s[a=1,b=x].#1[c=8].t", "s[a=1,b=y].#1[c=7].t", "s[a=1,b=y].#1[c=8].t"]
    assert len(found) == 8 == len(set(found))


def test_a_step_says_itself_what_happens_if_it_fails():
    text = plan("""
- sweep: {a: [1]}
  on_fail: continue
  steps:
    - {measure: {read: rail.CH1.voltage, min: 1}, on_fail: stop}
    - {measure: {read: rail.CH1.voltage, min: 1}, on_fail: {retry: 3}}
""")
    assert [(s.on_fail, s.retries) for s in expand(parse_plan(text))[0]] == [("stop", 0), ("continue", 3)]


@pytest.mark.parametrize("step, words", [
    ("{wait: {seconds: $b}}", "no sweep around this step has 'b'"),
    ("{operator: {do: 'Set it to $a volts'}}", "only stand alone"),
])
def test_a_value_that_cannot_be_filled_in(step, words):
    with pytest.raises(PlanError, match=words) as error:
        names(plan(f"- sweep: {{a: [1, 2]}}\n  steps:\n    - {step}"))
    assert [p.line for p in error.value.problems] == [8], "once, not for every value"


def test_a_dollar_that_is_none_of_ours():
    assert names(plan("- operator: {do: 'Pay $5 for the $cable now'}")) == ["#1"]


def test_a_name_is_used_once():
    with pytest.raises(PlanError, match="already the name of a sweep"):
        parse_plan(plan("- sweep: {a: [1]}\n  steps:\n    - sweep: {a: [1]}\n      steps:\n        - wait: {seconds: 1}"))


def test_too_many_steps_are_refused_before_they_are_written_out():
    many = ", ".join(map(str, range(1000)))
    text = plan(f"- sweep: {{a: [{many}], b: [{many}], c: [{many}]}}\n  steps:\n    - wait: {{seconds: 1}}")
    with pytest.raises(PlanError, match="1,000,000,000 steps"):
        names(text)
    ten = ", ".join(map(str, range(100)))
    assert len(names(plan(f"- sweep: {{a: [{ten}], b: [{ten}]}}\n  steps:\n    - wait: {{seconds: 1}}"))) == 10_000
