"""One plan for a 5 V buck board, on simulators, and helpers that change it."""
from __future__ import annotations

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.runner.check import check_plan
from metrideck.runner.fields import PlanError
from metrideck.runner.plan import parse_plan
from tests.auxio.rig import TEXT as BOARD

BUCK = """\
metrideck_plan: 1
name: 5 V buck board
roles:
  rail:    {is: supply, channel: CH1, max_volts: 13, max_amps: 1.5}
  sink:    {is: load, max_amps: 1.2}
  scope:   {is: scope}
  dmm:     {is: meter}
  fixture: {is: io, uses: [dut_power, fan, t_board, lid, move]}
guards:
  - {read: fixture.t_board, max: 80, trip: THERMAL_TRIP}
  - {read: fixture.lid, must_be: closed, trip: INTERLOCK_OPEN}
steps:
  - id: power
    set_output: {role: rail, volts: 12, amps: 1.0, on: true}
  - id: relay
    set_io: {role: fixture, dut_power: on}
  - id: warm_up
    wait_until: {read: dmm.primary, min: 4.9, timeout_s: 5}
  - id: load_regulation
    sweep: {i_out: [0.1, 500m, 1.0]}
    steps:
      - set_load: {role: sink, mode: CC, level: $i_out, on: true}
      - wait: {seconds: 0.5}
      - id: vout
        measure: {read: dmm.primary, min: 4.90, max: 5.10}
      - id: ripple
        capture: {role: scope, channels: [1], check: {ch1.vpp: {max: 50 mV}}}
    on_fail: continue
teardown:
  - set_load: {role: sink, on: false}
  - set_output: {role: rail, on: false}
"""


@pytest.fixture(autouse=True)
def board(tmp_path, monkeypatch):
    """The description file of the board, in a profile folder of the test's own."""
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "fixture.yaml").write_text(BOARD, "utf-8")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(folder))
    REGISTRY.reload()
    yield folder
    monkeypatch.delenv("METRIDECK_PROFILES_DIR")
    REGISTRY.reload()


def check(text: str, **binding: str):
    """On simulators."""
    return check_plan(parse_plan(text, source="buck.yaml"), {"fixture": "bench-fixture", **binding}, fake=True)


def refused(text: str, **binding: str) -> list[tuple[int | None, str]]:
    with pytest.raises(PlanError) as error:
        check(text, **binding)
    return [(p.line, p.text) for p in error.value.problems]


def changed(old: str, new: str, text: str = BUCK) -> str:
    assert text.count(old) == 1, f"{old!r} is {text.count(old)} times in the plan"
    return text.replace(old, new)


def line_of(piece: str, text: str) -> int:
    return text[:text.index(piece)].count("\n") + 1


def plan(steps: str, roles: str = "rail: {is: supply, max_volts: 13, max_amps: 1.5, max_watts: 12}", more: str = "") -> str:
    """A short plan: `steps` and `roles` a line each, without their indentation."""
    def lines(text: str) -> str:
        return "".join(f"  {line}\n" for line in text.strip("\n").splitlines())

    return f"metrideck_plan: 1\nname: x\nroles:\n{lines(roles)}steps:\n{lines(steps)}{more}"
