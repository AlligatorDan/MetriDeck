"""Carrying out plans on simulators. However a run ends, what it has switched on is off, or the record says that it may not be."""
from __future__ import annotations

import time

import pytest

from metrideck.errors import DsoError
from metrideck.records.library import Library
from metrideck.records.run_record import JOURNAL, PLAN, RunRecord, read_journal
from metrideck.runner.bind import load_bench
from metrideck.runner.opened import Got, Opened
from metrideck.runner.run import Runner

from .bench import SMALL, Bench, says, statuses, states
from .conftest import BUCK, changed, check, plan

ALL_OFF = {"rail.CH1": "off", "sink": "off"}


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path / "runs")


def output(runner: Runner, role: str, channel: str):
    return runner.bench.opened[role].driver.view().output(channel)


# ---- how a run ends ------------------------------------------------------------------------------------------
def test_pass(bench):
    seen = {}

    def look(runner):
        seen.update(rail=output(runner, "rail", "CH1").state, sink=output(runner, "sink", "input").state)

    began = time.monotonic()
    record = bench.go(at={"settle": look}, uut="SN-001")
    assert (record.verdict, record.why, record.exit_code) == ("PASS", "", 0)
    assert seen == {"rail": "on", "sink": "on"} and states(record) == ALL_OFF
    assert statuses(record) == {"power": "done", "load": "done", "settle": "done", "vout": "passed", "after": "passed",
                                "teardown.load_off": "done"}
    assert 600 < record.seconds < 610 and time.monotonic() - began < 30       # the clock of simulated runs is made up
    assert record.simulated and record.uut == "SN-001" and record.folder.name.endswith("_small_SN-001")
    vout = record.step("vout").values[0]
    assert (vout.name, vout.unit, vout.min, vout.max, vout.ok) == ("dmm.vdc", "V", 3.0, 3.6, True)


def test_what_is_off_is_off_at_the_instrument_itself(bench):
    found = {}

    def heard(event):
        if event["event"] == "output" and event["state"] == "off":
            role = event["name"].partition(".")[0]
            found[role] = bench.runner.bench.opened[role].driver.status(measure=False).outputs[0].state
    bench.go(on_event=heard)
    assert found == {"rail": "off", "sink": "off"}


def test_fail_stops_there(bench):
    record = bench.go(at={"vout": says("dmm", 4.2)})
    assert record.verdict == "FAIL" and record.exit_code == 1 and "vout" in record.why and "4.2" in record.why
    assert statuses(record)["vout"] == "failed" and statuses(record)["after"] == "not_run"
    assert statuses(record)["teardown.load_off"] == "done" and states(record) == ALL_OFF


def test_fail_and_go_on(bench):
    text = changed("max: 3.6 V}", "max: 3.6 V}\n    on_fail: continue", SMALL)
    record = bench.go(text, {"vout": says("dmm", 4.2)})
    assert record.verdict == "FAIL" and statuses(record)["after"] == "passed"


def test_a_failed_step_of_a_sweep_that_goes_on(bench):
    text = plan("""
- sweep: {v: [1, 2, 3]}
  steps:
    - set_output: {role: rail, volts: $v, amps: 1, on: true}
    - id: out
      measure: {read: rail.CH1.voltage, min: 1.9, max: 2.1}
  on_fail: continue""")
    record = bench.go(text)
    assert [s.status for s in record.steps] == ["done", "failed", "done", "passed", "done", "failed"]
    assert record.verdict == "FAIL" and record.why.endswith("and 1 more")


def test_done_is_not_pass(bench):
    record = bench.go(plan("- set_output: {role: rail, volts: 5, amps: 1, on: true}\n- measure: {read: rail.CH1.voltage}"))
    assert (record.verdict, record.exit_code) == ("DONE", 0) and "nothing was checked" in record.why
    assert states(record) == {"rail.CH1": "off"}


@pytest.mark.parametrize("why", ["overload", "open: no component is connected", ""])
def test_no_value_is_never_a_pass(bench, why):
    record = bench.go(at={"vout": says("dmm", Got(None, "V", why))})
    assert record.verdict == "FAIL" and (why or "no valid number") in record.step("vout").why


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_number_that_is_none_is_no_value(bench, value):
    record = bench.go(changed("min: 3 V, max: 3.6 V", "min: 3 V", SMALL), {"vout": says("dmm", value)})
    assert record.verdict == "FAIL" and record.step("vout").values[0].value is None


