import threading
import time

import pytest

from hantek_dso2000.errors import DsoError, Preempted, ScopeBusy
from hantek_dso2000.service.broker import Broker, ClientInfo

T = 2.0


def mk(id_, name="pytest", pid=4120, kind="client", share=False):
    return ClientInfo(id=id_, name=name, pid=pid, kind=kind, share=share)


class Rec:
    def __init__(self):
        self.calls = []

    def __call__(self, c, abnormal):
        self.calls.append((c, abnormal))


def spawn(fn):
    """Run fn in a thread; returns (thread, done_event, result dict)."""
    res = {}
    done = threading.Event()

    def run():
        try:
            res["value"] = fn()
        except BaseException as e:  # noqa: BLE001
            res["error"] = e
        finally:
            done.set()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, done, res


def wait_queued(b, n):
    deadline = time.monotonic() + T
    while len(b.waiting) < n:
        assert time.monotonic() < deadline, "waiter never queued"
        time.sleep(0.001)


def test_clientinfo_basics():
    assert mk(1).lifetime is True
    assert mk(1, share=True).lifetime is False
    assert mk(1, kind="gui").lifetime is False
    assert mk(1).public() == {"id": 1, "name": "pytest", "pid": 4120, "kind": "client", "share": False}


def test_free_scope_granted_at_once():
    rec = Rec()
    b = Broker(cleanup=rec)
    a = mk(1)
    b.acquire(a)
    assert b.holder is a
    assert b.since is not None
    b.release(a)
    assert b.holder is None
    assert b.since is None
    assert rec.calls == [(a, False)]


def test_reentrant_acquire_needs_matching_releases():
    rec = Rec()
    b = Broker(cleanup=rec)
    a = mk(1)
    b.acquire(a)
    b.acquire(a)
    b.release(a)
    assert b.holder is a
    assert rec.calls == []
    b.release(a)
    assert b.holder is None
    assert rec.calls == [(a, False)]


def test_client_waiter_beats_earlier_gui_waiter():
    b = Broker()
    a, g, c = mk(1), mk(2, "Scope Desk", 77, "gui"), mk(3)
    b.acquire(a)
    tg, dg, _ = spawn(lambda: b.acquire(g))
    wait_queued(b, 1)
    tc, dc, _ = spawn(lambda: b.acquire(c))
    wait_queued(b, 2)
    assert b.waiting == [g, c] or b.waiting == [c, g]
    b.release(a)
    assert dc.wait(T)
    assert b.holder is c
    assert not dg.is_set()
    b.release(c)
    assert dg.wait(T)
    assert b.holder is g
    tg.join(T)
    tc.join(T)


def test_clients_first_come_first_served():
    b = Broker()
    a, c1, c2 = mk(1), mk(2), mk(3)
    b.acquire(a)
    t1, d1, _ = spawn(lambda: b.acquire(c1))
    wait_queued(b, 1)
    t2, d2, _ = spawn(lambda: b.acquire(c2))
    wait_queued(b, 2)
    assert b.waiting == [c1, c2]
    b.release(a)
    assert d1.wait(T)
    assert b.holder is c1
    assert not d2.is_set()
    b.release(c1)
    assert d2.wait(T)
    assert b.holder is c2
    t1.join(T)
    t2.join(T)


def test_wait_timeout_raises_scope_busy_naming_holder():
    b = Broker()
    a, x = mk(1), mk(2, "other", 5)
    b.acquire(a)
    with pytest.raises(ScopeBusy) as ei:
        b.acquire(x, wait_s=0.1)
    assert "pytest (PID 4120)" in str(ei.value)
    assert ei.value.holder["pid"] == 4120
    assert b.waiting == []
    assert b.holder is a


def test_on_wait_called_once_with_holder():
    b = Broker()
    a, x = mk(1), mk(2, "other", 5)
    seen = []
    b.acquire(a)
    t, d, res = spawn(lambda: b.acquire(x, on_wait=seen.append))
    wait_queued(b, 1)
    b.release(a)
    assert d.wait(T)
    t.join(T)
    assert "error" not in res
    assert seen == [a]


