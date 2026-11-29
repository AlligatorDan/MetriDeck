"""Tests against the real DSO2D15. Skipped by default; run with:  python -m pytest -m hardware -v

Bench: CH1 on the scope's 1 kHz 0-5 V square output, CH2 on the built-in generator output.
Every test runs inside the `scope` fixture, which restores the scope's settings afterwards.
"""
import pytest

from freescope.errors import CheckFailed
from freescope.hardware import WAVEFORM_QUERY

pytestmark = pytest.mark.hardware


@pytest.fixture(scope="module")
def initial_settings(freescope_session):
    return freescope_session.settings()


@pytest.fixture
def bench(scope, initial_settings):
    scope.ch1.set(enabled=True, scale=2, offset=0)
    scope.ch2.set(enabled=True, scale=0.5, offset=0)
    scope.timebase.scale = 500e-6
    scope.trigger.edge(source=1, level=2.5, slope="rise")
    return scope


def test_identity_real(scope):
    assert scope.identity.model == "DSO2D15"


def test_ch1_bench_square(bench):
    bench.check(1, "freq", 990, 1010)
    bench.check(1, "vpp", 4.5, 5.5)


def test_gen_to_ch2(bench):
    bench.gen.set("sine", 3e3, 2)
    bench.gen.enabled = True
    m = bench.measure(2, "freq", "vpp", computed=True)
    assert m["freq"] == pytest.approx(3000, rel=0.01)
    assert m["vpp"] == pytest.approx(2.0, rel=0.1)


def test_two_channel_capture_real(bench):
    bench.gen.set("sine", 3e3, 2)
    bench.gen.enabled = True
    cap = bench.capture()
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.01)
    assert cap.triggered


def test_capture_is_fresh_real(bench):
    bench.gen.set("sine", 1e3, 2)
    bench.gen.enabled = True
    assert bench.capture().ch2.freq() == pytest.approx(1000, rel=0.01)
    bench.gen.set("sine", 3e3, 2)
    assert bench.capture().ch2.freq() == pytest.approx(3000, rel=0.01)


def test_no_signal_real(bench):
    bench.gen.enabled = False
    with pytest.raises(CheckFailed) as e:
        bench.check(2, "freq", 990, 1010)
    assert e.value.value is None


def test_resync_real(bench):
    bench.transport.write(WAVEFORM_QUERY)          # start a two-packet transfer...
    bench.transport.read_raw()                     # ...and abandon it after the first packet
    cap = bench.capture()
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)


def test_probe_10x_volts_real(bench):
    """Review I8: waveform metadata V/div includes the probe ratio (probed: 20 V/div at 10x)."""
    bench.ch1.set(probe=10, scale=20)
    cap = bench.capture()
    assert cap.ch1.vdiv == 20.0
    assert cap.ch1.vpp() == pytest.approx(51.2, rel=0.1)    # 0-5 V square displayed x10


def test_arb_upload_real(bench):
    """Overwrites ARB1 (the user approved overwriting ARB slots)."""
    bench.trigger.edge(source=2, level=0.0, slope="rise")
    bench.gen.upload_arb(1, [1.0] * 25 + [-1.0] * 75)       # 25 % duty square
    bench.gen.set("arb1", 1e3, 2.0)
    bench.gen.enabled = True
    ch2 = bench.capture().ch2
    assert ch2.freq() == pytest.approx(1000, rel=0.01)
    assert ch2.vpp() == pytest.approx(2.0, rel=0.1)
    assert ch2.duty() == pytest.approx(25, abs=3)
    assert bench.raw("*IDN?").startswith("undefined, DSO2D15")    # USB still alive after the upload

def test_zz_settings_restored_real(freescope_session, initial_settings):
    """Runs last in this module: everything the tests above changed has been put back."""
    assert freescope_session.settings() == initial_settings

