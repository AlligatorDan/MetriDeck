"""Fifth review, batch 2: a change's time is read whole or not at all, a rearm or a restoration that finishes after
its caller's time does nothing that lasts, and answers that cross on two threads never put an older view or
authorization over a newer one."""
from __future__ import annotations

import dataclasses
import inspect
import sys
import threading
import time

import pytest

from metrideck.errors import DsoError
from metrideck.outputs import engine as engine_module
from metrideck.outputs.driver import LocalBackend
from metrideck.outputs.wire import apply_from

from outputs.test_engine import Bench
from .conftest import wait_until
from .test_protected_outputs import Rig, _caught


@pytest.fixture
def rig(make_service, tmp_path):
    return Rig(make_service, tmp_path)


def _in_thread(fn):
    out: list = []
    t = threading.Thread(target=lambda: out.append(_caught(fn)), daemon=True)
    t.start()
    return t, out


# ---- N2: a change's time, all of it, or nothing is done -------------------------------------------------------
_BAD_TIMES = {
    "a deadline too large to read": lambda now: {"decided_at": now - 2, "deadline_at": 10 ** 400},
    "no decision time": lambda now: {"deadline_at": now - 1},
    "no deadline": lambda now: {"decided_at": now},
    "decided long ago, expired": lambda now: {"decided_at": now - 151, "deadline_at": now - 1},
    "decided in the future": lambda now: {"decided_at": now + 10, "deadline_at": now + 20},
    "a deadline before its decision": lambda now: {"decided_at": now, "deadline_at": now - 1},
}


@pytest.mark.parametrize("case", list(_BAD_TIMES))
def test_an_on_whose_time_cannot_be_read_whole_is_refused(rig, case):
    a = rig.client()
    try:
        fields = _BAD_TIMES[case](time.perf_counter())
        result = _caught(lambda: a._remote._request({"op": "out_apply", "channel": "CH1", "on": True,
                                                     "epoch": a.auth.epoch, "expires_in": 0.5, **fields}))
        assert isinstance(result, DsoError), result
        assert rig.sim.on_history("CH1") == []
    finally:
        a.close()


def test_an_off_whose_deadline_cannot_be_read_goes_out_alone(rig):
    a = rig.client()
    try:
        a.apply("CH1", on=True)
        before = rig.sim.setting("CH1")
        now = time.perf_counter()
        result = _caught(lambda: a._remote._request({"op": "out_apply", "channel": "CH1", "on": False, "volts": 30,
                                                     "epoch": a.auth.epoch, "expires_in": 1, "decided_at": now,
                                                     "deadline_at": 10 ** 400}, waits=True))
        assert isinstance(result, DsoError), result
        wait_until(lambda: not rig.sim.is_on("CH1"))
        assert rig.sim.setting("CH1") == before
    finally:
        a.close()


@pytest.mark.parametrize("on", [True, None, False])
def test_a_copy_of_a_request_whose_id_is_forgotten_is_not_done_again(rig, monkeypatch, on):
    """Thirteenth review, Z10: also not by a program whose request had no end in sight."""
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 70)
    a = rig.client()
    try:
        now = time.perf_counter()
        copy = {"op": "out_apply", "channel": "CH1", "on": on, "volts": 30, "epoch": "now", "decided_ago": 0.0,
                "op_id": "x", "expires_in": 1e6, "decided_at": now, "deadline_at": now + 1e6}
        first = apply_from(a._remote._request(dict(copy), waits=True)[0]["result"])
        assert rig.sim.setting("CH1")[0] == 30 and not first.duplicate
        a.apply("CH1", volts=5, op_id="lower", auth="now")
        for i in range(70):
            a.apply("CH2", volts=5 + (i % 2), op_id=f"later-{i}", auth="now")
        result = _caught(lambda: a._remote._request(dict(copy), waits=True))
        assert isinstance(result, DsoError) and "too old" in str(result), result
        assert rig.sim.setting("CH1")[0] == 5
    finally:
        a.close()


