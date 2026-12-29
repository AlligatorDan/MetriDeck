import time

import numpy as np
import pytest

from metrideck import analysis
from metrideck.fake import FakeTransport
from metrideck.scope import Scope
from metrideck.waveform import Capture, Trace


# ---- reference: the per-sample implementation Trace used before the analysis module ----
def _old_edges(tr):
    step = tr.vdiv / 25
    if tr.vpp() < 3 * step:
        return None
    hi, lo = tr.vmax(), tr.vmin()
    mid = (hi + lo) / 2
    hyst = (hi - lo) * 0.1
    state = tr.volts[0] > mid
    rising, falling = [], []
    for i, v in enumerate(tr.volts):
        if not state and v > mid + hyst:
            state = True
            rising.append(i)
        elif state and v < mid - hyst:
            state = False
            falling.append(i)
    return np.array(rising), np.array(falling)


def _old(tr):
    e = _old_edges(tr)
    out = {}
    if e is None or len(e[0]) < 2:
        out["period"] = out["duty"] = None
    else:
        r, f = e
        out["period"] = float(np.mean(np.diff(r))) / tr.srate
        highs = []
        for a, b in zip(r[:-1], r[1:]):
            fall = f[(f > a) & (f < b)]
            if len(fall):
                highs.append((fall[0] - a) / (b - a))
        out["duty"] = 100.0 * float(np.mean(highs)) if highs else None
    if e is None or len(e[0]) == 0:
        out["rise_time"] = None
    else:
        lo, hi = tr.vmin(), tr.vmax()
        l10, l90 = lo + 0.1 * (hi - lo), lo + 0.9 * (hi - lo)
        v = tr.volts
        times = []
        for i in e[0]:
            a = i
            while a > 0 and v[a] > l10:
                a -= 1
            b = i
            while b < len(v) - 1 and v[b] < l90:
                b += 1
            if v[a] <= l10 and v[b] >= l90:         # else the record cuts this edge off
                times.append((b - a) / tr.srate)
        out["rise_time"] = float(np.median(times)) if times else None
    return out


def _scope():
    s = Scope(FakeTransport())
    s.timebase.scale = 500e-6                 # the bench: 1 kHz square at 500 kSa/s
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.set(enabled=True, scale=0.5)
    s.gen.set("sine", 3000, 2)
    s.gen.enabled = True
    return s


def _close(a, b):
    return a is None and b is None or (a is not None and b is not None and a == pytest.approx(b, rel=1e-9))


def _traces():
    cap = _scope().capture()
    rng = np.random.default_rng(5)
    yield cap.ch1
    yield cap.ch2
    for k in range(20):          # noisy squares that start inside the hysteresis band, slow ramps, sines
        n = 4000
        x = np.arange(n)
        base = np.where((x + rng.integers(0, 400)) % 400 < rng.integers(50, 350), 2.0, -2.0)
        v = base + rng.normal(0, 0.4, n)
        v[: rng.integers(0, 30)] = rng.uniform(-0.3, 0.3)
        yield Trace(1, np.round(v / 0.08) * 0.08, 1e6, 2.0, 0.0)
    yield Trace(1, np.sin(np.arange(4000) / 50.0) * 3, 1e6, 2.0, 0.0)
    yield Trace(1, np.full(4000, 1.0), 1e6, 2.0, 0.0)


@pytest.mark.parametrize("tr", list(_traces()))
def test_existing_measurements_unchanged(tr):
    ref = _old(tr)
    assert _close(tr.period(), ref["period"])
    assert _close(tr.duty(), ref["duty"])


@pytest.mark.parametrize("tr", list(_traces())[:2] + list(_traces())[-2:])
def test_rise_time_of_a_clean_signal_unchanged(tr):
    """With noise it is meant to differ since v0.5.2: see tests/test_measured_right.py."""
    assert _close(tr.rise_time(), _old(tr)["rise_time"])


def _glitchy_trace():
    tr = _scope().capture().ch1
    v = tr.volts.copy()
    lowv = v.min()
    k = int(np.flatnonzero(v[3000:] == lowv)[10]) + 3000      # somewhere in a low phase, after the trigger
    v[k:k + 3] = v.max()
    return Trace(1, v, tr.srate, tr.vdiv, tr.offset), k


def test_trace_find_uses_trigger_relative_time():
    tr, k = _glitchy_trace()
    ev = tr.find.pulses(width_lt=50e-6)
    assert [e.index for e in ev] == [k]
    assert ev[0].time == pytest.approx((k - tr.trigger_index) / tr.srate)
    assert tr.find.period_outliers(tol=0.5) == [] or all(e.kind == "period" for e in tr.find.period_outliers())


def test_trace_find_all_kinds_available():
    tr, _ = _glitchy_trace()
    assert tr.find.gaps(longer_than=1.0) == []
    assert tr.find.runts(low=1.0, high=6.0) != []
    assert tr.find.outside(lo=-1, hi=6) == []


