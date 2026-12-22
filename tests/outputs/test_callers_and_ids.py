"""Eleventh review, what callers can do to the engine (X4, X5, X7, X11): wait for it from inside its own callback,
change a result it keeps, send a request again long after its first answer, and acknowledge an ON they were never told
of."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, StaleDecision, WaitsForItself
from metrideck.outputs import engine
from metrideck.outputs.driver import LocalBackend, SupplyDriver, open_output_driver
from metrideck.outputs.engine import _RESULTS_KEPT

from .test_acknowledged import Raw
from .test_control_and_ends import _catch
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


@pytest.fixture
def load():
    b = Bench("siglent-sdl1020x")
    yield b
    b.engine.close()


@pytest.fixture
def raw():
    r = Raw()
    yield r
    r.engine.close()


# ---- X4: from inside a callback -----------------------------------------------------------------------------------
def _in_callback(b, ask):
    """What `ask()` gives when a listener calls it on the executor's own thread."""
    e, got, done = b.engine, [], threading.Event()

    def listener(_view) -> None:
        if threading.current_thread() is e._thread and not done.is_set():
            done.set()
            got.append(_catch(ask))
    remove = e.add_listener(listener)
    e.submit_status(b.session("observer")).result(5)
    assert done.wait(5)
    remove()
    e.submit_status(b.session("observer")).result(5)    # what it asked for has been done
    return got[0]


OFFS = {"end": lambda e, a: e.end_session(a, clean=False, timeout=5),
        "off": lambda e, a: e.apply(a, None, "CH1", on=False, timeout=5),
        "safe-state": lambda e, a: e.safe_state(a, timeout=5)}


@pytest.mark.parametrize("what", OFFS)
def test_what_switches_off_is_done_after_the_callback_that_asked_for_it(bench, what):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    out = _in_callback(bench, lambda: OFFS[what](e, a))
    assert isinstance(out, WaitsForItself), out
    assert not bench.sim.is_on("CH1")


OTHERS = {"on": lambda e, a: e.apply(a, e.auth(a), "CH1", on=True, timeout=5),
          "setting": lambda e, a: e.apply(a, e.auth(a), "CH1", volts=6, timeout=5),
          "status": lambda e, a: e.status(a, timeout=5),
          "query": lambda e, a: e.query(a, "*IDN?", timeout=5),
          "confirm": lambda e, a: e.acknowledge_off(a, "CH3", timeout=5),
          "block": lambda e, a: e.begin_preserve(a, e.auth(a), timeout=5),
          "override": lambda e, a: e.override(a, expected_controller="x", expected_epoch=0, timeout=5)}


@pytest.mark.parametrize("what", OTHERS)
def test_anything_else_asked_for_in_a_callback_is_refused_and_not_done(bench, what):
    e, a = bench.engine, bench.session("A")
    out = _in_callback(bench, lambda: OTHERS[what](e, a))
    assert isinstance(out, WaitsForItself), out
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1") == (5, 1) and e._snapshot is None
    assert e.view().controller is None


def test_a_load_is_switched_off_after_the_callback_that_asked_for_it(load):
    e, a = load.engine, load.session("A")
    load.sim.press(LOAD_INPUT, True)
    assert isinstance(_in_callback(load, lambda: e.apply_load(a, None, on=False, timeout=5)), WaitsForItself)
    assert not load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("on", [True, None])
def test_anything_else_a_callback_asks_of_a_load_is_refused_and_not_done(load, on):
    e, a = load.engine, load.session("A")
    out = _in_callback(load, lambda: e.apply_load(a, e.auth(a), on=on, mode="CC", level=0.7, timeout=5))
    assert isinstance(out, WaitsForItself), out
    assert not [ev for ev in load.sim.trace if ev.kind == "recv" and "?" not in ev.detail]


def test_a_restoration_asked_for_in_a_callback_is_refused_and_its_block_stays_open(bench):
    e, a = bench.engine, bench.session("A")
    h = e.begin_preserve(a, bench.auth(a))
    out = _in_callback(bench, lambda: e.finish_preserve(a, h, normal=True, timeout=5))
    assert isinstance(out, WaitsForItself), out
    assert not e.finish_preserve(a, h, normal=True).errors


