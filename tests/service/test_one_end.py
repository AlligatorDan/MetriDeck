"""Tenth review (V2), through the service: a program's end has one outcome, given to whoever closes, and closes again."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import DsoError
from metrideck.outputs.driver import SupplyDriver

from .conftest import wait_until
from .test_protected_outputs import Rig

OFF1 = "OUTPut CH1,OFF"


@pytest.fixture
def rig(make_service, tmp_path):
    return Rig(make_service, tmp_path)


def _hold_off(rig):
    entered, go = threading.Event(), threading.Event()

    def hook(cmd, _conn):
        if cmd == OFF1 and not entered.is_set():
            entered.set()
            go.wait(5)
    rig.sim.hook = hook
    return entered, go


def _close(c, out: dict, i: int) -> threading.Thread:
    def close() -> None:
        try:
            out[i] = c.close(clean=False)
        except Exception as exc:  # noqa: BLE001
            out[i] = exc
    t = threading.Thread(target=close, daemon=True)
    t.start()
    return t


def test_closing_again_says_what_the_first_close_said(rig):
    c = rig.client("A")
    c.apply("CH1", on=True)
    rig.sim.ignore(OFF1, 10)
    first = c.close(clean=False)
    assert [(r.channel, r.outcome) for r in first] == [("CH1", "failed")]
    assert c.close() == first


def test_closing_from_a_second_thread_waits_for_the_first(rig):
    c, out = rig.client("A"), {}
    c.apply("CH1", on=True)
    rig.sim.ignore(OFF1, 10)
    entered, go = _hold_off(rig)
    threads = [_close(c, out, 0)]
    assert entered.wait(5)
    threads.append(_close(c, out, 1))
    threads[1].join(0.2)
    assert not out, "the second said something while the first was under way"
    go.set()
    for t in threads:
        t.join(10)
    assert [(r.channel, r.outcome) for r in out[0]] == [("CH1", "failed")] and out[1] == out[0]


def test_a_close_that_timed_out_times_out_again(rig):
    c = rig.client("A", deadline_s=1.0)
    c.apply("CH1", on=True)
    entered, go = _hold_off(rig)
    try:
        for _ in range(2):
            with pytest.raises(DsoError):
                c.close(clean=False)
        assert entered.is_set()
    finally:
        go.set()


def test_a_client_that_was_dropped_closes_without_a_word(rig):
    c = rig.client("A")
    c.apply("CH1", on=True)
    c.abort()
    assert c.close() == []


@pytest.mark.parametrize("side", ["client", "driver"])
def test_dropping_waits_for_nothing(rig, side):
    """It is a crash: not even the close under way holds it up, which then says that it does not know."""
    c, out = rig.client("A"), {}
    c.apply("CH1", on=True)
    if side == "driver":
        c = SupplyDriver(rig.profile, c)
        c.abort = c.abandon
    entered, go = _hold_off(rig)
    t = _close(c, out, 0)
    assert entered.wait(5)
    t0 = time.perf_counter()
    c.abort()
    assert time.perf_counter() - t0 < 1
    t.join(5)
    assert isinstance(out[0], DsoError), out
    with pytest.raises(DsoError):
        c.close()
    go.set()
    wait_until(lambda: not rig.sim.is_on("CH1"), timeout=5)


def test_a_block_that_closed_itself_ends_with_its_own_exception(rig):
    c = rig.client("A", deadline_s=1.0)
    c.apply("CH1", on=True)
    _entered, go = _hold_off(rig)
    try:
        with pytest.raises(ZeroDivisionError):
            with c:
                with pytest.raises(DsoError):
                    c.close(clean=False)
                raise ZeroDivisionError
    finally:
        go.set()
