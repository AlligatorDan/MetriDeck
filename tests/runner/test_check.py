"""What is refused before anything is switched on: every entry of that list in the design."""
from __future__ import annotations

import json
import threading
import time

import pytest

from metrideck.drivers.loader import REGISTRY, DriverRegistration
from metrideck.instruments.models import ModelDescription
from metrideck.instruments.registry import add_instrument
from metrideck.runner.bind import load_bench
from metrideck.runner.check import check_plan
from metrideck.runner.fields import PlanError
from metrideck.runner.plan import parse_plan

from .conftest import BOARD, BUCK, changed, check, line_of, plan, refused

LOAD = "sink: {is: load, max_amps: 1.2}"
BOARD_ROLE = "fixture: {is: io, uses: [dut_power, fan, t_board, lid, move]}"
SCOPE = "scope: {is: scope}"


def one(text: str, **binding: str) -> tuple[int | None, str]:
    found = refused(text, **binding)
    assert len(found) == 1, found
    return found[0]


def test_the_plan_may_start():
    found = check(BUCK)
    assert {name: role.instrument for name, role in found.roles.items()} == {
        "rail": "kiprim-dc310s", "sink": "owon-oel3015", "scope": "dso2d15", "dmm": "owon-xdm1041", "fixture": "bench-fixture"}
    assert len(found.steps) == 15 and found.simulated and found.checks_anything
    json.dumps(found.to_json())


def test_nothing_is_opened(monkeypatch):
    for name in ("open_driver", "open_link"):
        monkeypatch.setattr(type(REGISTRY), name, lambda *_a, **_k: pytest.fail("an instrument was opened"))
    before = set(threading.enumerate())
    check(BUCK)
    assert set(threading.enumerate()) <= before             # (one of another test may end meanwhile)