def test_an_instrument_that_does_not_answer_ends_the_run(bench):
    text = changed("max: 3.6 V}", "max: 3.6 V}\n    on_fail: {retry: 3}", SMALL)
    record = bench.go(text, {"vout": says("dmm", DsoError("no answer"))})
    assert (record.verdict, record.exit_code, record.why) == ("ERROR", 2, "vout: no answer")
    assert record.step("vout").attempts == 1 and states(record) == ALL_OFF


def test_a_fault_in_the_program_ends_it_too(bench):
    record = bench.go(at={"vout": says("dmm", ZeroDivisionError("oh"))})
    assert record.verdict == "ERROR" and "ZeroDivisionError: oh" in record.why and states(record) == ALL_OFF


def test_a_reading_in_another_unit_than_the_limits(bench):
    record = bench.go(at={"vout": says("dmm", Got(3.3, "A"))})
    assert record.verdict == "ERROR" and "is in A, and its limits are in V" in record.why
    record = bench.go(at={"vout": says("dmm", Got(3300.0, "mV"))})
    assert record.verdict == "PASS" and record.step("vout").values[0].value == 3.3


# ---- repeated -------------------------------------------------------------------------------------------------
def test_retry(bench):
    text = changed("max: 3.6 V}", "max: 3.6 V}\n    on_fail: {retry: 2}", SMALL)
    record = bench.go(text, {"vout": says("dmm", 1.0, 2.0, 3.3)})
    vout = record.step("vout")
    assert record.verdict == "PASS" and vout.passed_on_retry and vout.attempts == 3 and vout.values[0].value == 3.3
    record = bench.go(text, {"vout": says("dmm", 1.0, 2.0, 2.5, 3.3)})
    assert record.verdict == "FAIL" and record.step("vout").attempts == 3 and record.step("vout").values[0].value == 2.5


@pytest.mark.parametrize("more, verdict", [("", "ERROR"), (", on_timeout: fail", "FAIL")])
def test_wait_until(bench, more, verdict):
    text = changed("measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}", f"wait_until: {{read: dmm.vdc, min: 3 V, timeout_s: 5{more}}}",
                   SMALL)
    assert bench.go(text, {"vout": says("dmm", 1.0, 2.0, 3.3)}).verdict == "PASS"
    record = bench.go(text, {"vout": says("dmm", 1.0)})
    step = record.step("vout")
    assert record.verdict == verdict and "not within 5 s" in step.why and step.seconds == pytest.approx(5)
    assert step.values[0].value == 1.0 and states(record) == ALL_OFF


# ---- stopped --------------------------------------------------------------------------------------------------
def test_stopped_by_a_person(bench):
    record = bench.go(at={"settle": Runner.stop})
    assert (record.verdict, record.exit_code, record.why) == ("ABORTED", 130, "stopped by a person")
    assert statuses(record) == {"power": "done", "load": "done", "settle": "aborted", "vout": "not_run", "after": "not_run",
                                "teardown.load_off": "done"}
    assert states(record) == ALL_OFF


def test_ctrl_c_in_a_step(bench, monkeypatch):
    def interrupted(_seconds):
        raise KeyboardInterrupt
    record = bench.go(at={"settle": lambda runner: monkeypatch.setattr(runner, "pause", interrupted)})
    assert (record.verdict, record.exit_code) == ("ABORTED", 130) and states(record) == ALL_OFF


def test_ctrl_c_while_it_switches_off_is_an_emergency_abort(bench):
    def at_the_end(runner):
        off = runner.bench.switch_off

        def interrupted():
            runner.bench.switch_off = off
            raise KeyboardInterrupt
        runner.bench.switch_off = interrupted
    record = bench.go(at={"after": at_the_end})
    assert (record.verdict, record.exit_code, record.why) == ("ABORTED", 130, "Emergency Abort. Before that: PASS")
    assert states(record) == ALL_OFF


