"""The same Scope scenarios over a direct transport and over the scope service."""
from __future__ import annotations

import numpy as np
import pytest

from hantek_dso2000.arb import arb_codes
from hantek_dso2000.errors import CheckFailed
from hantek_dso2000.scope import Scope
from hantek_dso2000.service.client import RemoteTransport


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
