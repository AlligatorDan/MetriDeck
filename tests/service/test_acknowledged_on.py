"""V6: through the service, an ON is left on after its program only if the program's side received the answer that
said so, and said so in turn (`out_told`). Lost on the way there, or back, nothing stays on that a program was told
had failed."""
from __future__ import annotations

import logging
import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, Interrupted
from metrideck.outputs import client as client_module
from metrideck.outputs import wire

from .conftest import call, connect, hello_header, wait_until
from .test_protected_outputs import Rig


@pytest.fixture
def rig(make_service, tmp_path):
    return Rig(make_service, tmp_path)


@pytest.fixture
def load(make_service, tmp_path):
    return Rig(make_service, tmp_path, "siglent-sdl1020x")


def _instead(rig, op: str, fn) -> None:
    """`fn(real, conn, header, payload)` handles `op` from now on."""
    real = rig.service._ops[op]
    rig.service._ops[op] = lambda conn, h, payload: fn(real, conn, h, payload)


def _lose_the_answer(rig, op: str, c) -> None:
    """The service does `op`, and its program has given up by the time it answers."""
    def handle(real, conn, h, payload):
        out = real(conn, h, payload)
        wait_until(lambda: c.lost, timeout=10)
        return out
    _instead(rig, op, handle)


def _gone(rig, c) -> None:
    c.abort()
    rig.settled()


def _bring_on(c, how: str):
    """Each of the operations that can answer that something is on, right up to that one: (op, the call)."""
    if how == "apply":
        return "out_apply", lambda: c.apply("CH1", on=True)
    if how == "apply_load":
        return "out_apply_load", lambda: c.apply_load(on=True)
    c.apply("CH1", on=True)
    h = c.begin_preserve()
    c.apply("CH2", volts=6)
    return "out_finish_preserve", lambda: c.finish_preserve(h, normal=True)


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize("how", ["apply", "apply_load", "finish_preserve"])
def test_an_on_whose_answer_was_lost_goes_off(rig, load, how, keep):
    r = load if how == "apply_load" else rig
    ch = LOAD_INPUT if how == "apply_load" else "CH1"
    c = r.client("A", keep_outputs_on=keep, deadline_s=1.0)
    op, bring_on = _bring_on(c, how)
    _lose_the_answer(r, op, c)
    with pytest.raises(DsoError):
        bring_on()
    _gone(r, c)
    assert r.sim.on_history(ch)[-1] is False, r.sim.on_history(ch)
    assert r.records() == {}


@pytest.mark.parametrize("how", ["apply", "apply_load", "finish_preserve"])
def test_an_on_whose_answer_arrived_is_kept_when_its_program_dies(rig, load, how):
    r = load if how == "apply_load" else rig
    c = r.client("A", keep_outputs_on=True)
    _bring_on(c, how)[1]()
    _gone(r, c)
    assert r.sim.is_on(LOAD_INPUT if how == "apply_load" else "CH1")


@pytest.mark.parametrize("arrived", [True, False])
def test_an_acknowledgement_that_is_not_answered_still_gives_the_program_its_result(rig, caplog, arrived):
    """The program must not hear that an ON failed which may be left on. If the acknowledgement did not arrive, it
    goes off: the connection was lost at that moment."""
    c = rig.client("A", keep_outputs_on=True)

    def cut(real, conn, h, payload):
        if arrived:
            real(conn, h, payload)
        raise ConnectionResetError("cut")               # the service's side of the connection ends here
    _instead(rig, "out_told", lambda *a: _drop(rig, a[1], lambda: cut(*a)))
    with caplog.at_level(logging.WARNING, logger="metrideck.outputs.client"):
        result = c.apply("CH1", on=True)
    assert result.output.state == "on"
    assert c.lost and any("CH1" in m for m in caplog.messages)
    _gone(rig, c)
    assert rig.sim.is_on("CH1") is arrived


def _drop(rig, conn, fn):
    """The connection of `conn` ends without an answer."""
    try:
        fn()
    except ConnectionResetError:
        pass
    rig.service._close_sock(conn.sock)
    return {"ok": True}, b""