def test_emergency_abort(bench):
    locked = []

    def abort(runner):
        runner.emergency_abort()
        runner.emergency_abort()                                # (pressed twice)
        runner._safe[0].join()
        locked.append(runner.bench.locked())
    record = bench.go(at={"settle": abort})
    assert (record.verdict, record.exit_code, record.why) == ("ABORTED", 130, "Emergency Abort")
    assert "locked after a Safe State" in locked[0]
    assert statuses(record)["teardown.load_off"] == "not_run" and states(record) == ALL_OFF


@pytest.mark.parametrize("role", ["rail", "sink"])
def test_a_safe_state_from_somewhere_else(bench, role):
    record = bench.go(at={"settle": lambda runner: runner.bench.opened[role].driver.safe_state()})
    assert (record.verdict, record.exit_code) == ("ABORTED", 2) and "has not asked for" in record.why
    assert statuses(record)["settle"] == "aborted" and statuses(record)["teardown.load_off"] == "not_run" and states(record) == ALL_OFF


def test_a_limit_missed_because_somebody_has_made_it_safe_is_no_fail(bench):
    """And a run whose last reading was good before that has not passed either."""
    def safe(runner):
        runner.bench.opened["rail"].driver.safe_state()
    record = bench.go(at={"after": safe})
    assert record.verdict == "ABORTED" and record.exit_code == 2 and record.step("after").status == "aborted"


# ---- not switched off ------------------------------------------------------------------------------------------
def test_an_output_that_does_not_go_off_makes_it_an_error(bench):
    def stuck(runner):
        def refuse(*_args, **_kw):
            raise DsoError("no answer")
        runner.bench.opened["rail"].driver.apply_output = refuse
    record = bench.go(at={"after": stuck})
    assert (record.verdict, record.exit_code) == ("ERROR", 2)
    assert record.why == "may still be on: rail.CH1 (no answer). Before that: PASS"
    assert states(record) == {"rail.CH1": "may_be_on", "sink": "off"}


def test_a_teardown_that_does_not_work_is_made_up_for(bench):
    def once(runner):
        driver = runner.bench.opened["sink"].driver
        works = driver.apply_input

        def refuse(**_kw):
            driver.apply_input = works
            raise DsoError("lost a reply")
        driver.apply_input = refuse
    record = bench.go(at={"teardown.load_off": once})
    assert record.verdict == "PASS" and states(record) == ALL_OFF and record.step("teardown.load_off").status == "error"
    assert any("teardown.load_off did not work" in note for note in record.notes)


def test_a_refused_on_was_never_on(bench):
    """Somebody turns the voltage up between the settings and the ON."""
    text = plan("""
- id: set
  set_output: {role: rail, volts: 5, amps: 1}
- id: switch_on
  set_output: {role: rail, on: true}""")
    record = bench.go(text, {"switch_on": lambda r: r.bench.opened["rail"].driver.apply_output("CH1", volts=9.0)})
    assert record.verdict == "ERROR" and "somebody has changed it" in record.why and states(record) == {"rail.CH1": "off"}


def test_the_order_of_switching_off(bench):
    text = plan("""
- set_io: {role: fixture, dut_power: on}
- set_generator: {role: gen, shape: sine, freq: 1k, amplitude: 1, on: true}
- set_output: {role: rail, volts: 5, amps: 1, on: true}
- set_load: {role: sink, mode: CC, level: 0.5, on: true}""", """
fixture: {is: io, uses: [dut_power]}
gen: {is: generator}
rail: {is: supply, max_volts: 13, max_amps: 1.5}
sink: {is: load, max_amps: 1.2}""")
    record = bench.go(text)
    ends = [(e["name"], e["state"]) for e in bench.events if e["event"] == "output" and e["state"] != "may_be_on"]
    assert ends == [("sink", "off"), ("rail.CH1", "off"), ("gen.generator", "off"), ("fixture.dut_power", "safe")]
    assert record.verdict == "DONE"


# ---- whatever happens, wherever ------------------------------------------------------------------------------
def _dead(role):
    """Everything the instrument is asked for fails, except switching off."""
    def change(runner):
        opened = runner.bench.opened[role]
        def refuse(*_args, **_kw):
            raise DsoError("no answer")
        opened.read = refuse
        if hasattr(opened, "set"):
            opened.set = refuse
    return change


