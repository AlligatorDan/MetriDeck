"""Core & service regression tests for the 2026-11-22 review (H3, H4, M5, M6, M7, L1, L6)."""
from __future__ import annotations

import threading
import time

import pytest

from hantek_dso2000 import hardware as hw
from hantek_dso2000.errors import ScopeNotFound
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.scope import Scope
from hantek_dso2000.service.client import RemoteTransport
from hantek_dso2000.service.endpoint import Endpoint, read_endpoint, write_endpoint
from hantek_dso2000.service.guard import TransferGuard
from hantek_dso2000.service.server import ScopeService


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
        assert t._depth == 0 and t._reserved == 0
        assert svc.status()["holder"] is None
        t.close()
    finally:
        svc.stop()


# ---- M6: CLI client name uses subcommand name --------------------------------------------------

def test_m6_cli_client_name(monkeypatch):
    from click.testing import CliRunner
    from hantek_dso2000 import cli

    seen = {}
    real_open = Scope.open

    def fake_open(*a, **kw):
        seen.update(kw)
        return real_open(fake=True)

    monkeypatch.setattr(cli.Scope, "open", staticmethod(fake_open))
    res = CliRunner().invoke(cli.main, ["info"])
    assert res.exit_code == 0, res.output
    assert seen["name"] == "dso info"


# ---- M7: status._locked_by ignores only GUI itself ---------------------------------------------

def test_m7_status_locked_by_same_pid_non_gui():
    from hantek_dso2000.desk import status as st

    me = 1234
    s = {"usb": "open", "holder": None, "clients": [
        {"name": "Scope Desk", "pid": me, "kind": "gui", "share": True},
        {"name": "notebook", "pid": me, "kind": "client", "share": True},
    ]}
    v = st.view(s, me)
    assert v.settings_locked_by == "notebook (PID 1234)"

    s_only_gui = {"usb": "open", "holder": None, "clients": [
        {"name": "Scope Desk", "pid": me, "kind": "gui", "share": True},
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