@pytest.mark.parametrize("old, new, at, words", [
    # roles, readings, units
    ("set_output: {role: rail, volts", "set_output: {role: rial, volts", "set_output: {role: rial", "did you mean 'rail'"),
    ("set_output: {role: rail, volts", "set_output: {role: sink, volts", "set_output: {role: sink", "the role sink is load; this needs one that is supply"),
    ("read: dmm.primary, min: 4.9, timeout", "read: dmm.main, min: 4.9, timeout", "wait_until", "no reading 'main' (there is: primary, vdc"),
    ("read: dmm.primary, min: 4.9, timeout", "read: dmm, min: 4.9, timeout", "wait_until", "written ROLE.READING"),
    ("read: dmm.primary, min: 4.9, timeout", "read: rail.CH1.voltage, min: 4.9 A, timeout", "wait_until", "is in V, not A"),
    ("read: dmm.primary, min: 4.9, timeout", "read: rail.CH2.voltage, min: 4.9, timeout", "wait_until", "no reading 'CH2.voltage'"),
    ("min: 4.9, timeout_s: 5", "min: 4.9", "wait_until", "needs 'timeout_s'"),
    ("min: 4.9, timeout_s: 5", "timeout_s: 5", "wait_until", "needs min, max or must_be"),
    ("min: 4.9, timeout_s: 5", "min: 4.9, timeout_s: 5, on_timeout: pass", "wait_until", "must be one of error, fail"),
    ("read: fixture.t_board, max: 80", "read: fixture.t_board, max: 80 V", "- {read: fixture.t", "in degC, not V"),
    ("read: fixture.lid, must_be: closed", "read: fixture.lid, max: 1", "- {read: fixture.lid", "needs must_be"),
    ("must_be: closed", "must_be: shut", "- {read: fixture.lid", "never 'shut'"),
    ("read: fixture.t_board, max: 80", "read: fixture.t_board, must_be: hot", "- {read: fixture.t", "needs min or max"),
    ("read: fixture.t_board, max: 80", "read: scope.ch1.vpp, max: 80", "- {read: scope", "is scope; this needs one that is io or"),
    # the board's file
    ("dut_power: on}", "dut_power: maybe}", "set_io", "takes one of off, on, not 'maybe'"),
    ("dut_power: on}", "fan: 120}", "set_io", "a number from 0 to 100 %"),
    ("dut_power: on}", "fan: 5 V}", "set_io", "fan is in %, not V"),
    ("dut_power: on}", "lid: open}", "set_io", "lid of fixture is an input"),
    ("dut_power: on}", "dut_powr: on}", "set_io", "did you mean 'dut_power'"),
    ("dut_power, fan, t_board", "dut_power, fna, t_board", "fixture:", "did you mean 'fan'"),
    ("dut_power, fan, t_board", "fan, t_board", "set_io", "not among the outputs in the uses of fixture (line 8)"),
    ("lid, move]", "move]", "- {read: fixture.lid", "not in the uses of fixture"),
    # ceilings and what the instrument can do
    ("volts: 12,", "volts: 13.1,", "set_output: {role: rail, volts", "13.1 V is above the ceiling of rail (13 V, line 4)"),
    ("volts: 12,", "volts: -12,", "set_output: {role: rail, volts", "at least 0 V"),
    ("amps: 1.0, on", "amps: 2, on", "set_output: {role: rail, volts", "2 A is above the ceiling"),
    ("amps: 1.0, on", "on", "set_output: {role: rail, volts", "without the plan having set its amps"),
    ("1.0]}", "1.3]}", "set_load: {role: sink, mode", "1.3 A is above the ceiling of sink (1.2 A"),
    ("mode: CC, level: $i_out", "level: $i_out", "set_load: {role: sink, l", "needs a mode"),
    ("mode: CC, level: $i_out", "mode: CV, level: $i_out", "set_load: {role: sink, m", "CV needs max_volts"),
    ("mode: CC, level: $i_out", "mode: CR, level: $i_out", "sink:", "CR needs max_volts"),
    ("mode: CC, level: $i_out", "mode: CC", "set_load: {role: sink, m", "a new mode needs its level"),
    # captures
    ("channels: [1]", "channels: [3]", "capture", "has no channel '3'"),
    ("channels: [1]", "channels: [1, ch1]", "capture", "there twice"),
    ("channels: [1]", "channels: [2]", "capture", "channel 1 is not captured"),
    ("ch1.vpp:", "ch1.vp:", "capture", "did you mean 'vpp'"),
    ("max: 50 mV", "max: 50 ms", "capture", "is in V, not s"),
    # the teardown makes safe
    ("role: rail, on: false", "role: rail, on: true", "set_output: {role: rail, on", "only switches off"),
    ("role: rail, on: false", "role: rail, volts: 0", "set_output: {role: rail, volts: 0", "only switches off"),
    ("set_output: {role: rail, on: false}", "measure: {read: dmm.primary}", "measure: {read: dmm.primary}", "no place in a teardown"),
    # on_fail
    ("dut_power: on}", "dut_power: on}\n    on_fail: continue", "- id: relay", "continue is for a step with limits"),
    ("dut_power: on}", "dut_power: on}\n    on_fail: {retry: 1}", "- id: relay", "never repeated by itself"),
    ("timeout_s: 5}", "timeout_s: 5, on_timeout: fail}\n    on_fail: {retry: 1}", "- id: warm_up", "never repeated by itself"),
])
def test_a_mistake_and_its_line(old, new, at, words):
    text = changed(old, new)
    found = refused(text)
    assert len({line for line, _ in found}) == 1 and all(words in t for _, t in found), found
    assert found[0][0] == line_of(at, text)


def test_a_mistake_has_no_followers():
    """The ON without its volts, and what is computed from the reading: nobody has to read about these."""
    text = plan("""
- set_output: {role: rail, volts: 12x, amps: 1}
- set_output: {role: rail, on: true}
- {id: v, measure: {read: rail.CH1.voltag}}
- compute: {ratio: [v, v]}
""")
    assert [line for line, _ in refused(text)] == [6, 8]


def test_mistakes_in_steps_are_said_although_a_role_has_no_instrument():
    text = changed("timeout_s: 5", "timeout: 5", changed("dmm:     {is: meter}", "dmm:     {is: lcr}"))
    assert len(refused(text, dmm="kiprim-dc310s")) == 2


# ---- supplies and loads ----------------------------------------------------------------------------------------
def test_watts_are_what_both_settings_come_to():
    assert "13 W, more than the max_watts of rail (12 W)" in one(plan("""
- set_output: {role: rail, volts: 13}
- set_output: {role: rail, amps: 1, on: true}
"""))[1]


def test_the_limit_of_the_instrument_counts_too():
    roles = "rail: {is: supply, max_volts: 100, channel: ch1}\nsink: {is: load, max_amps: 100}"
    found = refused(plan("- set_output: {role: rail, volts: 31, amps: 1}\n- set_load: {role: sink, mode: CC, level: 16}", roles))
    assert ["can do (30 V)" in found[0][1], "can do (15 A)" in found[1][1]] == [True, True]