EVERYWHERE = """\
metrideck_plan: 1
name: everything
roles:
  rail:    {is: supply, max_volts: 13, max_amps: 1.5}
  sink:    {is: load, max_amps: 1.2}
  dmm:     {is: meter}
  gen:     {is: generator}
  scope:   {is: scope}
  fixture: {is: io, uses: [dut_power, fan]}
steps:
  - {id: s1, set_io: {role: fixture, dut_power: on, fan: 40}}
  - {id: s2, set_output: {role: rail, volts: 5, amps: 1, on: true}}
  - {id: s3, set_generator: {role: gen, shape: square, freq: 1k, amplitude: 2, on: true}}
  - {id: s4, set_load: {role: sink, mode: CC, level: 0.5, on: true}}
  - {id: s5, wait: {seconds: 1}}
  - {id: s6, measure: {read: dmm.vdc, min: 3 V}}
  - {id: s7, capture: {role: scope, channels: [1], check: {ch1.vpp: {min: 1}}}}
teardown:
  - {id: t1, set_load: {role: sink, on: false}}
  - {id: t2, set_output: {role: rail, on: false}}
"""


@pytest.mark.parametrize("step", ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "teardown.t1", "teardown.t2"])
@pytest.mark.parametrize("what", ["stop", "emergency", "foreign", "dead supply", "dead load", "dead board", "dead meter"])
def test_everything_is_off_whatever_happens_at_any_step(bench, step, what):
    happens = {"stop": Runner.stop, "emergency": Runner.emergency_abort,
               "foreign": lambda r: r.bench.opened["rail"].driver.safe_state(), "dead supply": _dead("rail"),
               "dead load": _dead("sink"), "dead board": _dead("fixture"), "dead meter": _dead("dmm")}[what]
    record = bench.go(EVERYWHERE, {step: happens}, fixture="bench-fixture")
    assert record.verdict != "UNFINISHED" and set(states(record).values()) <= {"off", "safe"}, record.outputs
    if what in ("emergency", "foreign") or what == "stop" and step[0] == "s":   # (a stop during the teardown comes too late to matter)
        assert record.verdict == "ABORTED", record.why
    switched = {"s1": {"fixture.dut_power", "fixture.fan"}, "s2": {"rail.CH1"}, "s3": {"gen.generator"}, "s4": {"sink"}}
    for name, outputs in switched.items():
        assert record.step(name).status != "done" or outputs <= set(states(record))


# ---- it does not start -----------------------------------------------------------------------------------------
def test_an_instrument_that_cannot_be_opened(bench, monkeypatch):
    from metrideck.runner import opened

    closed, works = [], opened._open

    def one_is_missing(bound, simulated, clock):
        if bound.role.name == "dmm":
            raise OSError("COM7 is not there")
        there = works(bound, simulated, clock)
        close = there.close
        there.close = lambda *, clean: (closed.append(bound.role.name), close(clean=clean))
        return there
    monkeypatch.setattr(opened, "_open", one_is_missing)
    with pytest.raises(DsoError, match=r"dmm \(.*\) cannot be opened: COM7 is not there"):
        bench.go()
    assert closed == ["rail", "sink"] and not bench.folder.exists()


def test_a_locked_instrument(bench, monkeypatch):
    monkeypatch.setattr(Opened, "locked", lambda self: "owon is locked after a Safe State")
    with pytest.raises(DsoError, match="dmm: owon is locked after a Safe State. Enable it again first"):
        bench.go()


def test_a_folder_that_cannot_be_made(bench):
    bench.folder.write_text("a file")
    with pytest.raises(OSError):
        bench.go()
    assert not bench.events


# ---- roles ----------------------------------------------------------------------------------------------------
def test_two_roles_on_one_instrument(bench):
    text = plan("""
- set_output: {role: plus, volts: 5, amps: 1, on: true}
- set_output: {role: minus, volts: 3, amps: 1, on: true}
- measure: {read: plus.CH1.voltage, min: 4.9}
- measure: {read: minus.CH2.voltage, max: 3.1}""", """
plus: {is: supply, channel: CH1, max_volts: 6}
minus: {is: supply, channel: CH2, max_volts: 6}""")
    seen = []
    record = bench.go(text, {"#3": lambda r: seen.append(len(r.bench.units))}, plus="siglent-spd3303x", minus="siglent-spd3303x")
    assert seen == [1] and record.verdict == "PASS" and states(record) == {"plus.CH1": "off", "minus.CH2": "off"}