def test_on_wait_not_called_when_free():
    b = Broker()
    seen = []
    b.acquire(mk(1), on_wait=seen.append)
    assert seen == []


def test_drop_of_waiter_leaves_queue():
    b = Broker()
    a, x = mk(1), mk(2)
    b.acquire(a)
    t, d, res = spawn(lambda: b.acquire(x))
    wait_queued(b, 1)
    b.drop(x)
    assert d.wait(T)
    t.join(T)
    assert isinstance(res["error"], DsoError)
    assert "connection closed" in str(res["error"])
    assert b.waiting == []
    b.release(a)
    assert b.holder is None


def test_drop_of_holder_cleans_up_abnormally_then_grants():
    order = []

    def cleanup(c, abnormal):
        order.append(("cleanup", c, abnormal))

    b = Broker(cleanup=cleanup)
    a, c = mk(1), mk(2)
    b.acquire(a)

    def acq():
        b.acquire(c)
        order.append(("granted", c))

    t, d, _ = spawn(acq)
    wait_queued(b, 1)
    b.drop(a)
    assert d.wait(T)
    t.join(T)
    assert order == [("cleanup", a, True), ("granted", c)]
    assert b.holder is c


def test_drop_of_idle_client_is_harmless():
    rec = Rec()
    b = Broker(cleanup=rec)
    b.drop(mk(1))
    assert rec.calls == []


def test_close_cancels_the_waiters_and_refuses_grants():
    """The service is stopping: the queue is cancelled and nobody is handed the scope any more."""
    b = Broker()
    a, x = mk(1), mk(2)
    b.acquire(a)
    t, d, res = spawn(lambda: b.acquire(x))
    wait_queued(b, 1)
    b.close()
    assert d.wait(T)
    t.join(T)
    assert isinstance(res["error"], DsoError)
    assert "stopping" in str(res["error"])
    assert b.waiting == []
    b.release(a)                              # the holder lets go: nobody may be granted the scope
    assert b.holder is None
    assert b.waiting == []


def test_acquire_after_close_is_refused():
    b = Broker()
    b.close()
    with pytest.raises(DsoError) as ei:
        b.acquire(mk(1))
    assert "stopping" in str(ei.value)


def test_revoked_entry_is_pruned_when_the_client_ends():
    """The pre-emption record must not keep the client (and its dict) alive for ever."""
    b = Broker()
    a, g = mk(1), mk(2, "Scope Desk", 77, "gui")
    b.acquire(a)
    assert b.revoke(g) is a
    assert len(b._revoked) == 1
    b.drop(a)                                 # the pre-empted client's connection ends
    assert b._revoked == {}


def test_revoked_client_is_still_preempted_while_it_is_connected():
    b = Broker()
    a, g = mk(1), mk(2, "Scope Desk", 77, "gui")
    b.acquire(a)
    b.revoke(g)
    with pytest.raises(Preempted):
        b.check(a)


def test_revoke_is_permanent():
    rec = Rec()
    b = Broker(cleanup=rec)
    a, g = mk(1), mk(2, "Scope Desk", 77, "gui")
    b.acquire(a)
    assert b.revoke(g) is a
    assert rec.calls == [(a, True)]
    for fn in (lambda: b.check(a), lambda: b.acquire(a)):
        with pytest.raises(Preempted) as ei:
            fn()
        assert str(ei.value) == "pre-empted by Scope Desk (PID 77)"
        assert ei.value.by["pid"] == 77
    assert b.holder is g                 # the overrider holds the scope now


