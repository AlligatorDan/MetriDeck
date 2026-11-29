import numpy as np
import pytest

from hantek_dso2000 import Scope


@pytest.fixture
def s():
    return Scope.open(fake=True)


def test_average_with_count(s):
    assert s.acquire.set(type="average", count=16) == {"type": "average", "count": 16}
    assert s.acquire.get() == {"type": "average", "count": 16}
    assert (s.acquire.type, s.acquire.count) == ("average", 16)


def test_hresolution_rejected_with_reason(s):
    with pytest.raises(ValueError, match="ignored by the DSO2D15 firmware"):
        s.acquire.set(type="hresolution")


@pytest.mark.parametrize("kw", [{"type": "bogus"}, {"count": 5}, {"count": 512}, {"count": 16.5}])
def test_acquire_rejects(s, kw):
    with pytest.raises(ValueError):
        s.acquire.set(**kw)


def test_acquire_restored(s):
    with s.preserved():
        s.acquire.set(type="peak", count=64)
    assert s.acquire.get() == {"type": "normal", "count": 8}


def test_channel_bwlimit_invert_round_trip_and_restore(s):
    with s.preserved():
        assert s.ch1.set(bwlimit=True, invert=True) == {"bwlimit": True, "invert": True}
        g = s.ch1.get()
        assert g["invert"] is True and g["bwlimit"] is True
    assert s.ch1.bwlimit is False and s.ch1.invert is False


def test_channel_properties_set(s):
    s.ch2.bwlimit = True
    s.ch2.invert = True
    assert s.ch2.bwlimit and s.ch2.invert


def test_inverted_channel_captures_inverted(s):
    s.ch1.set(scale=2, offset=0)
    normal = s.capture().ch1.volts
    s.ch1.invert = True
    inverted = s.capture().ch1.volts
    assert normal.max() > 4 and inverted.min() < -4 and inverted.max() < 0.5
    assert np.mean(inverted) == pytest.approx(-np.mean(normal), abs=0.3)
