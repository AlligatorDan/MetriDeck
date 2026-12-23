"""Decisions and answers that are under way, to a supply through the service: a decision is as old as when it was
taken, a request has until its program stops waiting, and an answer that comes late never puts an older view or
authorization over a newer one. (The last also for the engine in the same process, whose backend does the same.)"""
from __future__ import annotations

import dataclasses
import inspect
import sys
import threading
import time
from contextlib import nullcontext

import pytest

import metrideck.service.client as service_client
import metrideck.service.server as service_server
from metrideck.errors import StaleDecision
from metrideck.outputs.driver import LocalBackend

from outputs.rig import Bench, Pause, caught, in_thread
from .conftest import wait_until
from .supply_rig import expired, refused, request


# ---- how old a decision is -----------------------------------------------------------------------------
@pytest.mark.parametrize("where", ["behind another call", "behind its connection", "as it is sent"])
def test_a_decision_held_up_on_its_way_is_stale_if_somebody_switched_off_meanwhile(supply, monkeypatch, where):
    """The age of a decision "now" covers every wait before it reaches the service, the socket's too."""
    a, b = supply.client("A"), supply.client("B")
    sent, real = Pause(), service_client.send_msg

    def held(sock, header, payload=b""):
        if header.get("op") == "out_apply" and header.get("on") is True:
            sent()
        return real(sock, header, payload)
    busy = nullcontext()
    if where == "as it is sent":
        monkeypatch.setattr(service_client, "send_msg", held)
    else:
        busy = a._normal if where == "behind another call" else a._remote._lock
    with busy:
        t, out = in_thread(lambda: a.apply("CH1", on=True, auth="now"))
        if where == "as it is sent":
            assert sent.inside.wait(5)
        elif where == "behind its connection":
            wait_until(lambda: a._remote._in_flight, timeout=5)
        else:
            time.sleep(0.2)
        b.apply("CH1", on=False)
        time.sleep(0.05)
    sent.go.set()
    t.join(10)
    assert isinstance(out[0], StaleDecision) and not supply.sim.is_on("CH1"), out


# ---- how long a request has ----------------------------------------------------------------------------
def test_an_urgent_request_the_service_does_not_answer_gives_up_at_its_deadline(supply):
    d = supply.driver()
    d._backend.deadline_s = 0.5
    with supply.held("out_safe_state") as service:
        t, out = in_thread(d.urgent_off)
        assert service.inside.wait(5)
        t.join(3)
        assert not t.is_alive(), "the urgent request waited past its deadline"
        refused(out[0], "0.5 s")