@pytest.mark.parametrize("ohms, fine", [("10", True), ("9.9", False), ("0", False), ("8k", False)])
def test_a_resistance_is_limited_by_what_it_takes_at_the_highest_voltage(ohms, fine):
    text = plan(f"- set_load: {{role: sink, mode: CR, level: {ohms}, on: on}}", "sink: {is: load, max_volts: 12, max_amps: 1.2}")
    assert check(text) if fine else one(text)


def test_an_ON_uses_what_was_set_before():
    assert check(plan("- set_output: {role: rail, volts: 5, amps: 1}\n- set_output: {role: rail, on: yes}"))


def test_two_roles_on_one_output():
    roles = "a: {is: supply, max_volts: 5, channel: CH1}\nb: {is: supply, max_volts: 5, channel: CH%d}"
    steps = "- set_output: {role: a, on: off}"
    assert "both CH1 of siglent-spd3303x" in one(plan(steps, roles % 1), a="siglent-spd3303x", b="siglent-spd3303x")[1]
    assert check(plan(steps, roles % 2), a="siglent-spd3303x", b="siglent-spd3303x")


def test_two_roles_on_one_board_share_what_neither_switches():
    roles = "a: {is: io, uses: [fan, lid]}\nb: {is: io, uses: [%s, lid]}"
    steps = "- set_io: {role: a, fan: 10}"
    assert "both fan of" in one(plan(steps, roles % "fan"), a="bench-fixture", b="bench-fixture")[1]
    assert check(plan(steps, roles % "dut_power"), a="bench-fixture", b="bench-fixture")


def test_a_supply_with_several_channels_needs_one_named():
    text = plan("- set_output: {role: rail, on: off}")
    assert "which channel" in one(text, rail="siglent-spd3303x")[1]
    third = changed("{is: supply,", "{is: supply, channel: CH3,", text)
    assert "no channel 'CH3' that can be set" in one(third, rail="siglent-spd3303x")[1]
    assert check(changed("CH3", "CH2", third)).roles["rail"].instrument == "siglent-spd3303x", "the first one that has it"


def test_a_supply_from_a_plugin_is_refused():
    """K18: it would have no controller, no Safe State, and nobody to switch it off when the program fails."""
    model = ModelDescription(id="plug-psu", display_name="Plugin PSU", connection="serial", channels=("CH1",),
                             captures=frozenset(), readings=("CH1.voltage",), actions=frozenset({"psu"}), has_generator=False,
                             decodable_setup=False, addable=True, capabilities=frozenset({"power_stimulus", "scalar_meter"}))
    REGISTRY.register(DriverRegistration(model=model, open_driver=lambda *_a, **_k: None, source="entry_point:plug"))
    try:
        line, text = one(plan("- set_output: {role: rail, on: off}"), rail="plug-psu")
        assert line == 4 and "plugin" in text and "K18" in text
        assert "is not a meter" in one(plan("- measure: {read: rail.CH1.voltage}", "rail: {is: meter}"), rail="plug-psu")[1]
    finally:
        REGISTRY.unregister("plug-psu")


# ---- the generator, scopes, the LCR meter ----------------------------------------------------------------------
@pytest.mark.parametrize("args, words", [
    ("shape: sine, freq: 1k, amplitude: 2, on: on", ""), ("on: on", "has not set shape and freq and amplitude"),
    ("shape: sine, freq: 1k, amplitude: 20", "at most 7 V"), ("shape: sin, freq: 1k, amplitude: 2", "must be one of sine"),
    ("shape: sine, freq: 1 kV, amplitude: 2", "is in Hz, not V"), ("on: off", "")])
def test_the_generator(args, words):
    text = plan(f"- set_generator: {{role: gen, {args}}}", "gen: {is: generator}")
    assert words in one(text)[1] if words else check(text)


@pytest.mark.parametrize("settings, words", [
    ("ch1: {scale: 2, coupling: dc, probe: 10, enabled: on, offset: -1}, timebase: {scale: 500u}, "
     "trigger: {source: ch1, level: 2.5, slope: rise, sweep: normal}", ""),
    ("ch1: {scale: 3}", "1-2-5 step"), ("ch1: {scale: 500, probe: 1}", "1-2-5 step"), ("ch1: {probe: 7}", "one of 1, 10"),
    ("ch3: {scale: 1}", "no channel 'ch3'"), ("timebase: {scale: 3m}", "1-2-5 step"), ("timebase: 5m", "expected `key: value`"),
    ("trigger: {source: ch4}", "no channel 'ch4'"), ("trigger: {slope: up}", "one of rise"), ("ch1: {}", "no settings"),
    ("chan1: {scale: 1}", "did you mean 'ch1'")])
