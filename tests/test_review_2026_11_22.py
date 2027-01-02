"""Core & service regression tests for the 2026-11-22 review (H3, H4, M5, M6, M7, L1, L6)."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck import hardware as hw
from metrideck.errors import ScopeNotFound
from metrideck.fake import FakeTransport
from metrideck.scope import Scope
from metrideck.service.client import RemoteTransport
from metrideck.service.endpoint import Endpoint, read_endpoint, write_endpoint
from metrideck.service.guard import TransferGuard
from metrideck.service.server import ScopeService


# ---- H3: shallow vs deep sample-rate cap -------------------------------------------------------

def test_h3_shallow_vs_deep_srate_cap():
    assert hw.srate_cap(4_000, 1) == hw.SRATE_CAP_SHALLOW_1CH == 1e9
    assert hw.srate_cap(40_000, 1) == 1e9
    assert hw.srate_cap(4_000, 2) == hw.SRATE_CAP_SHALLOW_2CH == 500e6
    assert hw.srate_cap(40_000, 2) == 500e6
    assert hw.srate_cap(400_000, 1) == hw.SRATE_CAP_1CH == 250e6
    assert hw.srate_cap(400_000, 2) == hw.SRATE_CAP_2CH == 125e6
    assert hw.srate_cap(4_000_000, 1) == 250e6
    assert hw.srate_cap(8_000_000, 1) == 250e6

    s = Scope.open(fake=True)
    try:
        s.ch1.enabled = True
        s.ch2.enabled = False
        s.timebase.scale = 100e-9
        assert s._expected_srates(4_000, 1) == (1e9,)
        assert s._expected_srates(40_000, 1) == (1e9,)
        assert s._expected_srates(400_000, 1) == (250e6,)
        assert s._expected_srates(4_000, 2) == (500e6,)
        assert s._expected_srates(400_000, 2) == (125e6,)
    finally:
        s.close()


# ---- H4: USB error state survives client disconnect -------------------------------------------

def test_h4_usb_error_preserved_on_last_client_disconnect(tmp_path):
    fake = FakeTransport()
    broken = {"on": False}
    real_query = fake.query

    def maybe_fail(cmd, *a, **k):
        if broken["on"]:
            raise ScopeNotFound("unplugged")
        return real_query(cmd, *a, **k)

    fake.query = maybe_fail
    svc = ScopeService(lambda r, ms: fake, endpoint_dir=tmp_path, idle_s=30)
    ep = svc.start()
    try:
        c = RemoteTransport.connect(ep, name="probe", pid=1111)
        assert "DSO2D15" in c.query("*IDN?")
        broken["on"] = True
        with pytest.raises(ScopeNotFound):
            c.query("*IDN?")
        assert svc.status()["usb"] == "error"
        c.close()
        deadline = time.monotonic() + 2.0
        while svc.status()["clients"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc.status()["usb"] == "error"       # NOT wiped to "closed"

        # Reconnecting after USB returns clears error back to "open"
        broken["on"] = False
        c2 = RemoteTransport.connect(ep, name="probe2", pid=1112)
        try:
            assert "DSO2D15" in c2.query("*IDN?")
            assert svc.status()["usb"] == "open"
        finally:
            c2.close()
    finally:
        svc.stop()


# ---- M5: concurrent RemoteTransport.hold() serialization ---------------------------------------

def test_m5_concurrent_hold_threads(tmp_path):
    fake = FakeTransport()
    svc = ScopeService(lambda r, ms: fake, endpoint_dir=tmp_path, idle_s=30)
    ep = svc.start()
    try:
        t = RemoteTransport.connect(ep, name="shared-t", kind="gui", pid=2222)
        errors: list[BaseException] = []

        def worker():
            try:
                for _ in range(10):
                    with t.hold():
                        assert "DSO2D15" in t.query("*IDN?")
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=15)
        assert not errors
        assert t._depth == 0 and not t._acquiring
        assert svc.status()["holder"] is None
        t.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("waiters", [1, 3])
def test_a_hold_that_ends_before_a_waiting_thread_wakes_up(tmp_path, waiters):
    """The others then take the scope themselves. They were told "lost the scope lock", and nothing had been lost."""
    svc = ScopeService(lambda r, ms: FakeTransport(), endpoint_dir=tmp_path, idle_s=30)
    t = RemoteTransport.connect(svc.start(), name="shared-t", kind="gui", pid=2222)
    try:
        wait, request = t._state.wait, t._request
        asleep, first_is_through = threading.Semaphore(0), threading.Event()
        errors, answers = [], []

        def wakes_up_late(timeout=None):
            if first_is_through.is_set():
                return wait(timeout)
            t._state.release()
            asleep.release()
            first_is_through.wait(10)
            return t._state.acquire()

        def until_the_others_wait(header, *args, **kwargs):
            if header["op"] == "acquire" and not first_is_through.is_set():
                for _ in range(waiters):
                    assert asleep.acquire(timeout=10)
            return request(header, *args, **kwargs)

        t._state.wait, t._request = wakes_up_late, until_the_others_wait
        begun = threading.Event()

        def first():
            with t.hold():
                answers.append(t.query("*IDN?"))
            first_is_through.set()

        def other():
            begun.wait(10)
            try:
                with t.hold():
                    answers.append(t.query("*IDN?"))
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=first, daemon=True)] + [threading.Thread(target=other, daemon=True) for _ in range(waiters)]
        threads[0].start()
        until = time.monotonic() + 5
        while not t._acquiring and time.monotonic() < until:
            time.sleep(0.005)
        begun.set()
        for th in threads[1:]:
            th.start()
        for th in threads:
            th.join(timeout=15)
        assert not any(th.is_alive() for th in threads) and errors == [] and len(answers) == 1 + waiters
        assert t._depth == 0 and not t._acquiring and svc.status()["holder"] is None
    finally:
        t.close()
        svc.stop()


def test_a_refused_hold_refuses_those_who_wait_with_it_and_nobody_after_that(tmp_path):
    svc = ScopeService(lambda r, ms: FakeTransport(), endpoint_dir=tmp_path, idle_s=30)
    ep = svc.start()
    holder = RemoteTransport.connect(ep, name="holder", kind="gui", pid=1)
    t = RemoteTransport.connect(ep, name="shared-t", kind="gui", pid=2222)
    try:
        said = []

        def try_it():
            try:
                with t.hold(wait_s=0.5):
                    said.append("held")
            except BaseException as e:  # noqa: BLE001
                said.append(str(e))

        threads = [threading.Thread(target=try_it, daemon=True) for _ in range(3)]
        with holder.hold():
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=15)
        assert len(said) == 3 and "held" not in said and any("held by holder" in text for text in said)
        with t.hold():
            assert "DSO2D15" in t.query("*IDN?")
        assert svc.status()["holder"] is None
    finally:
        t.close()
        holder.close()
        svc.stop()


# ---- M6: CLI client name uses subcommand name --------------------------------------------------

def test_m6_cli_client_name(monkeypatch):
    from click.testing import CliRunner
    from metrideck import cli

    seen = {}
    real_open = Scope.open

    def fake_open(*a, **kw):
        seen.update(kw)
        return real_open(fake=True)

    monkeypatch.setattr(cli.Scope, "open", staticmethod(fake_open))
    res = CliRunner().invoke(cli.main, ["info"])
    assert res.exit_code == 0, res.output
    assert seen["name"] == "metrideck info"


# ---- M7: status._locked_by ignores only GUI itself ---------------------------------------------

def test_m7_status_locked_by_same_pid_non_gui():
    from metrideck.desk import status as st

    me = 1234
    s = {"usb": "open", "holder": None, "clients": [
        {"name": "MetriDeck", "pid": me, "kind": "gui", "share": True},
        {"name": "notebook", "pid": me, "kind": "client", "share": True},
    ]}
    v = st.view(s, me)
    assert v.settings_locked_by == "notebook (PID 1234)"

    s_only_gui = {"usb": "open", "holder": None, "clients": [
        {"name": "MetriDeck", "pid": me, "kind": "gui", "share": True},
    ]}
    assert st.view(s_only_gui, me).settings_locked_by is None


# ---- L1: TransferGuard hardening ---------------------------------------------------------------

def test_l1_guard_case_insensitive_and_query_with_args_and_depth_retry():
    # Case-insensitive waveform query with leading colon tracked as pending transfer
    fake = FakeTransport()
    fake.depth = 40_000
    g = TransferGuard(fake)
    g.write(":priv:wav:data:all?")
    assert g.unread_reply and g.pending_transfer
    pkt = g.read_raw()
    assert len(pkt) > 0 and g.pending_transfer
    actions = g.recover()
    assert any("drained transfer" in a for a in actions)

    # Query with arguments detected as having an unread reply
    fake2 = FakeTransport()
    drained = []
    fake2.read_raw = lambda *a, **k: (drained.append(1), b"0.0\n")[1]
    g2 = TransferGuard(fake2)
    g2.write(":TRIGger:PATTern:LEVel? 1")
    assert g2.unread_reply
    actions2 = g2.recover(restore_depth=False)
    assert drained == [1] and "discarded unread reply" in actions2

    # Depth restore retries until readback matches
    attempts = {"n": 0}
    fake3 = FakeTransport()
    real_write = fake3.write
    real_query = fake3.query

    def flaky_write(cmd):
        if cmd.startswith(":ACQuire:POINts "):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return      # first restore write silently dropped
        real_write(cmd)

    g3 = TransferGuard(fake3)
    g3.write(":ACQuire:POINts 400000")
    assert g3.baseline_depth == 4_000
    fake3.write = flaky_write
    actions3 = g3.recover(restore_depth=True)
    assert attempts["n"] == 2
    assert int(float(real_query(":ACQuire:POINts?"))) == 4_000
    assert "restored depth 4000" in actions3


# ---- L6: write_endpoint creates missing directory ----------------------------------------------

def test_l6_write_endpoint_creates_directory(tmp_path):
    nested = tmp_path / "a" / "b" / "c"
    ep = Endpoint(port=12345, token="tok", pid=999)
    write_endpoint(ep, nested)
    assert read_endpoint(nested) == ep