def test_an_off_that_says_it_was_decided_in_the_future_does_not_end_all_that_follows(rig, monkeypatch):
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 1)
    a = rig.client()
    try:
        now = time.perf_counter()
        _caught(lambda: a._remote._request({"op": "out_apply", "channel": "CH1", "on": False, "op_id": "x",
                                            "expires_in": 5, "decided_at": now + 1e6, "deadline_at": now + 1e6},
                                           waits=True))
        for i in range(3):
            a.apply("CH1", volts=5 + i, op_id=f"later-{i}", auth="now")
        assert rig.sim.setting("CH1")[0] == 7
    finally:
        a.close()


def test_nor_is_a_copy_for_a_load(make_service, tmp_path, monkeypatch):
    seen = {}
    real = engine_module.OutputEngine.submit_apply_load
    monkeypatch.setattr(engine_module.OutputEngine, "submit_apply_load",
                        lambda self, *a, **kw: (seen.update(kw), real(self, *a, **kw))[1])
    rig = Rig(make_service, tmp_path, "siglent-sdl1020x")
    a = rig.client()
    try:
        before = time.perf_counter()
        a.apply_load(mode="CC", level=0.5, op_id="x")
        assert before <= seen["decided_at"] <= time.perf_counter()
    finally:
        a.close()


def test_a_change_with_its_whole_time_still_goes_out(rig):
    a = rig.client()
    try:
        now = time.perf_counter()
        a._remote._request({"op": "out_apply", "channel": "CH1", "on": True, "epoch": a.auth.epoch,
                            "expires_in": 5, "decided_at": now, "deadline_at": now + 5})
        assert rig.sim.is_on("CH1")
    finally:
        a.close()


# ---- N3: a rearm whose time ran out while it waited ------------------------------------------------------------
def test_a_rearm_whose_time_ran_out_while_it_waited_enables_nothing(rig, monkeypatch):
    a = rig.client("A", deadline_s=0.15)
    e = rig.slot.engine
    stop = a.safe_state()
    a.acknowledge_off("CH3")
    inside, real = threading.Event(), e.rearm

    def entered(*args, **kw):
        inside.set()
        return real(*args, **kw)
    monkeypatch.setattr(e, "rearm", entered)
    try:
        with e._persist_lock:
            t, out = _in_thread(lambda: a.rearm(stop.revision))
            assert inside.wait(2)
            t.join(2)
            assert out and isinstance(out[0], DsoError)
        wait_until(lambda: a.session not in e._sessions, timeout=5)
        assert e.view().latched
    finally:
        a.abort()


# ---- N11: a restoration finished after its time ------------------------------------------------------------------
def test_a_restoration_that_finishes_after_its_time_switches_back_off(rig, monkeypatch):
    a = rig.client("A", deadline_s=0.4, keep_outputs_on=True)
    e = rig.slot.engine
    a.apply("CH1", on=True)
    handle = a.begin_preserve()
    a.apply("CH1", volts=6)
    inside, gate, held = threading.Event(), threading.Event(), threading.Event()
    real_finish, real_record = e.finish_preserve, e._on_state

    def entered(*args, **kw):
        inside.set()
        return real_finish(*args, **kw)

    def record(records, latch):
        if (not held.is_set() and rig.sim.is_on("CH1")
                and any(r["channel"] == "CH1" and not r["uncertain"] for r in records)):
            held.set()
            gate.wait(5)            # the last record before it says done, until its caller has left
        return real_record(records, latch)
    monkeypatch.setattr(e, "finish_preserve", entered)
    monkeypatch.setattr(e, "_on_state", record)
    try:
        with e._lock:               # it waits for the engine first: that counts against its time too
            t, out = _in_thread(lambda: a.finish_preserve(handle, normal=True))
            assert inside.wait(2)
            time.sleep(0.2)
        t.join(2)
        assert out and isinstance(out[0], DsoError)
        a.abort()                   # its program has left (whichever side said the time was up first)
        time.sleep(0.05)
        gate.set()
        wait_until(lambda: a.session not in e._sessions, timeout=5)
        wait_until(lambda: not rig.sim.is_on("CH1"), timeout=5)
    finally:
        gate.set()
        a.abort()


# ---- N5: two threads, one view ------------------------------------------------------------------------------------
def _assign_line(cls) -> int:
    lines, first = inspect.getsourcelines(cls._seen)
    return first + next(i for i, line in enumerate(lines) if "self.last_view = view" in line)