def test_scope_settings(settings, words):
    text = plan(f"- set_scope: {{role: scope, {settings}}}", SCOPE)
    assert words in one(text)[1] if words else check(text)


def test_a_fluke_is_not_set_up_but_captures_with_its_own_names():
    roles = "scope: {is: scope}"
    assert "cannot set up a Fluke 123" in one(plan("- set_scope: {role: scope, ch1: {scale: 1}}", roles), scope="fluke123")[1]
    assert check(plan("- capture: {role: scope, channels: [A], check: {A.vpp: {max: 1}}}", roles), scope="fluke123")


@pytest.mark.parametrize("kind, model", [
    ("meter", "dso2d15"), ("meter", "owon-oel3015"), ("meter", "openlcr"), ("scope", "owon-xdm1041"), ("lcr", "owon-xdm1041"),
    ("generator", "fluke123"), ("supply, max_volts: 1", "owon-oel3015"), ("load, max_amps: 1", "kiprim-dc310s"),
    ("supply, max_volts: 1", "bench-fixture"), ("io, uses: [a]", "kiprim-dc310s")])
def test_the_wrong_kind_of_instrument(kind, model):
    line, text = one(plan("- wait: {seconds: 1}", f"x: {{is: {kind}}}"), x=model)
    assert line == 4 and f"x: {model} (" in text and "is not a" in text


def test_a_guard_on_a_fluke_that_captures():
    roles = "scope: {is: scope}\ndmm: {is: meter}"
    guards = "guards:\n  - {read: dmm.A.main, max: 5, trip: HIGH}\n"
    capture = plan("- capture: {role: scope, channels: [1]}", roles, guards)
    assert "also takes captures" in one(capture, scope="fluke123", dmm="fluke123")[1]
    assert check(capture, dmm="fluke123")


@pytest.mark.parametrize("args, words", [
    ("", ""), (", freqs: [100, 1K, 100k], func: c, level: 0.3, speed: fast, bias: off", ""), (", freqs: [1.5k]", "invalid OpenLCR"),
    (", freqs: [AUTO]", "not AUTO"), (", level: 5", "unsupported AC level"), (", func: Y", "must be one of AUTO")])
def test_an_lcr_sweep(args, words):
    text = plan(f"- lcr_sweep: {{role: lcr{args}}}", "lcr: {is: lcr}")
    assert words in one(text)[1] if words else check(text)


@pytest.mark.parametrize("args, words", [
    ("action: move, steps: 100", ""), ("action: move", "needs steps"), ("action: move, steps: 9000", "from -5000 to 5000"),
    ("action: move, steps: 1, speed: 2", "has no 'speed'"), ("action: moov, steps: 1", "did you mean 'move'")])
def test_an_action_of_a_board(args, words):
    text = plan(f"- run_io: {{role: fixture, {args}}}", BOARD_ROLE)
    assert words in one(text)[1] if words else check(text)


def test_a_number_for_a_board_in_the_unit_of_its_file(board):
    (board / "fixture.yaml").write_text(BOARD.replace('unit: "%"', "unit: mV"), "utf-8")
    REGISTRY.reload()
    step = check(plan("- set_io: {role: fixture, fan: 0.05 V}", BOARD_ROLE)).steps[0]
    assert step.action.values(check(BUCK).roles["fixture"]) == {"fan": 50.0}


# ---- results of earlier steps ----------------------------------------------------------------------------------
STEPS = """
- {id: v_in, measure: {read: rail.CH1.voltage}}
- {id: lid, measure: {read: fixture.lid}}
- id: s
  sweep: {i: [1, 2]}
  steps:
    - {id: v, measure: {read: rail.CH1.voltage}}
    - {id: a, measure: {read: rail.CH1.current}}
    - {id: p, compute: {product: [v, a]}}
    - {id: gain, compute: {ratio: [v, v_in], min: 0.9}}
    - {id: shot, capture: {role: scope, channels: [1], check: {CH1.vpp: {}}}}
    - {id: q, compute: {product: [shot.ch1.vpp, a]}}
- {id: d, compute: {difference: ["s[i=1].v", "s[i=2].v"], max: 50m}}
"""


