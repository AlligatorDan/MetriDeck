"""A transfer abandoned part-way, then a depth or :RUNning write: the service finishes the old transfer first.

On the unit (probe 10, docs/hardware-notes.md section 8) the old transfer's packets keep coming after a depth
change and can be read to the end; a run-cycle before that jams it (empty packets only) until a later deep
transfer, and reopening USB doesn't clear it. So the guard drains a pending transfer before it forwards a
depth or :RUNning write, and the service never reopens USB for it.
"""
from __future__ import annotations

import logging
import time

import pytest

from hantek_dso2000 import hardware as hw
from hantek_dso2000 import scope as scope_mod
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.scope import Scope
from hantek_dso2000.service.client import RemoteTransport

from .conftest import wait_until

FINISHED = "finished an abandoned transfer before"


@pytest.fixture
def svc(make_service, caplog):
    """(service, fake, endpoint, opens): the factory hands out one FakeTransport and counts the opens."""
    caplog.set_level(logging.INFO, logger="hantek_dso2000.service")
    fake = FakeTransport()
    opens = []

    def factory(resource, ms):
        opens.append(resource)
        fake.closed = False
        return fake

    service, ep = make_service(factory)
    return service, fake, ep, opens


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "hantek_dso2000.service"]


def _part_read(rt: RemoteTransport, n: int = 3) -> None:
    rt.write(":ACQuire:POINts 400000")
    for _ in range(n):
        rt.write(hw.WAVEFORM_QUERY)
        rt.read_raw()


def test_depth_change_mid_transfer_finishes_the_old_transfer_first(svc, caplog):
    service, fake, ep, opens = svc
    rt = RemoteTransport.connect(ep, name="A")
    try:
        _part_read(rt)
        rt.write(":ACQuire:POINts 4000")
        assert fake.depth == 4000 and fake.pending_offset == 0 and not fake.jammed
        t0 = time.monotonic()
        cap = Scope(rt).capture()                    # run-cycles: would jam with the old transfer unfinished
        assert time.monotonic() - t0 < 3
        assert len(cap.ch1.volts) == 4000 and not fake.jammed
    finally:
        rt.close()
    assert f"{FINISHED} :ACQuire:POINts 4000 (97 packets)" in _messages(caplog)
    assert len(opens) == 1                           # no USB reopen: it wouldn't help (probe 10)


def test_run_write_mid_transfer_finishes_the_old_transfer_first(svc, caplog):
    service, fake, ep, opens = svc
    rt = RemoteTransport.connect(ep, name="A")
    try:
        _part_read(rt)
        rt.write(":RUNning OFF")
        i = fake.log.index(":RUNning OFF")
        assert fake.log[:i].count(hw.WAVEFORM_QUERY) == 100
        rt.write(":ACQuire:POINts 4000")
        rt.write(":RUNning ON")
        assert not fake.jammed
        assert len(Scope(rt).capture().ch1.volts) == 4000
    finally:
        rt.close()
    assert f"{FINISHED} :RUNning OFF (97 packets)" in _messages(caplog)


def test_double_interrupt_of_deep_capture_leaves_scope_usable(svc, caplog, monkeypatch):
    """The README's known issue: Ctrl-C a deep capture, Ctrl-C again during the client's drain. Through the
    service the client leaves the depth alone (a 4M tail could outlast its socket timeout); the service finishes
    the old transfer and restores the depth when the client lets go."""
    service, fake, ep, opens = svc
    fake.delay_per_packet = 0.01

    def interrupted_drain(t, stall_s=10.0):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
        raise KeyboardInterrupt                      # the second Ctrl-C, on the drain's 2nd packet

    monkeypatch.setattr(scope_mod, "drain_transfer", interrupted_drain)
    packets = []

    def progress(done, total):
        packets.append(done)
        if len(packets) == 3:
            raise KeyboardInterrupt

    a = RemoteTransport.connect(ep, name="A")
    try:
        s = Scope(a)
        t0 = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            s.capture(points=400_000, progress=progress)
        assert time.monotonic() - t0 < 3            # the second Ctrl-C returns at once
        assert fake.depth == 400_000 and fake.pending_offset and not fake.jammed
        msgs = [r.getMessage() for r in caplog.records]
        assert any("memory depth left at 400000" in m and "the scope service" in m for m in msgs), msgs
    finally:
        s.close()                                    # a clean close: it asks the service to restore the depth
    monkeypatch.undo()
    # the lock-end recover drains the rest, then restores the depth
    wait_until(lambda: fake.depth == 4000, timeout=10)
    assert fake.pending_offset == 0 and not fake.jammed

    b = RemoteTransport.connect(ep, name="B")
    try:
        t0 = time.monotonic()
        cap = Scope(b).capture()
        assert time.monotonic() - t0 < 3
        assert len(cap.ch1.volts) == 4000 and not fake.jammed
    finally:
        b.close()
    msgs = _messages(caplog)
    assert any(m.startswith("after A") and "drained transfer" in m for m in msgs), msgs
    assert any(m.startswith("after A") and "restored depth 4000" in m for m in msgs), msgs
    assert not any("reopen" in m for m in msgs)   # (USB closes when idle; B opens it again)


def test_killed_client_after_depth_change_mid_transfer(svc, caplog):
    service, fake, ep, opens = svc
    a = RemoteTransport.connect(ep, name="A")
    _part_read(a)
    a.write(":ACQuire:POINts 40000")                 # finished first; then the lock's baseline is restored
    a._sock.close()                                  # killed: no bye, an abnormal end
    wait_until(lambda: service.status()["holder"] is None)
    b = RemoteTransport.connect(ep, name="B")
    try:
        t0 = time.monotonic()
        cap = Scope(b).capture()
        assert time.monotonic() - t0 < 3
        assert len(cap.ch1.volts) == 4000 and not fake.jammed
        assert b.query(":ACQuire:POINts?") == "4000"
    finally:
        b.close()
    assert f"{FINISHED} :ACQuire:POINts 40000 (97 packets)" in _messages(caplog)


def test_clean_close_without_an_unfinished_transfer_keeps_a_depth_set_on_purpose(svc):
    service, fake, ep, opens = svc
    s = Scope(RemoteTransport.connect(ep, name="A"))
    s.transport.write(":ACQuire:POINts 40000")
    s.close()
    wait_until(lambda: service.status()["holder"] is None)
    assert fake.depth == 40_000
