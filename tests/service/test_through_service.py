"""The same Scope scenarios over a direct transport and over the scope service."""
from __future__ import annotations

import signal
import threading
import time

import numpy as np
import pytest

from metrideck.arb import arb_codes
from metrideck.errors import CheckFailed
from metrideck.scope import Scope
from metrideck.service.client import RemoteTransport


@pytest.fixture(params=["direct", "remote"])
def rig(request, fake_service):
    _, fake, ep = fake_service
    if request.param == "direct":
        yield Scope(fake), fake
        return
    rt = RemoteTransport.connect(ep, name="t")
    s = Scope(rt)
    assert s.through_service
    yield s, fake
    rt.close()


def test_settings_set_and_read_back(rig):
    s, fake = rig
    s.timebase.set(scale=1e-3)
    s.ch1.set(scale=2.0)
    assert s.timebase.scale == 1e-3 and s.ch1.scale == 2.0
    assert fake.state["TIM:SCAL"] == 1e-3


def test_preserved_restores(rig):
    s, fake = rig
    before = fake.state["TIM:SCAL"]
    with s.preserved():
        s.timebase.set(scale=1e-3)
        assert fake.state["TIM:SCAL"] == 1e-3
    assert fake.state["TIM:SCAL"] == before


def test_arb_upload_lands_in_slot_1(rig):
    s, fake = rig
    x = np.sin(np.linspace(0, 2 * np.pi, 4096, endpoint=False))
    s.gen.upload_arb(1, x)
    assert np.array_equal(fake.arb[1], arb_codes(x))


def test_check_no_events_glitch_raises(rig):
    s, fake = rig
    s.timebase.set(scale=500e-6)
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.set(enabled=True, scale=0.5, offset=0)
    s.gen.enabled = False
    fake.glitches = [(1.5e-3, 10e-6)]
    with pytest.raises(CheckFailed):
        s.check_no_events(1, "pulses", width_lt=20e-6, points=400_000, polarity="either")


def test_8M_two_channels_rejected_before_usb_traffic(rig):
    s, fake = rig
    s.ch1.set(enabled=True)
    s.ch2.set(enabled=True)
    n = len(fake.log)
    with pytest.raises(ValueError, match="one-channel only; use 4M"):
        s.capture(points=8_000_000)
    assert not any("POIN" in c and "?" not in c for c in fake.log[n:])


def test_ctrl_c_during_a_request_does_not_leave_the_generator_on(rig, monkeypatch):
    """The answer to the interrupted request is still on its way: what is sent next must not take it for its own."""
    s, fake = rig
    query, interrupted = fake.query, []

    def interrupting(cmd: str) -> str:
        if armed and "TIMebase" in cmd and not interrupted:
            interrupted.append(cmd)
            signal.raise_signal(signal.SIGINT)
            time.sleep(0.3)
        return query(cmd)

    armed = False
    monkeypatch.setattr(fake, "query", interrupting)
    with pytest.raises(KeyboardInterrupt):
        with s.preserved():
            s.ch1.set(scale=2.0)
            s.gen.enabled = True
            armed = True
            s.timebase.scale  # noqa: B018
    assert interrupted
    assert fake.state["DDS:SWIT"] is False and fake.state["CHAN1:SCAL"] == pytest.approx(10.0)
    armed = False
    assert s.ch1.scale == pytest.approx(10.0) and s.timebase.scale == pytest.approx(5e-3)


@pytest.mark.parametrize("moment", ["sent", "reading"])
def test_ctrl_c_at_any_moment_of_a_request_leaves_the_connection_usable(rig, monkeypatch, moment):
    """Just after the request has left, or with its answer half read: there too the cleanup needs the connection."""
    s, fake = rig
    if not isinstance(s.transport, RemoteTransport):
        pytest.skip("only a request to the service can be interrupted like this")
    from metrideck.service import client

    name, real = {"sent": ("send_msg", client.send_msg), "reading": ("recv_msg", client.recv_msg)}[moment]
    interrupted = []

    def interrupting(sock, *args):
        if moment == "reading" and armed and not interrupted:
            interrupted.append(True)
            signal.raise_signal(signal.SIGINT)
        result = real(sock, *args)
        if moment == "sent" and armed and not interrupted and threading.current_thread() is threading.main_thread():
            interrupted.append(True)
            signal.raise_signal(signal.SIGINT)
        return result

    armed = False
    monkeypatch.setattr(client, name, interrupting)
    with pytest.raises(KeyboardInterrupt):
        with s.preserved():
            s.ch1.set(scale=2.0)
            s.gen.enabled = True
            armed = True
            s.timebase.scale  # noqa: B018
    assert interrupted
    assert fake.state["DDS:SWIT"] is False and fake.state["CHAN1:SCAL"] == pytest.approx(10.0)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert s.ch1.scale == pytest.approx(10.0)