def test_event_index_counts_from_the_untrimmed_trace():
    """Events on a trace with a leading NaN tail (math F4): `index` counts from the untrimmed trace -
    the same index the same wave without the NaNs gives, and the sample the event's time names."""
    n = 1000
    x = np.arange(n)
    trig, srate = 500, 1e6
    square = np.where((x % 100) < 50, 1.0, -1.0)
    tailed = square.copy()
    tailed[:37] = np.nan
    evs = Trace(1, tailed, srate, 2.0, 0.0, trigger_offset=trig).find.pulses(width_gt=10e-6)
    ref = Trace(1, square, srate, 2.0, 0.0, trigger_offset=trig).find.pulses(width_gt=10e-6)
    assert evs and [e.index for e in evs] == [e.index for e in ref]
    for e in evs:                      # the index is the untrimmed sample the event's time names
        assert e.index == round(e.time * srate) + trig


def test_rise_fall_thresholds_keep_input_dtype():
    """A float32 trace whose 10 % level lands exactly on a sample keeps main's threshold membership
    (math F4): the 10/90 % levels are compared in the input dtype, not after promoting the samples
    to float64. The literals are main's (45cc039) float32 result for this trace."""
    n = 400
    x = np.arange(n)
    v = np.where((x % 200) < 100, 0.0, 3.0).astype(np.float32)
    v[99] = np.float32(0.30000001192092896)     # float32(0.3): exactly the 10 % level of the 0..3 V swing
    v[200] = np.float32(0.30000001192092896)
    tr = Trace(1, v, 1e6, 2.0, 0.0)
    assert tr.rise_time() == 1e-06
    assert tr.fall_time() == 1e-06


def test_trace_find_small_signal_raises():
    tr = Trace(1, np.array([0.0, 0.08] * 2000), 1e6, 2.0, 0.0)       # 1 count p-p at 2 V/div
    with pytest.raises(ValueError, match="too small"):
        tr.find.pulses(width_lt=1e-3)


def test_trace_window_keeps_trigger_reference():
    tr, k = _glitchy_trace()
    ev = tr.find.pulses(width_lt=50e-6)[0]
    w = tr.window(ev, before=100e-6, after=200e-6)
    assert isinstance(w, Trace)
    assert len(w.volts) == pytest.approx(300e-6 * tr.srate + 1, abs=2)
    j = int(np.argmin(np.abs(w.time_from_trigger - ev.time)))
    assert w.time_from_trigger[j] == pytest.approx(ev.time)
    assert w.volts[j] == tr.volts[k]
    assert w.find.pulses(width_lt=50e-6)[0].time == pytest.approx(ev.time)


def test_trace_window_by_time_and_clipping_at_ends():
    tr = _scope().capture().ch1
    w = tr.window(0.0, before=1.0, after=1e-4)          # before reaches past the start: clipped
    assert len(w.volts) <= len(tr.volts)
    assert w.time_from_trigger[0] == pytest.approx(tr.time_from_trigger[0])
    assert w.time_from_trigger[-1] == pytest.approx(1e-4, abs=1 / tr.srate)


def test_window_survives_save_load(tmp_path):
    tr = _scope().capture().ch1
    w = tr.window(1e-3, before=1e-4, after=1e-4)
    Capture({1: w}, True).save(tmp_path / "w.npz")
    back = Capture.load(tmp_path / "w.npz").ch1
    assert np.allclose(back.time_from_trigger, w.time_from_trigger)


def test_trace_stats_periods_of_fake_square():
    tr = _scope().capture().ch1
    s = tr.stats.periods()
    assert isinstance(s, analysis.Stats)
    assert s.mean == pytest.approx(1e-3, rel=1e-2)
    assert tr.stats.duty().mean == pytest.approx(50, abs=2)
    assert tr.stats.widths().mean == pytest.approx(0.5e-3, rel=2e-2)
    assert tr.stats.widths("negative").mean == pytest.approx(0.5e-3, rel=2e-2)
    assert len(tr.stats.cycles().period) == s.count
    edges, counts = tr.stats.histogram()
    assert counts.sum() == len(tr.volts)
    assert np.allclose(np.diff(edges), tr.vdiv / 25)


def test_trace_spectrum_dominant_is_1khz():
    tr = _scope().capture().ch1
    sp = tr.spectrum()
    assert isinstance(sp, analysis.Spectrum)
    assert sp.peaks(1)[0][0] == pytest.approx(1000, rel=0.02)


def test_freq_fast_on_8M_trace():
    n = 8_000_000
    v = np.where(np.arange(n) % 200 < 100, 5.0, 0.0)          # 1.25 MHz: 40 000 cycles
    tr = Trace(1, v, 250e6, 2.0, 0.0)
    t0 = time.perf_counter()
    assert tr.freq() == pytest.approx(1.25e6)
    assert tr.duty() == pytest.approx(50)
    assert tr.rise_time() is not None
    assert time.perf_counter() - t0 < 3


def test_a_spectrum_needs_more_than_one_sample():
    with pytest.raises(analysis.UnusableSignal, match="at least 2 samples"):
        analysis.spectrum(np.ones(1), 1000.0)