def test_a_board(bench):
    text = plan("""
- id: on
  set_io: {role: fixture, dut_power: on, fan: 40}
- id: is_on
  measure: {read: fixture.dut_power, must_be: on}
- id: warm
  measure: {read: fixture.t_board, max: 80 degC}
- id: go
  run_io: {role: fixture, action: move, steps: 200}""", "fixture: {is: io, uses: [dut_power, fan, t_board, move]}")
    record = bench.go(text, fixture="bench-fixture")
    assert record.verdict in ("PASS", "FAIL"), record.why
    assert {v.name: v.value for v in record.step("on").values} == {"fixture.dut_power": "on", "fixture.fan": 40.0}
    assert record.step("is_on").status == "passed" and states(record) == {"fixture.dut_power": "safe", "fixture.fan": "safe"}


# ---- scopes ---------------------------------------------------------------------------------------------------
SCOPE = plan("""
- id: set
  set_scope: {role: scope, ch1: {scale: 2}, timebase: {scale: 200u}, trigger: {source: ch1, level: 0.5, slope: fall}}
- id: shot
  capture: {role: scope, channels: [1], check: {ch1.vpp: {min: 100 mV}, ch1.freq: {min: 900, max: 1100}}}""", "scope: {is: scope}")


@pytest.mark.parametrize("model", ["dso2d15", "siglent-sds800x-hd", "rigol-dho800", "hantek-2xx2"])
def test_a_scope_is_set_up_and_put_back(bench, model):
    from metrideck.scope import PANEL_KEYS

    found = {}

    def settings(runner):
        driver = runner.bench.opened["scope"].driver
        return driver.settings(PANEL_KEYS) if model == "dso2d15" else driver.settings()

    def before(runner):
        found["before"] = settings(runner)
        restore = runner.bench.restore

        def restored():
            yield from restore()
            found["after"] = settings(runner)
        runner.bench.restore = restored
    record = bench.go(SCOPE, {"set": before, "shot": lambda r: found.update(during=settings(r))}, scope=model)
    assert record.verdict == "PASS", record.why
    assert found["during"] != found["before"] == found["after"] and not record.notes
    assert [v.unit for v in record.step("shot").values] == ["V", "Hz"]
    file = record.step("shot").files[0]
    assert file.startswith("captures/") and (record.folder / file).is_file()


def test_a_generator_that_was_on_does_not_go_on_again(bench):
    text = plan("""
- id: scope
  set_scope: {role: scope, ch1: {scale: 2}}
- set_generator: {role: gen, shape: sine, freq: 1k, amplitude: 1, on: true}""", "scope: {is: scope}\ngen: {is: generator}")
    on = []

    def switch_on(runner):
        generator = runner.bench.opened["gen"].driver.gen
        generator.enabled = True
        close = runner.bench.close
        runner.bench.close = lambda *, clean: (on.append(generator.enabled), list(close(clean=clean)))[1]
    record = bench.go(text, {"scope": switch_on}, scope="dso2d15", gen="dso2d15")
    assert on == [False] and states(record) == {"gen.generator": "off"}


def test_a_setting_that_the_scope_does_not_take(bench, monkeypatch):
    def refuses(runner):
        channel = type(runner.bench.opened["scope"].driver.channel(1))
        monkeypatch.setattr(channel, "set", lambda self, **settings: {**settings, "scale": 5.0})
    record = bench.go(SCOPE, {"set": refuses}, scope="dso2d15")
    assert record.verdict == "ERROR" and "ch1 scale was to be 2.0, and the instrument has 5.0" in record.why


