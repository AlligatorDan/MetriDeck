import time

import numpy as np
import pytest

from metrideck.analysis import Event, UnusableSignal, edges, gaps, outside, period_outliers, pulses, runts

SR = 1e6


def square(n=20_000, period=1000, duty=0.5, lo=0.0, hi=5.0, phase=250):
    """1 kHz square at 1 MSa/s: high for the first duty*period samples of each period (after `phase`)."""
    i = (np.arange(n) + phase) % period
    return np.where(i < duty * period, hi, lo).astype(float)


def test_edges_match_square_and_ignore_noise_inside_hysteresis():
    v = square()
    r, f = edges(v)
    assert len(r) == 20 and len(f) == 20
    rng = np.random.default_rng(1)
    noisy = v + rng.uniform(-0.2, 0.2, len(v))
    r2, f2 = edges(noisy)
    assert len(r2) == 20 and len(f2) == 20
    assert np.array_equal(r, r2) or np.max(np.abs(r - r2)) <= 1


def test_edges_indexes_are_the_crossing_sample():
    v = square()
    r, f = edges(v)
    assert v[r[0]] == 5.0 and v[r[0] - 1] == 0.0
    assert v[f[0]] == 0.0 and v[f[0] - 1] == 5.0


def test_edges_flat_signal_raises():
    with pytest.raises(ValueError, match="too small"):
        edges(np.full(1000, 1.0))


def test_edges_span_below_three_counts_raises():
    v = square(hi=0.1)
    with pytest.raises(ValueError, match="too small"):
        edges(v, count=0.08)


def test_explicit_level_outside_signal_raises():
    with pytest.raises(ValueError, match="level"):
        edges(square(), level=10.0)
    with pytest.raises(ValueError, match="level"):
        pulses(square(), SR, width_lt=1e-3, level=-3.0)


def test_pulses_finds_injected_glitch():
    v = square()
    assert v[7300] == 0.0                    # low phase
    v[7300:7310] = 5.0                       # 10 us positive glitch
    ev = pulses(v, SR, width_lt=100e-6)
    assert len(ev) == 1
    e = ev[0]
    assert isinstance(e, Event) and e.kind == "pulse"
    assert e.index == 7300
    assert e.width == pytest.approx(10e-6, abs=2e-6)
    assert e.time == pytest.approx((7300 - 10_000) / SR)


def test_pulses_negative_polarity():
    v = square()
    assert v[7800] == 5.0                    # high phase
    v[7800:7805] = 0.0
    ev = pulses(v, SR, width_lt=100e-6, polarity="negative")
    assert [e.index for e in ev] == [7800]
    # the glitch splits the high pulse: its first 50 us piece is a short positive pulse
    assert [e.index for e in pulses(v, SR, width_lt=100e-6)] == [7750]


def test_pulses_width_gt():
    v = square(duty=0.5)
    assert len(pulses(v, SR, width_gt=400e-6)) >= 19
    assert pulses(v, SR, width_gt=600e-6) == []


def test_pulses_needs_a_limit():
    with pytest.raises(ValueError):
        pulses(square(), SR)


def test_pulses_bad_polarity():
    with pytest.raises(ValueError):
        pulses(square(), SR, width_lt=1e-3, polarity="sideways")


def test_pulses_clean_square_has_no_short_pulses():
    assert pulses(square(), SR, width_lt=100e-6) == []


def test_event_at_record_start_and_end_is_not_reported_as_partial():
    # starts 100 samples before a falling edge and ends 100 samples into a high pulse
    v = square(n=19_700, phase=400)
    assert v[0] == 5.0 and v[99] == 5.0 and v[100] == 0.0 and v[-1] == 5.0 and v[-101] == 0.0
    assert pulses(v, SR, width_lt=400e-6) == []        # the two 100 us stubs are truncated, not pulses
    assert runts(v, SR, low=1.0, high=6.0) != []       # sanity: complete pulses exist in between