def test_a_service_that_stops_from_a_callback_says_what_may_still_be_on(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    assert _in_callback(bench, lambda: e.end_all_sessions(timeout=5)) == ["CH1"]
    assert not bench.sim.is_on("CH1")


def test_what_is_asked_for_with_an_off_in_a_callback_is_not_done(bench):
    """Nobody waits for it, so nobody would hear what became of it."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    out = _in_callback(bench, lambda: e.apply(a, e.auth(a), "CH1", on=False, volts=30, timeout=5))
    assert isinstance(out, WaitsForItself) and "nothing else" in str(out), out
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_nor_what_is_asked_of_a_load_with_it(load):
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    out = _in_callback(load, lambda: e.apply_load(a, e.auth(a), on=False, mode="CR", level=10, timeout=5))
    assert isinstance(out, WaitsForItself), out
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CC"


SUBMITTED = {"setting": lambda e, a: e.submit_apply(a, e.auth(a), "CH1", volts=6),
             "off": lambda e, a: e.submit_apply(a, None, "CH1", on=False),
             "off-refused-settings": lambda e, a: e.submit_apply(a, None, "CH1", on=False, volts=-1),
             "safe-state": lambda e, a: e.request_safe_state(a),
             "status": lambda e, a: e.submit_status(a)}


@pytest.mark.parametrize("how", ["result", "exception"])
@pytest.mark.parametrize("what", SUBMITTED)
def test_what_a_callback_submits_cannot_be_waited_for_in_it(bench, what, how):
    """Asking for it is fine: it is done after the callback. Waiting for it there would never end."""
    e, a, kept = bench.engine, bench.session("A"), []

    def ask():
        kept.append(SUBMITTED[what](e, a))
        return getattr(kept[0], how)(0.5)
    assert isinstance(_in_callback(bench, ask), WaitsForItself)
    kept[0].exception(5)
    assert kept[0].done()


def test_an_engine_closed_from_a_callback_stops_after_it(bench):
    e = bench.engine
    got, done = [], threading.Event()

    def listener(_view) -> None:
        if threading.current_thread() is e._thread and not done.is_set():
            got.append(_catch(e.close))
            done.set()
    e.add_listener(listener)
    e.submit_status(bench.session())
    assert done.wait(5) and got == [False]
    assert e.close(5)


def _local(b, name="A"):
    return SupplyDriver(b.profile, LocalBackend(b.engine, name=name, owns_engine=False), sim=b.sim)


def test_a_driver_closed_from_a_callback_is_closed_and_can_be_asked_how_that_went(bench):
    d = _local(bench)
    d.set_output("CH1", True)
    assert isinstance(_in_callback(bench, lambda: d.close(clean=False)), WaitsForItself)
    assert not bench.sim.is_on("CH1")
    assert [(r.channel, r.outcome) for r in d.close()] == [("CH1", "confirmed")]


def test_whoever_waits_for_a_close_that_a_callback_asked_for_gets_its_outcome(bench):
    """Another thread joins the close while the callback is still in it."""
    d, others, inside = _local(bench), [], threading.Event()
    d.set_output("CH1", True)
    real = bench.engine.end_session

    def end_session(*args, **kw):
        if threading.current_thread() is bench.engine._thread:
            t = threading.Thread(target=lambda: others.append(_catch(lambda: d.close())))
            t.start()
            others.append(t)
            inside.wait(0.2)                            # it is waiting for this one by now
        return real(*args, **kw)
    bench.engine.end_session = end_session
    assert isinstance(_in_callback(bench, lambda: d.close(clean=False)), WaitsForItself)
    others[0].join(5)
    assert not others[0].is_alive() and [r.outcome for r in others[1]] == ["confirmed"]


def test_a_callback_does_not_wait_for_a_close_that_waits_for_the_callback(bench):
    """Another thread is closing the driver, and its end waits for the engine, which is in the callback."""
    e, d, results = bench.engine, _local(bench), []
    d.set_output("CH1", True)
    asked, submit = threading.Event(), e._submit_end

    def submitted(*args, **kw):
        future = submit(*args, **kw)
        asked.set()
        return future
    e._submit_end = submitted
    t = threading.Thread(target=lambda: results.extend(d.close(clean=False)), daemon=True)

    def close():
        t.start()
        assert asked.wait(5)
        return d.close(clean=False)
    assert isinstance(_in_callback(bench, close), WaitsForItself)
    t.join(5)
    assert not t.is_alive() and [r.outcome for r in results] == ["confirmed"] and d.close() == results


def test_a_close_from_within_the_same_close_does_not_wait_for_itself(bench):
    """`close()` publishes a view on the caller's thread, whose listener closes the same driver."""
    d, got = _local(bench), []
    d.set_output("CH1", True)

    def listener(_view) -> None:
        if threading.current_thread() is t and not got:
            got.append(None)
            got[0] = _catch(d.close)
    bench.engine.add_listener(listener)
    results = []
    t = threading.Thread(target=lambda: results.extend(d.close(clean=False)), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive() and isinstance(got[0], WaitsForItself)
    assert [r.outcome for r in results] == ["confirmed"] and d.close() == results


def test_a_driver_with_an_engine_of_its_own_can_be_closed_from_a_callback():
    d = open_output_driver(Bench().profile, fake=True)
    e, got, done = d.transport.engine, [], threading.Event()
    d.set_output("CH1", True)

    def listener(_view) -> None:
        if threading.current_thread() is e._thread and not done.is_set():
            got.append(_catch(lambda: d.close(clean=False)))
            done.set()
    e.add_listener(listener)
    d.status()
    assert done.wait(5) and isinstance(got[0], WaitsForItself)
    assert [r.outcome for r in d.close()] == ["confirmed"] and not d.sim.is_on("CH1")
    assert not e._thread.is_alive()


# ---- X5: the remembered end ---------------------------------------------------------------------------------------
def test_what_a_caller_does_to_an_ends_results_changes_nobody_elses(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.sim.ignore("OUTPut CH1,OFF", 50)
    first = e.end_session(a, clean=False)
    first.clear()
    assert [r.outcome for r in e.end_session(a, clean=False)] == ["failed"]


# ---- X7: a request sent again after its result is gone --------------------------------------------------------------
def _churn(b, s) -> None:
    for i in range(_RESULTS_KEPT):
        b.engine.apply(s, b.auth(s), "CH2", volts=5 + (i % 2), op_id=f"other-{i}")


def test_an_on_sent_again_after_its_result_is_gone_is_not_done_again(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a, op_id="x")
    e.apply(a, None, "CH1", on=False)
    _churn(bench, a)
    with pytest.raises(DsoError, match="no longer kept"):
        bench.on(a, op_id="x")
    assert bench.sim.on_history("CH1") == [True, False]


@pytest.mark.parametrize("kw", [{"volts": 7}, {"volts": 7, "on": True}, {"volts": 8}])
def test_nor_is_a_setting(bench, kw):
    a = bench.session("A")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=7, op_id="x")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    _churn(bench, a)
    with pytest.raises(DsoError, match="no longer kept"):
        bench.engine.apply(a, bench.auth(a), "CH1", op_id="x", **kw)
    assert bench.sim.setting("CH1")[0] == 6 and not bench.sim.is_on("CH1")


def test_its_result_is_given_again_as_long_as_it_is_kept(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a, op_id="x")
    e.apply(a, None, "CH1", on=False)
    for i in range(_RESULTS_KEPT - 2):
        e.apply(a, bench.auth(a), "CH2", volts=5 + (i % 2), op_id=f"other-{i}")
    assert bench.on(a, op_id="x").duplicate and bench.sim.on_history("CH1") == [True, False]


def test_the_ids_of_a_session_that_goes_on_for_weeks_do_not_fill_the_memory(bench, monkeypatch):
    monkeypatch.setattr(engine, "_IDS_KEPT", 100)
    a = bench.session("A")
    for i in range(120):
        bench.engine.apply(a, bench.auth(a), "CH2", volts=5 + (i % 2), op_id=f"op-{i}")
    used = bench.engine._sessions[a].used
    assert len(used) == 100 and "op-119" in used and "op-19" not in used


# a late copy that comes after even its id is forgotten (Z10)
def _until_forgotten(b, s, monkeypatch, name: str = "later") -> None:
    monkeypatch.setattr(engine, "_IDS_KEPT", 70)
    for i in range(70):
        b.engine.apply(s, b.auth(s), "CH2", volts=5 + (i % 2), op_id=f"{name}-{i}", decided_at=time.perf_counter())


@pytest.mark.parametrize("kw", [{"volts": 30, "on": True}, {"volts": 30}])
def test_a_late_copy_is_not_done_again_even_when_its_id_is_forgotten(bench, monkeypatch, kw):
    a, then = bench.session("A"), time.perf_counter()
    bench.engine.apply(a, bench.auth(a), "CH1", op_id="x", decided_at=then, **kw)
    bench.engine.apply(a, bench.auth(a), "CH1", volts=5)
    _until_forgotten(bench, a, monkeypatch)
    assert "x" not in bench.engine._sessions[a].used
    with pytest.raises(DsoError, match="too old"):
        bench.engine.apply(a, bench.auth(a), "CH1", op_id="x", decided_at=then, **kw)
    assert bench.sim.setting("CH1")[0] == 5


def test_nor_is_a_late_copy_for_a_load(load, monkeypatch):
    monkeypatch.setattr(engine, "_IDS_KEPT", 1)
    e, a, then = load.engine, load.session("A"), time.perf_counter()
    e.apply_load(a, load.auth(a), mode="CC", level=2.0, op_id="x", decided_at=then)
    e.apply_load(a, load.auth(a), level=0.5, op_id="y", decided_at=time.perf_counter())
    for i in range(_RESULTS_KEPT):
        e.apply_load(a, load.auth(a), level=0.5, op_id=f"later-{i}", decided_at=time.perf_counter())
    with pytest.raises(DsoError, match="too old"):
        e.apply_load(a, load.auth(a), mode="CC", level=2.0, op_id="x", decided_at=then)
    assert load.sim.levels["CC"] == 0.5


def test_an_off_that_old_goes_out_but_its_settings_do_not(bench, monkeypatch):
    a, then = bench.session("A"), time.perf_counter()
    bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30, op_id="x", decided_at=then)
    bench.engine.apply(a, bench.auth(a), "CH1", volts=5, on=True)
    _until_forgotten(bench, a, monkeypatch)
    with pytest.raises(DsoError, match="too old.*it was switched off"):
        bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30, op_id="x", decided_at=then)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_an_id_used_again_by_an_off_is_not_forgotten_before_its_time(bench, monkeypatch):
    """The OFF moves the id to the newest: what is forgotten first is what was asked for first."""
    a, then = bench.session("A"), time.perf_counter()
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6, op_id="x", decided_at=then)
    _until_forgotten(bench, a, monkeypatch)
    late = time.perf_counter()
    bench.engine.apply(a, bench.auth(a), "CH1", on=False, op_id="later-0", decided_at=time.perf_counter())
    bench.engine.apply(a, bench.auth(a), "CH2", volts=6, op_id="one more", decided_at=time.perf_counter())
    assert bench.engine.apply(a, bench.auth(a), "CH1", volts=7, op_id="on its way for a while",
                              decided_at=late).output.v_set == 7