def test_an_input_with_a_current_clamp_is_in_amps(bench, monkeypatch):
    def clamp(runner):
        driver = runner.bench.opened["scope"].driver
        capture = driver.capture

        def in_amps(*args):
            got = capture(*args)
            got[0].traces[1].unit = "A"
            return got
        monkeypatch.setattr(driver, "capture", in_amps)
    text = plan("- {id: shot, capture: {role: scope, channels: [1], check: {ch1.vpp: {min: 1 mA}}}}", "scope: {is: scope}")
    record = bench.go(text, {"shot": clamp}, scope="fluke190-2ch")
    assert record.verdict == "PASS" and record.step("shot").values[0].unit == "A"
    record = bench.go(changed("1 mA", "1 mV", text), {"shot": clamp}, scope="fluke190-2ch")
    assert record.verdict == "ERROR" and "is in A, and its limits are in V" in record.why


def test_no_trigger(bench):
    from metrideck.errors import NoTrigger

    def silent(runner):
        def nothing(*_args):
            raise NoTrigger("no trigger within 5 s")
        runner.bench.opened["scope"].driver.capture = nothing
    record = bench.go(SCOPE, {"shot": silent}, scope="dso2d15")
    assert record.verdict == "FAIL" and [v.value for v in record.step("shot").values] == [None, None]
    record = bench.go(plan("- {id: shot, capture: {role: scope, channels: [1]}}", "scope: {is: scope}"), {"shot": silent},
                      scope="dso2d15")
    assert record.verdict == "ERROR"


def test_captures_of_real_instruments_go_into_the_library_as_a_group(bench):
    def as_if_real(runner):
        runner.record.simulated = False
        runner._config.captures_dir = bench.folder.parent / "library"

    text = changed("- id: shot", "- id: again\n    capture: {role: scope, channels: [1]}\n  - id: shot", SCOPE)
    runner = Runner(check(text, scope="dso2d15"), uut="SN-7", runs_dir=bench.folder)
    runner._on_event = lambda e: as_if_real(runner) if e["event"] == "step_started" and e["step"] == "again" else None
    record = runner.run()
    found = Library(bench.folder.parent / "library").list_captures()
    assert len(found) == 2 and {r.group["id"] for r in found} == {record.id} and not (record.folder / "captures").exists()
    assert all(r.group["run"] == str(record.folder) for r in found)


# ---- the other actions ------------------------------------------------------------------------------------------
def test_compute(bench):
    text = plan("""
- set_output: {role: rail, volts: 5, amps: 1, on: true}
- id: a
  measure: {read: rail.CH1.voltage}
- id: b
  measure: {read: dmm.vdc}
- id: ratio
  compute: {ratio: [b, a], min: 0.6, max: 0.7}
- id: difference
  compute: {difference: [a, b], min: 1.6, max: 1.8}
- id: product
  compute: {product: [a, b]}""", "rail: {is: supply, max_volts: 13, max_amps: 1.5}\ndmm: {is: meter}")
    record = bench.go(text)
    assert record.verdict == "PASS", record.why
    assert record.step("product").values[0].value == pytest.approx(5 * 3.301)
    record = bench.go(text, {"b": says("dmm", Got(None, "V", "overload"))})
    assert record.verdict == "FAIL" and "b has no value" in record.step("ratio").why
    record = bench.go(changed("ratio: [b, a]", "ratio: [a, b]", text), {"b": says("dmm", 0.0)})
    assert record.verdict == "FAIL" and "b is 0" in record.step("ratio").why


def test_a_sweep_of_the_lcr_meter(bench):
    record = bench.go(plan("- {id: s, lcr_sweep: {role: lcr, freqs: [100, 1k]}}\n- measure: {read: lcr.primary}", "lcr: {is: lcr}"))
    assert record.verdict == "DONE" and (record.folder / record.step("s").files[0]).is_file()


OPERATOR = plan("- {id: probe, operator: {do: Connect the probe}}\n- {id: led, operator: {ask: 'Is the LED green?'}}", "dmm: {is: meter}")


@pytest.mark.parametrize("answers, verdict, code", [
    ([True, True], "PASS", 0), ([True, False], "FAIL", 1), ([None], "ABORTED", 130), ([True, None], "ABORTED", 130)])
def test_operator(bench, answers, verdict, code):
    asked, left = [], list(answers)

    def ask(text, question):
        asked.append((text, question))
        return left.pop(0)
    record = bench.go(OPERATOR, ask=ask)
    assert (record.verdict, record.exit_code) == (verdict, code)
    assert asked == [("Connect the probe", False), ("Is the LED green?", True)][:len(answers)]


