"""Every example and every table of the guide on test plans, against the code: what it shows works, and nothing is missing."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from metrideck.records.run_record import EXIT_CODES
from metrideck.runner import faults
from metrideck.runner.actions import ACTIONS
from metrideck.runner.bind import load_bench
from metrideck.runner.plan import KINDS

from .conftest import check

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "guides" / "test-plans.md"
TEXT = GUIDE.read_text("utf-8")
BLOCKS = re.findall(r"```yaml\n(.*?)```", TEXT, re.S)
ROLES = """\
roles:
  rail:    {is: supply, max_volts: 13, max_amps: 1.5}
  sink:    {is: load, max_amps: 1.2}
  gen:     {is: generator}
  scope:   {is: scope}
  dmm:     {is: meter}
  lcr:     {is: lcr}
  fixture: {is: io, uses: [dut_power, fan, t_board, lid, move]}
"""
BEFORE = """\
steps:
  - set_output: {role: rail, volts: 5, amps: 1}
  - {id: p_in, measure: {read: rail.CH1.voltage}}
  - {id: p_out, measure: {read: dmm.vdc}}
  - {id: soak, wait: {seconds: 1}}
  - {id: vout, measure: {read: dmm.vdc}}
"""


def section(title: str) -> str:
    return re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", TEXT, re.S | re.M)[1]


def table(title: str) -> list[list[str]]:
    rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]] for line in section(title).splitlines() if line.startswith("|")]
    return [row for row in rows[2:] if not set(row[0]) <= set("- ")]


def codes(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def a_plan(steps: str = "", more: str = ""):
    return check(f"metrideck_plan: 1\nname: x\n{ROLES}{more}{BEFORE}{steps}")


STEPS = [(codes(row[0])[0], example) for row in table("Steps") for example in codes(row[1]) if example.startswith("{")]


def test_every_action_is_there():
    assert [codes(row[0])[0] for row in table("Steps")] == list(ACTIONS)


@pytest.mark.parametrize("action, example", STEPS, ids=[f"{action}-{n}" for n, (action, _example) in enumerate(STEPS)])
def test_the_example_of_a_step(action, example):
    a_plan(f"  - {action}: {example}\n")


def test_what_a_teardown_can_do():
    said = codes(section("Steps").partition("The **teardown**")[2])
    assert set(said) == {name for name, action in ACTIONS.items() if action.in_teardown and not name.startswith("set_") or name == "set_io"}


def test_every_kind_of_role_is_there():
    assert {codes(row[0])[0] for row in table("Roles: which instrument does what")} == set(KINDS)


def test_the_readings():
    names = []
    for row in table("Readings, values and limits"):
        for name in codes(row[1]):
            names.append(name if "." in name else f"dmm.{name}")
    assert len(names) > 10
    for name in names:
        a_plan(f"  - measure: {{read: {name}}}\n")


def test_the_whole_plan():
    (text,) = [block for block in BLOCKS if block.startswith("metrideck_plan")]
    assert len(check(text).steps) == 4


def test_the_sweep():
    (text,) = [block for block in BLOCKS if "sweep:" in block]
    checked = a_plan(text)
    assert "load_regulation[i_out=0.5].vout" in [step.name for step in checked.steps]


def test_the_guards():
    (text,) = [block for block in BLOCKS if block.startswith("guards:")]
    assert len(a_plan(more=text).guards) == 2


def test_the_bench_file(tmp_path):
    (text,) = [block for block in BLOCKS if block.startswith("metrideck_bench")]
    (tmp_path / "bench.yaml").write_text(text, "utf-8")
    assert load_bench(tmp_path / "bench.yaml") == {"rail": "kiprim", "dmm": "owon"}


def test_the_simulation_file():
    (text,) = [block for block in BLOCKS if block.startswith("metrideck_sim")]
    found = faults.parse_simulation(text, a_plan())
    assert len(found.readings) == 3 and len(found.faults) == 3


def test_every_fault_is_there():
    said = {row[0]: codes(row[1]) for row in table("A simulated board")}
    assert set(said["a supply or load"]) == set(faults._FAULTS["supply"]) == set(faults._FAULTS["load"])
    assert set(said["an I/O board"]) == set(faults._FAULTS["io"])
    assert set(said["another instrument"]) == set(faults._OTHER_FAULTS)
    assert set(said["`run`"]) == set(faults._RUN_FAULTS)


def test_every_verdict_is_there():
    said = {codes(row[0])[0]: int(row[1]) for row in table("How a run ends")}
    assert said == {verdict: code for verdict, code in EXIT_CODES.items() if verdict != "UNFINISHED"}


def test_its_links():
    anchors = {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in re.findall(r"^## (.+)$", TEXT, re.M)}
    for link in re.findall(r"\]\(([^)]+)\)", TEXT):
        file, _, anchor = link.partition("#")
        assert (GUIDE.parent / file).exists() if file else anchor in anchors, link
