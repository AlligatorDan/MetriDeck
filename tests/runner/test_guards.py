"""Guards: what they read while the steps go on, and what happens when that is not good."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.cli_run import _result
from metrideck.errors import DsoError
from metrideck.records.run_record import JOURNAL, read_journal
from metrideck.runner.opened import Got
from metrideck.runner.run import Runner, _RealClock

from .bench import Bench, says, states, statuses
from .conftest import changed, plan

ROLES = """
rail: {is: supply, max_volts: 13, max_amps: 1.5}
dmm: {is: meter}
fixture: {is: io, uses: [dut_power, t_board, lid]}"""
STEPS = """
- {id: relay, set_io: {role: fixture, dut_power: on}}
- {id: power, set_output: {role: rail, volts: 5, amps: 1, on: true}}
- {id: soak, wait: {seconds: 600}}
- {id: vout, measure: {read: rail.CH1.voltage, min: 4.9}}"""
TEARDOWN = "teardown:\n  - {id: off, set_output: {role: rail, on: false}}\n  - {id: cool, wait: {seconds: 10}}\n"
GUARDED = plan(STEPS, ROLES, "guards:\n  - {read: fixture.t_board, max: 80, trip: THERMAL_TRIP}\n"
                             "  - {read: fixture.lid, must_be: closed, trip: INTERLOCK_OPEN}\n" + TEARDOWN)
GOOD = "readings: {fixture.t_board: 25}\n"
ALL_OFF = {"rail.CH1": "off", "fixture.dut_power": "safe"}


def on_the_meter(**more: str) -> str:
    extra = "".join(f", {key}: {value}" for key, value in more.items())
    return plan(STEPS, ROLES, f"guards:\n  - {{read: dmm.vdc, max: 4 V, trip: TOO_HIGH{extra}}}\n" + TEARDOWN)


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path / "runs")


@pytest.fixture
def go(bench):
    def run(text: str = GUARDED, at=None, *, sim: str = GOOD, **kw):
        return bench.go(text, at, sim=sim, fixture="bench-fixture", **kw)
    return run


# ---- while nothing is wrong ----------------------------------------------------------------------------------
def test_what_they_have_read_is_in_the_record(go):
    record = go(sim=GOOD + "faults:\n  - {after_s: 100, fixture.t_board: {ramp_to: 60, over_s: 20}}\n"
                           "  - {after_s: 200, fixture.t_board: {ramp_to: 40, over_s: 20}}\n")
    assert record.verdict == "PASS", record.why
    board, lid = record.guards
    assert (board.first, board.last, board.lowest, board.highest, board.shown_in) == (25, 40, 25, 60, "degC")
    assert board.count > 500 and record.trip is None
    assert (lid.first, lid.last, lid.lowest, lid.readings) == ("closed", "closed", None, 1)


def test_they_are_in_the_journal_from_the_start(go):
    record = go()
    events = [event["event"] for event in read_journal(record.folder / JOURNAL)]
    assert events[:3] == ["run_started", "guards", "step_started"] and events.count("guards") == 2


# ---- a trip ---------------------------------------------------------------------------------------------------
def test_too_hot(go):
    record = go(sim=GOOD + "faults: [{after_s: 300, fixture.t_board: {ramp_to: 95, over_s: 20}}]\n")
    assert (record.verdict, record.exit_code) == ("TRIPPED", 2) and record.why.startswith("THERMAL_TRIP: fixture.t_board 8")
    assert record.trip.reason == "THERMAL_TRIP" and 80 < record.trip.value < 90 and 315 < record.trip.t < 320
    assert statuses(record) == {"relay": "done", "power": "done", "soak": "aborted", "vout": "not_run", "teardown.off": "not_run",
                                "teardown.cool": "not_run"}
    assert states(record) == ALL_OFF and record.guards[0].highest == record.trip.value


def test_everything_stays_locked(go):
    locked = []

    def look(event):
        if event["event"] == "run_ended":
            return
        if event["event"] == "output" and event["state"] == "off":
            locked.append([each.locked() for each in go_bench.runner.bench.units if each.locked()])
    go_bench = go.__closure__[0].cell_contents
    record = go(sim=GOOD + "faults: [{at: soak, fixture.lid: open}]\n", on_event=look)
    assert record.trip.reason == "INTERLOCK_OPEN" and len(locked[0]) == 2         # the supply and the board


def test_one_wrong_reading_is_none(go):
    """The next one is good again, half a second later. (The guard has looked just before the step.)"""
    record = go(on_the_meter(), sim="readings: {dmm.vdc: 3.3}\nfaults: [{at: soak, dmm.vdc: 9, for_s: 0.6}]\n")
    assert record.verdict == "PASS" and record.guards[0].highest == 9


def test_two_in_a_row_count(go):
    record = go(on_the_meter(), sim="readings: {dmm.vdc: 3.3}\nfaults: [{at: soak, dmm.vdc: 9, for_s: 1.1}]\n")
    assert record.trip.reason == "TOO_HIGH" and record.trip.value == 9
    record = go(on_the_meter(readings="4"), sim="readings: {dmm.vdc: 3.3}\nfaults: [{at: soak, dmm.vdc: 9, for_s: 1.1}]\n")
    assert record.verdict == "PASS"


def test_its_own_pace(go):
    sim = "readings: {dmm.vdc: 3.3}\n"
    often, seldom = (go(on_the_meter(every_s=pace), sim=sim).guards[0].count for pace in ("0.2", "60"))
    assert often > 2500 and 10 <= seldom <= 12


def test_an_open_interlock_counts_at_once(go):
    record = go(sim=GOOD + "faults: [{at: soak, fixture.lid: open}]\n")
    assert record.trip.reason == "INTERLOCK_OPEN" and record.trip.value == "open" and record.trip.why.endswith("(must be closed)")


def test_the_same_reading_twice_is_one(go, monkeypatch):
    """A board is read once a second, and the guard looks twice as often: what it finds again is not a second reading."""
    from metrideck.runner.opened import Board

    found = [Got(99.0, "degC", at=1.0), Got(99.0, "degC", at=1.0), Got(99.0, "degC", at=1.0), Got(25.0, "degC", at=2.0)]
    real = Board.look

    def look(self, bound, name):
        if name != "t_board":
            return real(self, bound, name)
        return found.pop(0) if len(found) > 1 else found[0]
    monkeypatch.setattr(Board, "look", look)
    assert go().verdict == "PASS"


# ---- no value -------------------------------------------------------------------------------------------------
def test_a_thermocouple_that_comes_off(go):
    record = go(sim=GOOD + "faults: [{after_s: 50, fixture.t_board: open}]\n")
    assert record.verdict == "TRIPPED" and record.trip.reason == "SENSOR_FAULT" and "fault: open" in record.trip.why
    assert record.trip.value is None and states(record) == ALL_OFF


@pytest.mark.parametrize("fault", ["cable", "hang"])
def test_a_board_that_is_gone(go, fault):
    record = go(sim=GOOD + f"faults: [{{after_s: 50, fixture: {fault}}}]\n")
    assert record.trip.reason == "SENSOR_FAULT" and 50 < record.trip.t < 56
    assert states(record)["rail.CH1"] == "off"


@pytest.mark.parametrize("fault", ["cable", "hang"])
def test_the_moment_at_which_a_board_goes_makes_no_difference(go, fault):
    """Connecting again to a board that hangs takes 10 s. In simulated time the guards once had to wait for that."""
    late = {}
    for at in (50 + n / 20 for n in range(21, 45)):         # (51.1 was the one)
        trip = go(sim=GOOD + f"faults: [{{after_s: {at}, fixture: {fault}}}]\n").trip
        if trip.reason != "SENSOR_FAULT" or not 0 < trip.t - at < 3:
            late[at] = trip.t
    assert late == {}


def test_a_cable_that_is_only_loose_for_a_moment(go):
    record = go(sim=GOOD + "faults: [{after_s: 50, fixture: cable, for_s: 0.3}]\n")
    assert record.trip is None or record.trip.reason == "SENSOR_FAULT"
    assert set(states(record).values()) <= {"off", "safe"}


@pytest.mark.parametrize("fault", ["lost_reply", "late_reply", "garbled_reply", "lost_command"])
def test_one_lost_answer_is_no_lost_contact(go, fault):
    record = go(sim=GOOD + f"faults: [{{after_s: 50, fixture: {fault}}}]\n")
    assert record.verdict == "PASS", record.why


def test_a_meter_that_does_not_answer(go):
    record = go(on_the_meter(), sim="faults: [{after_s: 50, dmm: no_answer}]\n")
    assert record.trip.reason == "SENSOR_FAULT" and "does not answer" in record.trip.why and states(record) == ALL_OFF


def test_a_guard_with_a_fault_in_it_does_not_go_unnoticed(go, monkeypatch):
    record = go(on_the_meter(), {"soak": says("dmm", ZeroDivisionError("oh"))}, sim="")
    assert record.trip.reason == "SENSOR_FAULT" and "oh" in record.trip.why


# ---- when -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("readings, words", [
    ("{fixture.t_board: 95}", "THERMAL_TRIP: fixture.t_board 95 degC"), ("{fixture.lid: open}", "INTERLOCK_OPEN: fixture.lid open"),
    ("{fixture.t_board: open}", "SENSOR_FAULT: fixture.t_board no value")])
def test_it_does_not_start_if_something_is_wrong_already(go, bench, readings, words):
    with pytest.raises(DsoError, match="does not start: a guard would end it at once") as error:
        go(sim=f"readings: {readings}\n")
    assert words in str(error.value) and not bench.folder.exists()
    assert not bench.events


def test_a_trip_in_the_teardown(go):
    record = go(sim=GOOD + "faults: [{at: teardown.cool, fixture.lid: open}]\n")
    assert record.verdict == "TRIPPED" and record.why.startswith("INTERLOCK_OPEN") and record.why.endswith("Before that: PASS")
    assert statuses(record)["teardown.cool"] == "aborted" and states(record) == ALL_OFF


def test_after_the_teardown_they_are_over(go):
    """The run switches the rest off itself; a lid that is opened then changes nothing."""
    def open_it(event):
        if event["event"] == "output" and event["state"] != "may_be_on":
            bench_.runner.bench.opened["fixture"].driver.sim.set_input("lid", "open")
    bench_ = go.__closure__[0].cell_contents
    assert go(on_event=open_it).verdict == "PASS"


@pytest.mark.parametrize("first, verdict", [("emergency", "ABORTED"), ("trip", "TRIPPED")])
def test_what_came_first_counts(go, first, verdict):
    def both(runner: Runner):
        lid = runner.bench.opened["fixture"].driver.sim
        if first == "emergency":
            runner.emergency_abort()
            lid.set_input("lid", "open")
        else:
            lid.set_input("lid", "open")
            runner._clock.sleep(2)
            runner.guards.look_if_due()
            runner.emergency_abort()
    record = go(at={"soak": both})
    assert record.verdict == verdict and states(record) == ALL_OFF


def test_an_output_that_may_still_be_on_after_a_trip(go):
    record = go(sim=GOOD + "faults:\n  - {at: soak, rail: ignores}\n  - {after_s: 30, fixture.lid: open}\n")
    assert record.verdict == "ERROR" and record.why.startswith("may still be on: rail.CH1") and "TRIPPED, INTERLOCK_OPEN" in record.why
    assert states(record)["rail.CH1"] == "may_be_on" and record.trip.reason == "INTERLOCK_OPEN"


# ---- on a real bench they have threads of their own ------------------------------------------------------------
LIVE = changed("wait: {seconds: 600}", "operator: {do: Look at it}", GUARDED)


def test_they_wait_for_no_step(go, bench):
    """A person is being asked, and has not answered yet: everything is off all the same."""
    seen = {}

    def answer(_text, _question):
        runner = bench.runner
        runner.bench.opened["fixture"].driver.sim.set_input("lid", "open")
        sims = [runner.bench.opened["rail"].driver.sim]
        until = time.monotonic() + 30
        while sims[0].is_on("CH1") and time.monotonic() < until:
            time.sleep(0.02)
        seen.update(on=sims[0].is_on("CH1"), reason=runner.record.trip and runner.record.trip.reason, threads=[
            t.name for t in threading.enumerate() if t.name.startswith("run-guard-")])
        return True
    record = go(LIVE, ask=answer, clock=_RealClock())
    assert seen["on"] is False and "run-guard-fixture" in seen["threads"]
    assert record.trip.reason == "INTERLOCK_OPEN" and record.verdict == "TRIPPED" and states(record) == ALL_OFF
    assert not [t for t in threading.enumerate() if t.name.startswith("run-guard-")]


def test_a_slow_meter_does_not_hold_up_the_board(go, bench):
    text = changed("guards:\n", "guards:\n  - {read: dmm.vdc, max: 4 V, trip: TOO_HIGH}\n", LIVE)
    release = threading.Event()

    def answer(_text, _question):
        runner = bench.runner
        runner.bench.opened["dmm"].read = lambda *_a: (release.wait(30), Got(3.3, "V"))[1]
        time.sleep(0.7)                                         # (the guard on the meter waits for it now)
        runner.bench.opened["fixture"].driver.sim.set_input("lid", "open")
        until = time.monotonic() + 30
        while runner.record.trip is None and time.monotonic() < until:
            time.sleep(0.02)
        release.set()
        return True
    record = go(text, ask=answer, clock=_RealClock())
    assert record.verdict == "TRIPPED" and record.trip.reason == "INTERLOCK_OPEN"


def test_a_reading_that_hangs_trips_nothing_after_the_run(go, bench, monkeypatch):
    from metrideck.runner import guards

    monkeypatch.setattr(guards, "_END_WAIT_S", 0.2)
    release, came = threading.Event(), threading.Event()

    def answer(_text, _question):
        def hangs(*_args):
            came.set()
            release.wait(30)
            return Got(9.0, "V")
        bench.runner.bench.opened["dmm"].read = hangs
        assert came.wait(30)
        return True
    text = changed("trip: TOO_HIGH}", "trip: TOO_HIGH, readings: 1}", changed("wait: {seconds: 600}", "operator: {do: Look}", on_the_meter()))
    text = changed("  - {id: cool, wait: {seconds: 10}}\n", "", text)
    record = go(text, sim="", ask=answer, clock=_RealClock())
    assert record.verdict == "PASS" and any("did not end within" in note for note in record.notes)
    release.set()
    for thread in bench.runner.guards._threads:
        thread.join(30)
    assert record.trip is None and not bench.runner._safe


# ---- a Safe State that fails -----------------------------------------------------------------------------------
def _cannot_be_made_safe(runner, error):
    def fail():
        raise error
    runner.bench.opened["rail"].safe_state = fail


@pytest.mark.parametrize("error", [DsoError("CH1 may still be on"), RuntimeError("CH1 may still be on")])
@pytest.mark.parametrize("who", ["a guard", "emergency"])
def test_a_safe_state_that_fails_is_in_the_record(go, error, who):
    def both(runner):
        _cannot_be_made_safe(runner, error)
        if who == "emergency":
            runner.emergency_abort()
        else:
            runner.bench.opened["fixture"].driver.sim.set_input("lid", "open")
    record = go(at={"soak": both})
    assert record.verdict == ("ABORTED" if who == "emergency" else "TRIPPED")
    said = "The Safe State was not confirmed: rail: CH1 may still be on"
    assert said in record.why and record.not_safe == "rail: CH1 may still be on"
    assert any("rail: CH1 may still be on" in note for note in record.notes)
    lines = "\n".join(_result(record))
    assert said in lines and "stay locked" not in lines and "do not rely on it" in lines


def test_a_safe_state_that_does_not_answer_is_not_confirmed(go, monkeypatch):
    from metrideck.runner import run

    release = threading.Event()
    monkeypatch.setattr(run, "_SAFE_WAIT_S", 0.2)

    def hang(runner):
        runner.bench.opened["rail"].safe_state = lambda: release.wait(30)
        runner.emergency_abort()
    try:
        record = go(at={"soak": hang})
    finally:
        release.set()
    assert "did not answer within 0.2 s" in record.not_safe and "not confirmed" in record.why
