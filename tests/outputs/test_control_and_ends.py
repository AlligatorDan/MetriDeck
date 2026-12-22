"""Who may change an instrument, and what is owed when a program ends, is overridden, or a request goes wrong:
an OFF that was asked for is never lost, and control is not handed on while anything is still open."""
from __future__ import annotations

import threading

import pytest

from metrideck.errors import (ControlDenied, DsoError, NotInControl, UncertainExecution, VerificationFailed)
from metrideck.outputs.wire import checked_stop_from

from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


class Hold:
    """Hold the executor inside the next status read, until released."""

    def __init__(self, bench) -> None:
        self.bench, self.inside, self.gate = bench, threading.Event(), threading.Event()

        def hook(cmd, _conn):
            if cmd == "SYSTem:STATus?" and bench.sim.hook is hook:
                bench.sim.hook = None
                self.inside.set()
                self.gate.wait(10)
        bench.sim.hook = hook

    def __enter__(self):
        self.status = self.bench.engine.submit_status(self.bench.session("poll"))
        assert self.inside.wait(5)
        return self

    def __exit__(self, *exc):
        self.gate.set()
        self.status.result(10)


def _in_thread(fn):
    out: list = []
    t = threading.Thread(target=lambda: out.append(_catch(fn)), daemon=True)
    t.start()
    return t, out


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