def test_a_program_waits_until_the_deadline_it_named(supply, monkeypatch):
    """On Windows `time.monotonic` ticks every 15.6 ms (here: 0.17 s, and the request starts just before a tick). A
    program that went by it gave up before the deadline that it had sent with its request, and the service still
    carried the request out."""
    a, sent, send, now = supply.client("A"), {}, service_client.send_msg, time.perf_counter
    a.deadline_s = 0.5
    monkeypatch.setattr(service_client, "send_msg", lambda sock, header, *rest: (sent.update(header),
                                                                                send(sock, header, *rest))[1])
    with supply.held("out_status"):
        start = now()
        monkeypatch.setattr(service_client.time, "monotonic", lambda: (now() - start + 0.153) // 0.17 * 0.17)
        refused(caught(a.status), "0.5 s")
        assert now() >= sent["deadline_at"]


def test_a_request_that_cannot_get_the_connection_gives_up_without_sending_it(supply):
    a = supply.client("A", gives_up_after=0.3)
    with a._normal:
        t, out = in_thread(lambda: a.apply("CH1", on=True))
        t.join(3)
        assert not t.is_alive()
    refused(out[0], "not sent")
    assert not supply.sim.is_on("CH1")


def test_a_change_whose_program_stopped_waiting_does_not_go_out(supply):
    a, b = supply.client("A", gives_up_after=0.2), supply.client("B")
    instrument = supply.paused_at("SYSTem:STATus?")
    t, _ = in_thread(b.status)
    assert instrument.inside.wait(5)
    refused(caught(lambda: a.apply("CH1", on=True)))
    instrument.go.set()
    t.join(5)
    b.status()                  # queued after A's change: once it is answered, A's change has been dealt with
    assert supply.sim.on_history("CH1") == []


def test_an_on_held_up_before_it_arrived_is_not_done_after_its_program_gave_up(supply, monkeypatch):
    """The time on the way to the service counts against the deadline, not only the time after."""
    a = supply.client("A", keep_outputs_on=True)
    arrives, real = Pause(), service_server.recv_msg

    def held(*args, **kw):
        message = real(*args, **kw)
        if message[0].get("op") == "out_apply":
            arrives()
        return message
    monkeypatch.setattr(service_server, "recv_msg", held)
    a.view()
    a.deadline_s = 0.3
    t, out = in_thread(lambda: a.apply("CH1", on=True, auth="now"))
    assert arrives.inside.wait(5)
    t.join(5)
    refused(out[0])
    time.sleep(0.35)
    arrives.go.set()
    supply.forgotten(a)
    assert supply.sim.on_history("CH1") == []


def test_an_expired_rearm_or_confirmation_is_refused(supply):
    c = supply.client("A")
    c.apply("CH3", on=False)
    stop, v = c.safe_state(), c.view()
    for op, fields in (("out_rearm", {"revision": stop.revision}),
                       ("out_acknowledge_off", {"channel": "CH3", "generation": v.output("CH3").off_generation})):
        refused(request(c, op, expected_incarnation=v.incarnation, **expired(), **fields), "time")
    v = c.view()
    assert v.latched and v.output("CH3").needs_off


def test_a_rearm_whose_time_ran_out_while_it_waited_enables_nothing(supply, monkeypatch):
    a, e = supply.client("A"), supply.engine
    stop = a.safe_state()
    a.acknowledge_off("CH3")
    inside, real = threading.Event(), e.rearm
    monkeypatch.setattr(e, "rearm", lambda *args, **kw: (inside.set(), real(*args, **kw))[1])
    a.deadline_s = 0.3
    with e._persist_lock:
        t, out = in_thread(lambda: a.rearm(stop.revision))
        assert inside.wait(2)
        t.join(2)
        refused(out[0])
    supply.forgotten(a)
    assert e.view().latched


def test_an_override_that_waited_past_its_deadline_to_be_admitted_changes_nothing(supply):
    a, b, e = supply.client("A"), supply.client("B"), supply.engine
    a.apply("CH1", on=True)
    v = b.view()
    b.deadline_s = 0.15
    with e._lock:
        t, out = in_thread(lambda: b.override(expected_controller=v.controller, expected_epoch=v.epoch))
        t.join(5)
        assert isinstance(out[0], Exception), out[0]
    time.sleep(0.3)
    assert supply.sim.is_on("CH1") and e.view().controller == a.session


# ---- answers that come late ----------------------------------------------------------------------------
@pytest.mark.parametrize("rearmed_by", ["itself", "another program"])
def test_a_late_safe_state_answer_does_not_replace_a_newer_view(supply, rearmed_by):
    d, b = supply.driver(), supply.client("B")
    a = d._backend
    with supply.held("out_safe_state", after=True) as answer:
        t, _ = in_thread(d.safe_state)
        assert answer.inside.wait(5)
        who = d if rearmed_by == "itself" else b
        v = who.view()
        who.acknowledge_off("CH3")
        who.rearm(v.stop_revision, incarnation=v.incarnation)
        if rearmed_by == "itself":
            d.set_output("CH1", True)
        else:
            a.apply("CH1", on=True, auth="now", renew=True)     # what it says comes with the view it was taken in
        answer.go.set()
        t.join(5)
    assert supply.sim.is_on("CH1")
    assert d.output_state("CH1").on is True and a.last_view.output("CH1").state == "on"


def test_a_late_rearm_answer_does_not_take_back_a_newer_authorization(supply):
    a = supply.client()
    stop = a.safe_state()
    a.acknowledge_off("CH3")
    with supply.held("out_rearm", after=True) as answer:
        t, _ = in_thread(lambda: a.rearm(stop.revision))
        assert answer.inside.wait(3)
        a.safe_state()                          # a second one, seen on the urgent connection
        newest = a.last_view.epoch
        answer.go.set()
        t.join(3)
    assert a.auth.epoch == newest == a.last_view.epoch


@pytest.fixture
def local():
    """(the engine in this process, a program's backend on it)"""
    bench = Bench()
    yield bench, LocalBackend(bench.engine, name="A", owns_engine=False)
    bench.engine.close()


@pytest.mark.parametrize("op", ["rearm", "override"])
def test_nor_does_one_in_the_same_process(local, monkeypatch, op):
    bench, backend = local
    other, real = bench.session("B"), getattr(bench.engine, op)
    if op == "rearm":
        stop = backend.safe_state()
        backend.acknowledge_off("CH3")
    else:
        bench.on(other)
    view = backend.view()

    def late(*args, **kw):
        result = real(*args, **kw)
        bench.engine.safe_state(other)          # meanwhile, a (second) Safe State
        backend.view()                          # seen by another thread of the same program
        return result
    monkeypatch.setattr(bench.engine, op, late)
    if op == "rearm":
        backend.rearm(stop.revision)
    else:
        backend.override(expected_controller=view.controller, expected_epoch=view.epoch)
    assert backend.auth.epoch == backend.last_view.epoch


@pytest.mark.parametrize("through", ["the service", "this process"])
def test_views_crossing_on_two_threads_keep_the_newest(request, through):
    """One thread has decided to take an older view and is about to; another takes a newer one meanwhile."""
    if through == "the service":
        backend = request.getfixturevalue("supply").client()
    else:
        _, backend = request.getfixturevalue("local")
    old = backend.last_view
    new = dataclasses.replace(old, seq=old.seq + 10, epoch=old.epoch + 1)
    seen = type(backend)._seen
    lines, first = inspect.getsourcelines(seen)
    line = first + next(i for i, text in enumerate(lines) if "self.last_view = view" in text)
    taken = Pause()

    def pause(frame, event, _arg):
        if event == "line" and frame.f_code is seen.__code__ and frame.f_lineno == line:
            taken()
        return pause

    def older():
        sys.settrace(pause)
        try:
            backend._seen(old)
        finally:
            sys.settrace(None)
    t1, _ = in_thread(older)
    assert taken.inside.wait(2)
    t2, _ = in_thread(lambda: backend._seen(new))
    t2.join(0.3)
    taken.go.set()
    t1.join(2)
    t2.join(2)
    assert backend.last_view.seq == new.seq and backend.auth.epoch == new.epoch