def test_revoke_grants_next_waiter_after_cleanup():
    order = []
    b = Broker(cleanup=lambda c, ab: order.append(("cleanup", c, ab)))
    a, g, w = mk(1), mk(2, "Scope Desk", 77, "gui"), mk(3)
    b.acquire(a)

    def acq():
        b.acquire(w)
        order.append(("granted", w))

    t, d, _ = spawn(acq)
    wait_queued(b, 1)
    b.revoke(g)
    b.release(g)
    assert d.wait(T)
    t.join(T)
    assert order == [("cleanup", a, True), ("cleanup", g, False), ("granted", w)]


def test_revoke_when_free_returns_none():
    b = Broker()
    assert b.revoke(mk(1, "Scope Desk", 77, "gui")) is None


def test_revoke_of_reentrant_holder_ends_whole_lock():
    b = Broker()
    a, g = mk(1), mk(2, "Scope Desk", 77, "gui")
    b.acquire(a)
    b.acquire(a)
    b.revoke(g)
    assert b.holder is g
    b.release(g)
    assert b.holder is None


def test_no_grant_during_cleanup_handover():
    in_cleanup = threading.Event()
    proceed = threading.Event()

    def cleanup(c, ab):
        in_cleanup.set()
        assert proceed.wait(T)

    b = Broker(cleanup=cleanup)
    a, x, y = mk(1), mk(2), mk(3)
    b.acquire(a)
    tr, dr, _ = spawn(lambda: b.release(a))
    assert in_cleanup.wait(T)
    # a newcomer must wait, not slip in while the scope is being cleaned up
    ty, dy, _ = spawn(lambda: b.acquire(y))
    wait_queued(b, 1)
    assert not dy.is_set()
    assert b.holder is None or b.holder is a
    proceed.set()
    assert dy.wait(T)
    assert b.holder is y
    tr.join(T)
    ty.join(T)


def test_cleanup_exception_is_logged_and_handover_continues(caplog):
    def cleanup(c, ab):
        raise RuntimeError("boom")

    b = Broker(cleanup=cleanup)
    a, x = mk(1), mk(2)
    b.acquire(a)
    t, d, _ = spawn(lambda: b.acquire(x))
    wait_queued(b, 1)
    with caplog.at_level("ERROR", logger="hantek_dso2000.service"):
        b.release(a)
    assert d.wait(T)
    t.join(T)
    assert b.holder is x
    assert any("boom" in (r.getMessage() + str(r.exc_info)) for r in caplog.records)


def test_on_change_fires_after_changes():
    n = []
    b = Broker(on_change=lambda: n.append(1))
    a = mk(1)
    b.acquire(a)
    assert len(n) >= 1
    k = len(n)
    b.release(a)
    assert len(n) > k


def test_on_wait_called_with_none_during_handover():
    entered, go = threading.Event(), threading.Event()

    def cleanup(c, abnormal):
        entered.set()
        go.wait(T)

    b = Broker(cleanup)
    a, x = mk(1), mk(2)
    b.acquire(a)
    td, dd, _ = spawn(lambda: b.release(a))
    assert entered.wait(T)
    seen = []
    t, d, res = spawn(lambda: b.acquire(x, on_wait=seen.append))
    wait_queued(b, 1)
    go.set()
    assert d.wait(T) and dd.wait(T)
    t.join(T)
    td.join(T)
    assert "error" not in res
    assert seen == [None] and b.holder is x


def test_revoke_grants_the_overrider_ahead_of_the_queue():
    order = []
    b = Broker(cleanup=lambda c, ab: order.append(("cleanup", c, ab)))
    a, g, w = mk(1), mk(2, "Scope Desk", 77, "gui"), mk(3)
    b.acquire(a)

    def acq():
        b.acquire(w)
        order.append(("granted", w))

    t, d, _ = spawn(acq)
    wait_queued(b, 1)
    assert b.revoke(g) is a
    assert b.holder is g and not d.is_set()
    assert order == [("cleanup", a, True)]
    b.release(g)
    assert d.wait(T)
    t.join(T)
    assert order == [("cleanup", a, True), ("cleanup", g, False), ("granted", w)]
    assert b.holder is w