def test_trigger_index_override():
    v = square()
    v[7300:7310] = 5.0
    ev = pulses(v, SR, width_lt=100e-6, trigger_index=0)
    assert ev[0].time == pytest.approx(7300 / SR)


def test_gaps_finds_dropout():
    v = square()
    v[5000:8000] = 0.0                       # 3 ms with no edges
    ev = gaps(v, SR, longer_than=2e-3)
    assert len(ev) == 1
    assert ev[0].kind == "gap"
    assert ev[0].width >= 3e-3
    assert 4750 <= ev[0].index <= 5000


def test_gaps_none_on_clean_square():
    assert gaps(square(), SR, longer_than=1e-3) == []


def test_runts_positive_and_negative():
    v = square()
    v[7300:7320] = 3.0                       # positive runt in the low phase
    ev = runts(v, SR, low=1.0, high=4.0)
    assert len(ev) == 1 and ev[0].kind == "runt"
    assert ev[0].value == pytest.approx(3.0)
    assert ev[0].index == 7300
    w = square()
    w[7800:7820] = 2.0                       # negative runt in the high phase
    ev = runts(w, SR, low=1.0, high=4.0, polarity="negative")
    assert len(ev) == 1 and ev[0].value == pytest.approx(2.0)
    assert runts(square(), SR, low=1.0, high=4.0) == []


def test_runts_low_must_be_below_high():
    with pytest.raises(ValueError):
        runts(square(), SR, low=4.0, high=1.0)


def test_outside_band():
    v = square()
    v[3000:3003] = 6.0
    ev = outside(v, SR, lo=-0.5, hi=5.5)
    assert len(ev) == 1 and ev[0].kind == "outside"
    assert ev[0].value == pytest.approx(6.0)
    assert ev[0].index == 3000
    assert ev[0].width == pytest.approx(3 / SR)


def test_outside_below_band_and_at_record_edges():
    v = square()
    v[:2] = -1.0
    v[-1] = 7.0
    ev = outside(v, SR, lo=-0.5, hi=5.5)
    assert [(e.index, e.value) for e in ev] == [(0, -1.0), (len(v) - 1, 7.0)]


def test_period_outliers_with_median_and_expected():
    v = square()
    # stretch one cycle: from sample 5250 make that period 1200 samples
    v = np.concatenate([v[:5250 + 500], np.zeros(200), v[5250 + 500:]])[:20_000]
    ev = period_outliers(v, SR, tol=0.05)
    assert len(ev) == 1 and ev[0].kind == "period"
    assert ev[0].width == pytest.approx(1.2e-3, rel=1e-3)
    assert period_outliers(v, SR, tol=0.05, expected=1.2e-3)[0].width == pytest.approx(1e-3, rel=1e-3) or \
        len(period_outliers(v, SR, tol=0.05, expected=1.2e-3)) > 1


def test_one_edge_is_no_cycle_to_judge():
    v = np.zeros(1000)
    v[400:] = 5.0                              # one rising edge
    with pytest.raises(UnusableSignal, match="two rising edges"):       # (no events would be a pass)
        period_outliers(v, SR)


def test_finders_fast_on_8M_samples():
    n = 8_000_000
    rng = np.random.default_rng(0)
    i = np.arange(n) % 250_000
    v = np.where(i < 125_000, 5.0, 0.0) + rng.normal(0, 0.05, n)
    t0 = time.perf_counter()
    pulses(v, 250e6, width_lt=1e-6)
    gaps(v, 250e6, longer_than=2e-3)
    period_outliers(v, 250e6)
    outside(v, 250e6, lo=-1, hi=6)
    runts(v, 250e6, low=1, high=4)
    assert time.perf_counter() - t0 < 5


def test_pulses_either_polarity():
    v = square()
    v[7300:7310] = 5.0                       # positive glitch in a low phase
    v[7800:7805] = 0.0                       # negative glitch in a high phase
    ev = pulses(v, SR, width_lt=20e-6, polarity="either")
    assert [(e.index, round(e.width * 1e6)) for e in ev] == [(7300, 10), (7800, 5)]