def test_an_acknowledgement_has_its_own_short_time(rig, monkeypatch):
    monkeypatch.setattr(client_module, "TOLD_AT_LEAST_S", 0.2)
    monkeypatch.setattr(client_module, "TOLD_AT_MOST_S", 0.3)
    c = rig.client("A")                                 # 150 s for a request
    go = threading.Event()
    _instead(rig, "out_told", lambda real, *a: (go.wait(10), real(*a))[1])
    out = []
    t = threading.Thread(target=lambda: out.append(c.apply("CH1", on=True)), daemon=True)
    t.start()
    t.join(5)
    try:
        assert out and out[0].output.state == "on" and c.lost
    finally:
        go.set()
    _gone(rig, c)
    assert not rig.sim.is_on("CH1")


@pytest.mark.parametrize("left, given", [(-0.5, 1.0), (0.2, 1.0), (2.5, 2.5), (100.0, 5.0)])
def test_it_takes_at_most_a_second_more_than_the_request_had(rig, monkeypatch, left, given):
    c, limits = rig.client("A"), []
    real = c._remote._request

    def request(header, *args, **kw):
        limits.append((header["op"], kw.get("total_s")))
        return real(header, *args, **kw)
    monkeypatch.setattr(c._remote, "_request", request)
    result = rig.slot.engine.apply(c.session, rig.slot.engine.auth(c.session), "CH1", on=True)
    c._acknowledge(c._remote, result.on, left)
    assert limits == [("out_told", given)]


def test_a_service_that_is_stopping_says_the_on_is_not_left_on(rig):
    c = rig.client("A", keep_outputs_on=True)
    engine = rig.slot.engine

    def stopping(real, conn, h, payload):
        engine.end_all_sessions(timeout=10)
        return real(conn, h, payload)
    _instead(rig, "out_told", stopping)
    with pytest.raises(Interrupted, match="not left on"):
        c.apply("CH1", on=True)
    assert not rig.sim.is_on("CH1")
    _gone(rig, c)


def test_a_close_from_another_thread_does_not_overtake_the_acknowledgement(rig):
    c = rig.client("A")
    told, closing = threading.Event(), []

    def handle(real, conn, h, payload):
        t = threading.Thread(target=lambda: closing.append(c.close()), daemon=True)
        t.start()
        t.join(0.3)                                     # it waits its turn
        told.set()
        closing.append(t)
        return real(conn, h, payload)
    _instead(rig, "out_told", handle)
    assert c.apply("CH1", on=True).output.state == "on"
    assert told.is_set()
    closing[0].join(10)
    assert rig.sim.is_on("CH1"), rig.sim.on_history("CH1")
    rig.settled()


def test_a_change_that_switches_nothing_on_is_not_acknowledged(rig):
    c = rig.client("A")
    asked = []
    _instead(rig, "out_told", lambda real, *a: (asked.append([ch for ch, _gen in a[1]["on"]]), real(*a))[1])
    try:
        c.apply("CH1", volts=6)
        c.apply("CH1", on=False)
        c.status()
        assert asked == []
        c.apply("CH1", on=True)
        assert asked == [["CH1"]]
    finally:
        c.close()


def test_the_one_before_this_contract_is_refused_both_ways(rig, monkeypatch):
    s = connect(rig.endpoint)
    try:
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=4))
        assert not reply["ok"] and "protected_outputs/5" in reply["message"]
    finally:
        s.close()
    assert wire.PROTECTED_VERSION == 5


@pytest.mark.parametrize("on", [None, "CH1", [["CH1"]], [["CH1", "1"]], [["CH1", True]], [["CH1", 1, 2]], [[1, 1]],
                                {"CH1": 1}, [["CH1", 99]], [["CH9", 1]]])
def test_an_acknowledgement_that_makes_no_sense_is_refused(rig, on):
    s = connect(rig.endpoint)
    try:
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1",
                                        protected_outputs=wire.PROTECTED_VERSION))
        assert reply["ok"], reply
        reply, _ = call(s, {"op": "out_told", "on": on})
        assert not reply["ok"], reply
    finally:
        s.close()
