"""The file: what it says, and every mistake with its line."""
from __future__ import annotations

import pytest

from metrideck.runner.actions import ACTIONS
from metrideck.runner.fields import PlanError, Wrong, quantity, read_tree
from metrideck.runner.plan import ACTIONS as NAMES
from metrideck.runner.plan import Sweep, load_plan, parse_plan

from .conftest import BUCK, changed, line_of, plan


def problems(text: str) -> list[tuple[int | None, str]]:
    with pytest.raises(PlanError) as error:
        parse_plan(text)
    return [(p.line, p.text) for p in error.value.problems]


def test_a_plan_is_read():
    found = parse_plan(BUCK, source="buck.yaml")
    assert found.name == "5 V buck board" and list(found.roles) == ["rail", "sink", "scope", "dmm", "fixture"]
    rail = found.roles["rail"]
    assert (rail.kind, rail.channel, rail.max_volts, rail.max_amps, rail.max_watts) == ("supply", "CH1", 13.0, 1.5, None)
    assert [(g.read, g.trip, g.every_s, g.readings) for g in found.guards] == [
        ("fixture.t_board", "THERMAL_TRIP", 0.5, 2), ("fixture.lid", "INTERLOCK_OPEN", 0.5, 2)]
    sweep = found.steps[3]
    assert isinstance(sweep, Sweep) and sweep.values == {"i_out": ("0.1", "500m", "1.0")} and sweep.on_fail == "continue"
    assert [s.line for s in found.steps] == [line_of(f"- id: {name}", BUCK) for name in (
        "power", "relay", "warm_up", "load_regulation")]


def test_every_action_has_its_class():
    assert tuple(ACTIONS) == NAMES


def test_the_file_of_a_windows_editor(tmp_path):
    path = tmp_path / "buck.yaml"
    path.write_bytes(b"\xef\xbb\xbf" + BUCK.replace("\n", "\r\n").encode())
    assert load_plan(path).sha256 == parse_plan(BUCK).sha256
    path.write_bytes(BUCK.encode("utf-16"))
    with pytest.raises(PlanError, match="UTF-8"):
        load_plan(path)


def test_values_stay_as_they_are_written():
    """YAML would make true, 8, 90 and 0.5 of these."""
    tree = read_tree("{on: on, a: 010, b: 1:30, c: 0.50}")
    assert tree == {"on": "on", "a": "010", "b": "1:30", "c": "0.50"}


@pytest.mark.parametrize("text, number, unit", [
    ("4.9", 4.9, None), ("500u", 5e-4, None), ("1k", 1000, None), ("50 mV", 0.05, "V"), ("50mV", 0.05, "V"), ("-1e-3", -0.001, None),
    ("2 MHz", 2e6, "Hz"), ("70m", 0.07, None), ("5 %", 5, "%"), ("010", 10, None), ("80 degC", 80, "°C")])
def test_numbers(text, number, unit):
    assert quantity(read_tree(text), "x") == (number, unit)


@pytest.mark.parametrize("text", ["five", "5 volt-ish", "0x10", "1_000", "nan", ".inf", "1e999", "1,5", "5 m", "--5", "5 5"])
def test_what_is_no_number(text):
    with pytest.raises(Wrong, match="not a number"):
        quantity(read_tree(text), "x")