def test_a_session_of_any_length_goes_on(bench, monkeypatch):
    a = bench.session("A")
    _until_forgotten(bench, a, monkeypatch)
    _until_forgotten(bench, a, monkeypatch, "still later")
    bench.on(a, op_id="new", decided_at=time.perf_counter())
    bench.on(a, op_id="one that does not say when")
    assert bench.sim.is_on("CH1")


def test_an_off_goes_out_whatever_its_id(bench):
    e, a = bench.engine, bench.session("A")
    e.apply(a, None, "CH1", on=False, op_id="x")
    _churn(bench, a)
    bench.on(a)
    assert e.apply(a, None, "CH1", on=False, op_id="x").output.state == "off"
    assert not bench.sim.is_on("CH1")


def test_an_off_with_settings_sent_again_only_switches_off(bench):
    e, a = bench.engine, bench.session("A")
    e.apply(a, bench.auth(a), "CH1", on=False, volts=9, op_id="x")
    e.apply(a, bench.auth(a), "CH1", volts=5)
    _churn(bench, a)
    bench.on(a)
    with pytest.raises(DsoError, match="switched off"):
        e.apply(a, bench.auth(a), "CH1", on=False, volts=9, op_id="x")
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_a_safe_state_goes_out_whatever_its_id(bench):
    e, a = bench.engine, bench.session("A")
    e.apply(a, bench.auth(a), "CH1", volts=6, op_id="x")
    _churn(bench, a)
    assert not e.safe_state(a, request_id="x").failed