# ---- override --------------------------------------------------------------------------------------------
def test_override_keeps_what_it_must_switch_off_even_if_the_other_closes_cleanly_meanwhile(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    epoch = bench.engine.view().epoch
    with Hold(bench):
        t, out = _in_thread(lambda: bench.engine.override(b, expected_controller=a, expected_epoch=epoch))
        while bench.engine.view().epoch == epoch:
            threading.Event().wait(0.01)
        ended = bench.engine._submit_end(a, clean=True)
    t.join(10)
    ended.result(10)
    result = out[0]
    assert not bench.sim.is_on("CH1") and result.granted and bench.engine.view().controller == b


def test_override_does_not_hand_over_control_while_an_off_failed(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.sim.ignore("OUTPut CH1,OFF", count=4)
    result = bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch)
    assert not result.granted and result.open == ("CH1",) and bench.sim.is_on("CH1")
    assert bench.engine.view().controller is None
    with pytest.raises(ControlDenied):
        bench.on(b, "CH2")


def test_override_waits_for_a_persons_word_on_an_output_that_cannot_report(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    result = bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch)
    assert not result.granted and result.open == ("CH3",)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.on(b, "CH1")
    bench.engine.acknowledge_off(b, "CH3")
    bench.on(b, "CH1")
    assert bench.sim.is_on("CH1")


def test_override_of_a_restarted_engine_is_stale(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    with pytest.raises(NotInControl, match="restarted"):
        bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch,
                              expected_incarnation="an-older-one")
    assert bench.sim.is_on("CH1")


# ---- OFFs nobody answers for ---------------------------------------------------------------------------
def test_a_failed_off_of_an_output_nobody_answers_for_blocks_changes(bench):
    bench.sim.press("CH1", True)                    # on from the front panel
    a, b = bench.session("A"), bench.session("B")
    bench.sim.ignore("OUTPut CH1,OFF", count=2)
    with pytest.raises(VerificationFailed):
        bench.engine.apply(a, None, "CH1", on=False)
    with pytest.raises(ControlDenied, match="CH1"):
        bench.on(b, "CH2")
    bench.engine.apply(a, None, "CH1", on=False)
    bench.on(b, "CH2")


def test_after_a_safe_state_ch3_must_be_confirmed_before_anything_changes(bench):
    s = bench.session()
    stop = bench.engine.safe_state(s)
    bench.engine.rearm(s, stop.revision)
    with pytest.raises(ControlDenied, match="CH3.*confirm-off"):
        bench.engine.apply(s, bench.auth(s), "CH1", on=True)
    bench.engine.acknowledge_off(s, "CH3")
    bench.engine.apply(s, bench.auth(s), "CH1", on=True)


# ---- an OFF is owed from the moment it is asked for ---------------------------------------------------
def test_an_off_that_cannot_reach_the_instrument_is_still_owed_after_a_clean_end(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.link.drop("test: the cable")
    bench.sim.fail("*IDN?", when="before", exc=OSError("cable"), count=1)
    with pytest.raises(DsoError):
        bench.engine.apply(a, None, "CH1", on=False)
    assert bench.sim.is_on("CH1")
    results = bench.engine.end_session(a, clean=True)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")] and not bench.sim.is_on("CH1")


def test_off_goes_out_even_with_a_setting_over_the_limit(bench):
    a = bench.session("A")
    bench.on(a)
    with pytest.raises(ValueError, match="switched off"):
        bench.engine.apply(a, bench.auth(a), "CH1", volts=99.0, on=False)
    assert not bench.sim.is_on("CH1")


def test_off_goes_out_even_when_its_settings_are_not_this_programs_to_change(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    with pytest.raises(NotInControl, match="switched off"):
        bench.engine.apply(b, bench.auth(b), "CH1", volts=1.0, on=False)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] != 1.0


# ---- preserved() ---------------------------------------------------------------------------------------
def test_what_the_block_switched_on_goes_off_when_restoring_cannot_even_look(bench):
    s = bench.session()
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.on(s, "CH2")
    bench.sim.fail("SYSTem:STATus?", when="before", exc=OSError("cable"), count=1)
    report = bench.engine.finish_preserve(s, handle, normal=False)
    assert report.errors and not bench.sim.is_on("CH2")
    bench.engine.end_session(s, clean=True)
    assert not bench.sim.is_on("CH2")


def test_outputs_switched_back_on_go_off_again_when_a_record_cannot_be_written(bench):
    s = bench.session()
    for ch in ("CH1", "CH2"):
        bench.engine.apply(s, bench.auth(s), ch, volts=3.0, on=True)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    for ch in ("CH1", "CH2"):
        bench.engine.apply(s, bench.auth(s), ch, volts=9.0)
    failing = []

    def record(_records):
        if failing:
            raise OSError("disk full")
    bench.engine._on_obligations = record
    bench.at("OUTPut CH1,ON", lambda: failing.append(True))
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


# ---- ends and timeouts --------------------------------------------------------------------------------
def test_a_clean_end_is_on_record_before_it_counts(bench):
    seen: list = []
    bench.engine._on_obligations = seen.append
    a = bench.session("A")
    bench.on(a)
    assert seen[-1]
    bench.engine.end_session(a, clean=True)
    assert seen[-1] == [] and bench.sim.is_on("CH1")


def test_a_change_that_timed_out_before_it_started_is_not_done_later(bench):
    s = bench.session()
    with Hold(bench):
        with pytest.raises(TimeoutError, match="nothing was sent"):
            bench.engine.apply(s, bench.auth(s), "CH1", on=True, timeout=0.1)
    bench.engine.status(s)
    assert not bench.sim.is_on("CH1") and bench.writes("OUTPut CH1,ON") == 0


def test_a_change_that_timed_out_while_running_says_it_may_take_effect(bench):
    """Held at the read after its ON went out: not decided yet when its caller stops waiting. (Held inside the
    write, the caller's giving up waits for the write, and the change may be decided by then: its caller is told
    what was decided, `test_interleavings`.)"""
    s = bench.session()
    release = threading.Event()

    def hold(cmd, _conn):
        if cmd == "SYSTem:STATus?" and bench.sim.is_on("CH1"):
            release.wait(5)
    bench.sim.hook = hold
    try:
        with pytest.raises(UncertainExecution, match="may take effect"):
            bench.engine.apply(s, bench.auth(s), "CH1", on=True, timeout=0.2)
    finally:
        release.set()


# ---- operation ids and results --------------------------------------------------------------------------
def test_an_operation_id_is_not_taken_for_another_request(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=1.0, op_id="x1")
    with pytest.raises(DsoError, match="already used"):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=2.0, op_id="x1")
    with pytest.raises(DsoError, match="already used"):
        bench.engine.apply(s, bench.auth(s), "CH1", on=True, op_id="x1")
    assert not bench.sim.is_on("CH1")
    assert bench.engine.apply(s, bench.auth(s), "CH1", volts=1.0, op_id="x1").duplicate


def test_an_incomplete_safe_state_answer_confirms_nothing():
    stop = checked_stop_from({"revision": 1, "results": [], "by": "x", "at": 0.0}, ["CH1", "CH2"])
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed"), ("CH2", "failed")]


def test_a_live_change_stops_if_the_setting_that_must_go_down_does_not(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=5.0, amps=0.006, on=True)
    bench.sim.ignore("CH1:CURRent 0.0010")
    with pytest.raises(VerificationFailed, match="did not go down"):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=20.0, amps=0.001)
    assert bench.sim.setting("CH1") == (5.0, 0.006)


def test_closing_says_whether_the_executor_has_stopped(bench):
    hold = Hold(bench)
    with hold:
        assert bench.engine.close(timeout=0.1) is False
    assert bench.engine.close() is True


@pytest.mark.parametrize("answer", [
    {"revision": 1, "results": [{}], "by": "x", "at": 0.0},
    {"revision": 1, "results": [{"channel": "CH1", "outcome": "confirmed", "detail": 42}], "by": "x", "at": 0.0},
    {"revision": "1", "results": [], "by": "x", "at": 0.0},
    {"results": [{"channel": "CH1", "outcome": "confirmed"}]},
    None, [],
])
def test_a_malformed_safe_state_answer_confirms_nothing_and_raises_nothing(answer):
    stop = checked_stop_from(answer, ["CH1"])
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed")]


def test_a_safe_state_answer_about_another_request_confirms_nothing():
    answer = {"revision": 1, "results": [{"channel": "CH1", "outcome": "confirmed"}], "by": "x", "at": 0.0,
              "request_id": "old"}
    stop = checked_stop_from(answer, ["CH1"], "new")
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed")]
    assert checked_stop_from(answer, ["CH1"], "old").results[0].outcome == "confirmed"