def _crossing(backend) -> None:
    """One thread has decided to take an older view and is about to; another takes a newer one meanwhile."""
    old = backend.last_view
    new = dataclasses.replace(old, seq=old.seq + 10, epoch=old.epoch + 1)
    line, code = _assign_line(type(backend)), type(backend)._seen.__code__
    inside, gate = threading.Event(), threading.Event()

    def pause(frame, event, _arg):
        if event == "line" and frame.f_code is code and frame.f_lineno == line:
            inside.set()
            gate.wait(5)
        return pause

    def older():
        sys.settrace(pause)
        try:
            backend._seen(old)
        finally:
            sys.settrace(None)
    t1 = threading.Thread(target=older, daemon=True)
    t1.start()
    assert inside.wait(2)
    t2, _ = _in_thread(lambda: backend._seen(new))
    t2.join(0.3)
    gate.set()
    t1.join(2)
    t2.join(2)
    assert backend.last_view.seq == new.seq
    assert backend.auth.epoch == new.epoch


def test_views_crossing_on_two_threads_keep_the_newest_through_the_service(rig):
    a = rig.client()
    try:
        _crossing(a)
    finally:
        a.close()


def test_views_crossing_on_two_threads_keep_the_newest_in_process():
    bench = Bench()
    backend = LocalBackend(bench.engine, name="A", owns_engine=False)
    try:
        _crossing(backend)
    finally:
        bench.engine.close()


def test_a_late_rearm_answer_does_not_take_back_a_newer_authorization(rig):
    a = rig.client()
    stop = a.safe_state()
    a.acknowledge_off("CH3")
    real, inside, gate = rig.service._ops["out_rearm"], threading.Event(), threading.Event()

    def late(*args):
        reply = real(*args)
        inside.set()
        gate.wait(5)
        return reply
    rig.service._ops["out_rearm"] = late
    try:
        t, out = _in_thread(lambda: a.rearm(stop.revision))
        assert inside.wait(3)
        a.safe_state()                          # a second one, seen on the urgent connection
        newest = a.last_view.epoch
        gate.set()
        t.join(3)
        assert a.auth.epoch == newest == a.last_view.epoch
    finally:
        gate.set()
        rig.service._ops["out_rearm"] = real
        a.close()


def test_a_late_rearm_answer_does_not_take_back_a_newer_authorization_in_process(monkeypatch):
    bench = Bench()
    backend = LocalBackend(bench.engine, name="A", owns_engine=False)
    other = bench.session("B")
    stop = backend.safe_state()
    backend.acknowledge_off("CH3")
    real = bench.engine.rearm

    def late(*args, **kw):
        auth = real(*args, **kw)
        bench.engine.safe_state(other)           # meanwhile, a second Safe State
        backend.view()                           # seen by another thread of the same program
        return auth
    monkeypatch.setattr(bench.engine, "rearm", late)
    try:
        backend.rearm(stop.revision)
        assert backend.auth.epoch == backend.last_view.epoch
    finally:
        bench.engine.close()


def test_a_late_override_answer_does_not_take_back_a_newer_authorization(monkeypatch):
    bench = Bench()
    backend = LocalBackend(bench.engine, name="A", owns_engine=False)
    other = bench.session("B")
    bench.on(other)
    view = backend.view()
    real = bench.engine.override

    def late(*args, **kw):
        result = real(*args, **kw)
        bench.engine.safe_state(other)
        backend.view()
        return result
    monkeypatch.setattr(bench.engine, "override", late)
    try:
        backend.override(expected_controller=view.controller, expected_epoch=view.epoch)
        assert backend.auth.epoch == backend.last_view.epoch
    finally:
        bench.engine.close()


# ---- sixth review, R9: an Override has a deadline of its own ---------------------------------------------------
def test_an_override_that_waited_past_its_deadline_to_be_admitted_changes_nothing(rig):
    a, b = rig.client("A"), rig.client("B", deadline_s=0.15)
    e = rig.slot.engine
    try:
        a.apply("CH1", on=True)
        v = b.view()
        with e._lock:
            t, out = _in_thread(lambda: b.override(expected_controller=v.controller, expected_epoch=v.epoch))
            t.join(5)
            assert isinstance(out[0], Exception), out[0]
        time.sleep(0.3)
        assert rig.sim.is_on("CH1")
        assert e.view().controller == a.session
    finally:
        a.close()
        b.abort()