# an id that another request has used (Y8)
def test_an_off_goes_out_also_with_an_id_that_another_request_has_used(bench):
    e, a = bench.engine, bench.session("A")
    first = bench.on(a, op_id="x")
    assert e.apply(a, None, "CH1", on=False, op_id="x").output.state == "off"
    assert not bench.sim.is_on("CH1")
    bench.on(a, op_id="y")
    assert not e.apply(a, None, "CH1", on=False, op_id="x").duplicate       # sent again: it goes out again
    assert not bench.sim.is_on("CH1")
    again = bench.on(a, op_id="x")                                          # the id is still the first one's
    assert again.duplicate and again.view.seq == first.view.seq and not bench.sim.is_on("CH1")


def test_but_not_what_was_asked_for_with_it(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a, op_id="x")
    with pytest.raises(DsoError, match="already used.*it was switched off"):
        e.apply(a, bench.auth(a), "CH1", on=False, volts=9, op_id="x")
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_nor_what_was_asked_of_a_load_with_it(load):
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5, op_id="x")
    with pytest.raises(DsoError, match="already used.*it was switched off"):
        e.apply_load(a, load.auth(a), on=False, mode="CR", level=10, op_id="x")
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CC"


def test_a_safe_state_is_done_also_with_an_id_that_another_request_has_used(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a, op_id="x")
    stop = e.safe_state(a, request_id="x")
    assert not stop.failed and not stop.duplicate and e.view().latched and not bench.sim.is_on("CH1")
    again = e.safe_state(a, request_id="x")
    assert again.duplicate and again.revision == stop.revision              # its own resend is answered
    assert bench.on(a, op_id="x").duplicate and not bench.sim.is_on("CH1")  # and so is the first one's


