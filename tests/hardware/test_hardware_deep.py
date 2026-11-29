"""Real-scope tests for deep capture and analysis.

Run:  python -W ignore -m pytest -m hardware -v tests/hardware/test_hardware_deep.py   (about 5 minutes)
Bench: CH1 on the scope's 1 kHz 0-5 V square output, CH2 on the built-in generator output.
Each test runs inside the `scope` fixture, which restores every setting afterwards; capture() restores the
memory depth itself. test_find_glitch_real overwrites ARB1 (the user approved overwriting ARB slots).
"""
import numpy as np
import pytest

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
    scope.trigger.sweep = "auto"
    scope.gen.set("sine", 3000, 2)
    scope.gen.enabled = True
    return scope


def _depth(scope):
    return int(float(scope.transport.query(":ACQuire:POINts?")))


def test_deep_400k_two_channels_real(bench):
    cap = bench.capture(points=400_000)
    assert len(cap.ch1.volts) == len(cap.ch2.volts) == 400_000
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.005)
    assert cap.ch1.duty() == pytest.approx(50, abs=2)
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.005)
    assert _depth(bench) == 4000
    assert bench.running


@pytest.mark.slow
def test_deep_4M_one_channel_real(bench):
    bench.ch2.enabled = False
    cap = bench.capture(points=4_000_000)
    tr = cap.ch1
    assert len(tr.volts) == 4_000_000
    assert tr.srate == pytest.approx(250e6, rel=1e-3)
    assert len(tr.volts) / tr.srate == pytest.approx(16e-3, rel=1e-3)
    assert tr.stats.periods().mean == pytest.approx(1e-3, rel=0.005)
    assert _depth(bench) == 4000


def test_deep_abandon_recovers_real(bench):
    bench.ch2.enabled = False

    def stop(done, total):
        if done >= total // 5:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        bench.capture(points=400_000, progress=stop)
    assert "DSO2D15" in bench.transport.query("*IDN?")
    assert _depth(bench) == 4000
    assert bench.capture().points == 4000
    assert bench.capture(points=40_000).ch1.freq() == pytest.approx(1000, rel=0.005)


def test_spectrum_real(bench):
    sp = bench.capture(points=40_000).ch2.spectrum()
    f, _ = sp.peaks(1)[0]
    assert f == pytest.approx(3000, rel=0.01)
    assert sp.thd() < 3
    sq = bench.capture(points=40_000).ch1.spectrum()
    assert sq.peaks(1)[0][0] == pytest.approx(1000, rel=0.01)
    assert 30 < sq.thd() < 50


def test_period_jitter_real(bench):
    bench.ch2.enabled = False
    st = bench.capture(points=400_000).ch1.stats.periods()
    assert st.count >= 7
    assert st.mean == pytest.approx(1e-3, rel=0.005)
    assert st.std < 0.01 * st.mean


def test_find_glitch_real(bench):
    # clean square: nothing narrower than 400 us
    bench.ch2.enabled = False
    r = bench.check_no_events(1, "pulses", width_lt=400e-6, points=400_000, polarity="either")
    assert r.value == 0
    # ARB1 = low, with one 20 us high pulse per 1 ms period, on CH2
    n = 4096
    wave = -np.ones(n)
    wave[1000:1000 + round(20e-6 / 1e-3 * n)] = 1.0
    bench.gen.upload_arb(1, wave)
    bench.gen.set("arb1", 1000, 3.3, offset=1.65)
    bench.gen.enabled = True
    bench.ch2.set(enabled=True, scale=1, offset=0)
    bench.ch1.enabled = False
    bench.trigger.edge(source=2, level=1.65, slope="rise")
    tr = bench.capture(points=400_000).ch2
    ev = tr.find.pulses(width_lt=100e-6)
    assert 7 <= len(ev) <= 9                              # one per period in the 8 ms record
    assert all(e.width == pytest.approx(20e-6, abs=2e-6) for e in ev)
    assert np.allclose(np.diff([e.time for e in ev]), 1e-3, rtol=0.01)


def test_zz_deep_settings_restored_real(freescope_session, initial_settings):
    """Runs last in this module: every setting the tests above changed has been put back."""
    assert freescope_session.settings() == initial_settings
    assert _depth(freescope_session) == 4000