@pytest.mark.parametrize("old, new, at, words", [
    ("metrideck_plan: 1", "metrideck_plan: 2", "metrideck_plan", "version 1, not '2'"),
    ("name: 5 V buck board\n", "", "metrideck_plan", "needs 'name'"),
    ("teardown:", "tear_down:", "tear_down", "did you mean 'teardown'"),
    ("{is: scope}", "{is: skope}", "scope:", "must be one of supply"),
    ("{is: scope}", "{channel: 1}", "scope:", "needs 'is'"),
    ("max_volts: 13", "max_volt: 13", "rail:", "did you mean 'max_volts'"),
    ("max_volts: 13", "max_volts: 13 A", "rail:", "is in V, not A"),
    ("max_volts: 13", "max_volts: 0", "rail:", "more than 0 V"),
    ("{is: load, max_amps: 1.2}", "{is: load}", "sink:", "needs at least one of max_volts, max_amps, max_watts"),
    (", uses: [dut_power, fan, t_board, lid, move]", "", "fixture:", "needs 'uses'"),
    ("uses: [dut_power, fan,", "uses: [dut_power, dut_power,", "fixture:", "there twice"),
    ("max: 80, trip", "trip", "- {read: fixture.t_board", "needs a limit"),
    (", trip: THERMAL_TRIP", "", "- {read: fixture.t_board", "needs 'trip'"),
    ("max: 80, trip", "max: 80, min: 90, trip", "- {read: fixture.t_board", "min 90 is above max 80"),
    ("must_be: closed", "must_be: closed, max: 1", "- {read: fixture.lid", "not both"),
    ("trip: THERMAL_TRIP", "trip: THERMAL_TRIP, every_s: 0", "- {read: fixture.t_board", "at least 0.1 s"),
    ("trip: THERMAL_TRIP", "trip: THERMAL_TRIP, readings: 1.5", "- {read: fixture.t_board", "whole number"),
    ("set_io:", "set_oi:", "set_oi:", "did you mean 'set_io'"),
    ("set_io:", "python_hook:", "python_hook:", "unknown action"),
    ("id: relay", "id: power", "- id: power\n    set_io", "given twice (first in line 13)"),
    ("id: relay", "id: re.lay", "id: re.lay", "is not a name"),
    ("id: relay", "id: teardown", "id: teardown", "not free"),
    ("  - id: relay\n", "  - id: relay\n    wait: {seconds: 1}\n", "- id: relay", "exactly one action, not wait and set_io"),
    ("on_fail: continue", "on_fail: ignore", "on_fail:", "must be stop, continue or"),
    ("on_fail: continue", "on_fail: {retry: 2}", "on_fail:", "a sweep is not repeated"),
    ("sweep: {i_out: [0.1, 500m, 1.0]}", "sweep: {i_out: []}", "sweep:", "empty"),
    ("sweep: {i_out: [0.1, 500m, 1.0]}", "sweep: {i_out: [0.1, 0.1]}", "sweep:", "twice"),
    ("sweep: {i_out: [0.1, 500m, 1.0]}", "sweep: {i_out: ['a,b']}", "sweep:", "cannot be a value"),
    ("  - set_load: {role: sink, on: false}", "  - sweep: {a: [1]}\n    steps: []", "- sweep: {a", "no sweeps"),
    ("dut_power: on}", "dut_power: on}\n    on_fail: stop\n    steps: []", "steps: []", "only a sweep"),
    ("role: rail, volts: 12", "role: rail, volts: 12, volts: 24", "set_output: {role: rail, volts", "given twice"),
    ("name: 5 V", "name: &a 5 V", "name:", ""),
    ("{is: scope}", "*a", "scope:", "cannot refer to another part"),
    ("{is: scope}", "!!python/name:os.system x", "scope:", "no YAML tags"),
    ("{is: scope}", "{is: scope", "", "not valid YAML"),
])
def test_a_mistake_and_its_line(old, new, at, words):
    text = changed(old, new)
    if not words:
        assert parse_plan(text).name == "5 V buck board"
        return
    found = problems(text)
    assert len(found) == 1 and words in found[0][1], found
    if at:
        assert found[0][0] == line_of(at, text)


def test_all_mistakes_are_said_at_once_in_the_order_of_the_file():
    text = changed("set_io:", "set_oi:", changed("{is: scope}", "{is: skope}", changed("trip: THERMAL_TRIP", "trp: X")))
    assert [line for line, _ in problems(text)] == [line_of(at, text) for at in ("scope:", "- {read: fixture.t_board", "set_oi")]
    with pytest.raises(PlanError, match=r"(?m)^buck.yaml:6: scope: is must be"):
        parse_plan(text, source="buck.yaml")


@pytest.mark.parametrize("text", ["", "# nothing\n", "just a text", "- a\n- b\n", "a: 1\n---\nb: 2\n", "[" * 5000, "a: \x00",
                                  "{[a]: b}", "metrideck_plan: 1", "metrideck_plan: [1]"])
def test_a_file_that_is_no_plan(text):
    assert problems(text)


@pytest.mark.parametrize("steps", ["- wait", "- [wait]", "- {}", "- id: a", "- wait: 5", "- wait: [5]", "- wait:"])
def test_a_step_that_is_none(steps):
    text = plan(steps)
    assert all(line == 6 for line, _ in problems(text)) if steps not in ("- wait: 5",) else problems(text)[0][0] == 6