def test_a_request_that_was_refused_may_be_sent_again(bench):
    e, a = bench.engine, bench.session("A")
    old = bench.auth(a)
    e.apply(bench.session("B"), None, "CH2", on=False)
    with pytest.raises(StaleDecision):
        e.apply(a, old, "CH1", on=True, op_id="x")
    bench.on(a, op_id="x")
    assert bench.sim.is_on("CH1")


# ---- X11: an ON that was never told ---------------------------------------------------------------------------------
def test_an_on_that_was_not_told_cannot_be_acknowledged(raw):
    a = raw.session("A")
    raw.times_out(a, on=True)                           # switched on, and its caller was not told so
    with pytest.raises(ValueError, match="was not told"):
        raw.engine.acknowledge_on(a, [("CH1", 1)])
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_nor_can_somebody_elses(raw):
    a, other = raw.session("A"), raw.session("B")
    got = raw.apply(a, on=True)
    with pytest.raises(ValueError, match="was not told"):
        raw.engine.acknowledge_on(other, got.on)
    raw.told(a, got)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


def test_one_good_and_one_bad_acknowledge_nothing(raw):
    a = raw.session("A")
    got = raw.apply(a, on=True)
    with pytest.raises(ValueError):
        raw.engine.acknowledge_on(a, [*got.on, ("CH2", 1)])
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_an_acknowledgement_may_come_late_and_more_than_once(raw):
    a = raw.session("A")
    first = raw.apply(a, on=True)
    raw.apply(a, on=False)
    second = raw.apply(a, on=True)
    for got in (second, first, second, first):
        raw.told(a, got)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


def test_a_restorations_ons_can_be_acknowledged(raw):
    a = raw.session("A")
    raw.told(a, raw.apply(a, on=True))
    h = raw.engine.begin_preserve(a, raw.engine.auth(a))
    raw.apply(a, volts=6)
    raw.told(a, raw.engine.finish_preserve(a, h, normal=True))
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")