# ---- the record -----------------------------------------------------------------------------------------------
def test_what_is_in_the_folder(bench):
    record = bench.go(BUCK, fixture="bench-fixture")
    assert (record.folder / PLAN).read_text("utf-8") == BUCK
    assert load_bench(record.folder / "bench.yaml")["fixture"] == "bench-fixture"
    assert list(read_journal(record.folder / JOURNAL)) == bench.events
    assert set(record.roles) == {"rail", "sink", "scope", "dmm", "fixture"}
    assert [(g.read, g.count > 0) for g in record.guards] == [("fixture.t_board", True), ("fixture.lid", True)]


def test_a_run_that_was_cut_off(bench):
    record = bench.go(at={"vout": says("dmm", 4.2)})
    (record.folder / "run.json").unlink()
    lines = (record.folder / JOURNAL).read_text("utf-8").splitlines(keepends=True)
    cut = next(i for i, line in enumerate(lines) if '"step_started"' in line and '"settle"' in line)
    (record.folder / JOURNAL).write_text("".join(lines[:cut + 1]) + lines[cut + 1][:20], "utf-8")
    left = RunRecord.load(record.folder)
    assert (left.verdict, left.exit_code) == ("UNFINISHED", 2) and left.step("settle").status == "running"
    assert states(left) == {"rail.CH1": "may_be_on", "sink": "may_be_on"}


def test_an_output_is_in_the_journal_before_it_goes_on(bench):
    seen = []

    def look(runner):
        switch = runner.bench.opened["rail"].set
        runner.bench.opened["rail"].set = lambda *a: (seen.append(states(runner.record)), switch(*a))
    bench.go(at={"power": look})
    assert seen == [{"rail.CH1": "may_be_on"}]


def test_who_looks_on_cannot_harm_the_run(bench):
    def fails(_event):
        raise RuntimeError("a fault in the window")
    assert bench.go(on_event=fails).verdict == "PASS"


def test_a_record_that_cannot_be_written_is_no_pass(tmp_path, monkeypatch):
    def full(_self):
        raise OSError("the disk is full")
    monkeypatch.setattr(RunRecord, "save", full)
    record = Runner(check(SMALL), runs_dir=tmp_path).run()
    assert (record.verdict, record.exit_code) == ("ERROR", 2) and "Before that: PASS" in record.why


# ---- a check in the teardown -----------------------------------------------------------------------------------
def _with_a_check(more: str = "") -> str:
    return (SMALL + "  - set_output: {role: rail, on: false}\n"
            f"  - id: cooled\n    wait_until: {{read: rail.CH1.voltage, min: 4, timeout_s: 1{more}}}\n")


@pytest.mark.parametrize("more, verdict, code", [(", on_timeout: fail", "FAIL", 1), ("", "ERROR", 2)])
def test_a_wait_until_in_the_teardown_that_runs_out_of_time(bench, more, verdict, code):
    record = bench.go(_with_a_check(more))
    assert (record.verdict, record.exit_code) == (verdict, code), record.why
    assert record.why.startswith("teardown.cooled: not within 1 s") and record.why.endswith("Before that: PASS")
    assert states(record) == ALL_OFF and any("teardown.cooled" in note for note in record.notes)


def test_a_failed_teardown_check_does_not_hide_a_run_that_was_stopped(bench):
    record = bench.go(_with_a_check(", on_timeout: fail"), {"settle": Runner.stop})
    assert (record.verdict, record.exit_code) == ("ABORTED", 130)


@pytest.mark.parametrize("step", ["{id: v, measure: {read: scope.ch1.vpp, min: 1}}",
                                  "{id: v, wait_until: {read: scope.ch1.vpp, min: 1, timeout_s: 1}}"])
def test_no_reading_from_a_stopped_scope(bench, step):
    def stop(runner):
        runner.bench.opened["scope"].driver.running = False
    record = bench.go(plan(f"- {step}", "scope: {is: scope}"), {"v": stop})
    assert record.verdict == "ERROR" and "stopped" in record.why and not record.step("v").values