def test_results_of_the_same_round_and_of_others():
    roles = "\n".join(("rail: {is: supply, max_volts: 5}", BOARD_ROLE, SCOPE))
    assert check(plan(STEPS, roles))
    for wrong, words in (("[v, a]", ""), ("[v, lid]", "not a number that has been measured"), ("[v, gain]", "before this step"),
                         ("[v, w]", "there is no result 'w'"), ("[v]", "two results"), ("[v, d]", "before this step")):
        text = plan(changed("[v, a]", wrong, STEPS), roles)
        assert check(text) if not words else words in refused(text)[0][1]


def test_a_limit_of_a_compute_has_no_unit():
    assert "plain numbers" in one(plan("- {id: v, measure: {read: rail.CH1.voltage}}\n- compute: {ratio: [v, v], min: 1 V}"))[1]


# ---- people ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("args, words", [("do: Connect the probe", ""), ("ask: 'Is the LED green?'", ""), ("ask: Green?", "has to be in quotes"), ("text: x", "has no 'text'"),
                                         ("do: x, ask: y", "either do"), ("do: ''", "has no value")])
def test_an_operator_step(args, words):
    text = plan(f"- operator: {{{args}}}")
    assert words in one(text)[1] if words else check(text)


def test_an_operator_step_when_nobody_can_answer(tmp_path):
    parsed = parse_plan(plan("- operator: {do: x}", "dmm: {is: meter}"))
    add_instrument("owon-xdm1041", "COM7", id="dmm")
    assert check_plan(parsed).roles["dmm"].config.port == "COM7"
    with pytest.raises(PlanError, match="nobody can answer"):
        check_plan(parsed, can_answer=False)
    assert check_plan(parsed, can_answer=False, fake=True), "simulated people always answer"


# ---- which instrument ------------------------------------------------------------------------------------------
def test_roles_and_the_instrument_list():
    add_instrument("owon-xdm1041", "COM7", id="dmm")
    add_instrument("owon-oel3015", "COM8", id="oel")
    parsed = parse_plan(plan("- measure: {read: dmm.primary}", "dmm: {is: meter}\nsink: {is: load, max_amps: 1}"))
    assert {n: r.instrument for n, r in check_plan(parsed, {"sink": "oel"}).roles.items()} == {"dmm": "dmm", "sink": "oel"}
    for binding, words in (({}, "no instrument is called 'sink'.*--bind sink=ID"), ({"sink": "dmm"}, "is not a load"),
                           ({"sink": "owon-oel3015"}, "no instrument is called 'owon-oel3015'")):
        with pytest.raises(PlanError, match=words):
            check_plan(parsed, binding)


def test_a_simulated_board_has_to_be_named():
    parsed = parse_plan(BUCK)
    with pytest.raises(PlanError, match="which board"):
        check_plan(parsed, fake=True)
    with pytest.raises(PlanError, match="dso2d15 .Hantek DSO2D15. is not an I/O board"):
        check_plan(parsed, {"fixture": "dso2d15"}, fake=True)


def test_a_bench_file(tmp_path):
    path = tmp_path / "bench.yaml"
    path.write_text("metrideck_bench: 1\nbind:\n  rail: kiprim\n  dmm: my-dmm\n", "utf-8")
    assert load_bench(path) == {"rail": "kiprim", "dmm": "my-dmm"}
    for text, words in (("bind: {}\n", "metrideck_bench"), ("metrideck_bench: 1\nbind: {a: }\n", "bench.yaml:2: bind: a"),
                        ("metrideck_bench: 1\nbind: {a: b, a: c}\n", "given twice"), ("metrideck_bench: 1\nbnd: {}\n", "bnd")):
        path.write_text(text, "utf-8")
        with pytest.raises(PlanError, match=words):
            load_bench(path)


def test_a_plan_of_ten_thousand_steps_is_checked_quickly():
    many = ", ".join(map(str, range(5000)))
    text = plan(f"- id: s\n  sweep: {{a: [{many}]}}\n  steps:\n    - {{id: v, measure: {{read: rail.CH1.voltage}}}}\n"
                "    - {compute: {ratio: [v, v], min: 1}, on_fail: continue}")
    start = time.process_time()
    assert len(check(text).steps) == 10_000
    assert time.process_time() - start < 20
    assert len(refused(changed("rail.CH1.voltage", "rail.CH1.volts", text))) == 1
