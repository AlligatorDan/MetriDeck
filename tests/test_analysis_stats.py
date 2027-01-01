import math
import time

import numpy as np
import pytest

from metrideck.analysis import Cycles, Spectrum, Stats, cycles, describe, histogram, spectrum


def square(n=20_000, period=1000, duty=0.5, lo=0.0, hi=5.0, phase=0):
    i = (np.arange(n) + phase) % period
    return np.where(i < duty * period, hi, lo).astype(float)


def test_cycles_of_jittered_clock():
    sr = 10e6
    rng = np.random.default_rng(3)
    periods = 1e-3 + rng.normal(0, 2e-6, 400)
    starts = np.concatenate([[0.0], np.cumsum(periods)])
    t = np.arange(int(starts[-1] * sr)) / sr
    k = np.searchsorted(starts, t, side="right") - 1
    v = np.where(t - starts[k] < periods[np.minimum(k, len(periods) - 1)] / 2, 5.0, 0.0)
    c = cycles(v, sr)
    assert isinstance(c, Cycles)
    s = describe(c.period)
    assert isinstance(s, Stats)
    assert s.mean == pytest.approx(1e-3, rel=1e-3)
    assert s.std == pytest.approx(2e-6, rel=0.2)
    assert s.pk_pk == pytest.approx(s.max - s.min)
    assert s.count == len(c.period) >= 390


def test_duty_of_25_percent_square():
    c = cycles(square(duty=0.25), 1e6)
    assert describe(c.duty).mean == pytest.approx(25, abs=0.5)
    assert describe(c.high_width).mean == pytest.approx(250e-6, rel=1e-2)
    assert describe(c.low_width).mean == pytest.approx(750e-6, rel=1e-2)
    assert np.all(np.diff(c.rise_index) == 1000)


def test_cycles_of_single_edge_is_empty():
    v = np.zeros(1000)
    v[500:] = 5
    c = cycles(v, 1e6)
    assert len(c.period) == 0
    assert describe(c.period).count == 0 and math.isnan(describe(c.period).mean)


def test_histogram_one_bin_per_count():
    rng = np.random.default_rng(0)
    v = np.round(rng.normal(0, 0.5, 10_000) / 0.08) * 0.08
    edges, counts = histogram(v, count=0.08)
    assert np.allclose(np.diff(edges), 0.08)
    assert counts.sum() == len(v)
    assert len(counts) == len(edges) - 1
    # every sample sits in the middle of its bin
    centres = (edges[:-1] + edges[1:]) / 2
    assert np.min(np.abs(centres[:, None] - np.unique(v)[None, :]), axis=0).max() < 1e-9


def test_histogram_default_256_bins():
    edges, counts = histogram(np.linspace(0, 1, 1000))
    assert len(counts) == 256


def _sine(f=1234.5, sr=100e3, n=100_000, amp=1.0, harmonics=()):
    t = np.arange(n) / sr
    v = amp * np.sin(2 * np.pi * f * t)
    for k, a in harmonics:
        v += a * np.sin(2 * np.pi * k * f * t)
    return v + 0.3      # a DC offset that must be removed


@pytest.mark.parametrize("window,tol", [("flattop", 0.1), ("hann", 1.5), ("rect", 4.0), ("blackman", 1.5),
                                        ("hamming", 1.5)])
def test_spectrum_amplitude_of_1vpk_sine(window, tol):
    sp = spectrum(_sine(), 100e3, window=window)
    assert isinstance(sp, Spectrum) and sp.unit == "dBV" and sp.window == window
    f, a = sp.peaks(1)[0]
    assert f == pytest.approx(1234.5, abs=1.0)
    assert a == pytest.approx(20 * math.log10(1 / math.sqrt(2)), abs=tol)


def test_spectrum_units():
    vrms = spectrum(_sine(), 100e3, window="flattop", unit="Vrms").peaks(1)[0][1]
    vpk = spectrum(_sine(), 100e3, window="flattop", unit="V").peaks(1)[0][1]
    assert vrms == pytest.approx(0.7071, rel=0.02)
    assert vpk == pytest.approx(1.0, rel=0.02)


def test_spectrum_dc_removed():
    sp = spectrum(_sine(), 100e3, unit="V")
    assert sp.amplitude[0] < 1e-3
    keep = spectrum(_sine(), 100e3, unit="V", remove_dc=False)
    assert keep.amplitude[0] > 0.05


def test_spectrum_peak_frequency_interpolated():
    sp = spectrum(_sine(f=1000.3), 100e3)
    f, _ = sp.peaks(1)[0]
    assert abs(f - 1000.3) < 0.1       # bin = 1 Hz


def test_peaks_skip_sidelobes_and_honour_min_freq():
    v = _sine(f=1000, harmonics=[(3, 0.3)])
    pk = spectrum(v, 100e3).peaks(2)
    assert [round(f) for f, _ in pk] == [1000, 3000]
    assert round(spectrum(v, 100e3).peaks(1, min_freq=2000)[0][0]) == 3000


def test_thd_of_square_wave():
    sp = spectrum(square(n=100_000), 1e6)
    assert sp.thd(harmonics=10) == pytest.approx(43.8, abs=3)       # harmonics 2..11: odd ones 1/k


def test_thd_with_known_harmonics():
    v = _sine(f=1000, harmonics=[(2, 0.03), (3, 0.04)])
    assert spectrum(v, 100e3, window="flattop").thd() == pytest.approx(5.0, abs=0.2)
    assert spectrum(v, 100e3, window="flattop").thd(fundamental=1000) == pytest.approx(5.0, abs=0.2)


def test_thd_of_pure_sine_is_small():
    assert spectrum(_sine(f=1000), 100e3).thd() < 0.5


def test_spectrum_rejects_unknown_window_or_unit():
    with pytest.raises(ValueError, match="window"):
        spectrum(_sine(), 100e3, window="kaiser")
    with pytest.raises(ValueError, match="unit"):
        spectrum(_sine(), 100e3, unit="dBm")


def test_stats_and_spectrum_fast_on_8M():
    n = 8_000_000
    rng = np.random.default_rng(0)
    v = np.where(np.arange(n) % 250_000 < 125_000, 5.0, 0.0) + rng.normal(0, 0.05, n)
    t0 = time.perf_counter()
    describe(cycles(v, 250e6).period)
    histogram(v, count=0.08)
    assert time.perf_counter() - t0 < 5
    t0 = time.perf_counter()
    sp = spectrum(v, 250e6)
    sp.peaks(5)
    sp.thd()
    assert time.perf_counter() - t0 < 5


def test_the_line_at_0_hz_is_the_mean():
    t = np.arange(1000) / 1000
    for unit in ("V", "Vrms"):
        sp = spectrum(0.7 + np.sin(2 * np.pi * 50 * t), 1000, unit=unit, remove_dc=False, window="rect")
        assert sp.amplitude[0] == pytest.approx(0.7)


def test_as_many_harmonics_as_asked_for():
    """`harmonics=3`: the 2nd, the 3rd and the 4th."""
    sp = spectrum(_sine(f=1000, harmonics=[(4, 0.1), (5, 0.5)]), 100e3, window="flattop")
    assert sp.thd(harmonics=2) < 0.1
    assert sp.thd(harmonics=3) == pytest.approx(10, abs=0.2)


def test_the_windows_are_the_textbook_ones():
    """A tone between two lines shows it: how far the lines beside it are down is a matter of the window alone."""
    from metrideck.analysis import _window
    n = 8                                       # periodic: the symmetric window of n + 1 without its last value
    for name, known in (("hann", np.hanning), ("hamming", np.hamming), ("blackman", np.blackman)):
        np.testing.assert_allclose(_window(name, n), known(n + 1)[:-1], atol=1e-12, err_msg=name)
    a, x = (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368), 2 * np.pi * np.arange(n) / n
    flattop = sum((-1) ** k * c * np.cos(k * x) for k, c in enumerate(a))       # as in SciPy and MATLAB
    np.testing.assert_allclose(_window("flattop", n), flattop, atol=1e-12)


def test_the_standard_deviation_is_that_of_these_values():
    """Not the estimate for others from the same source, which divides by one less."""
    from metrideck.analysis import describe
    assert describe([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]).std == pytest.approx(2.0)


def test_a_record_with_very_fine_resolution_has_a_bounded_histogram():
    """Issue #93: one bin per count made billions of bins of a 32-bit file."""
    v = np.array([-1.0, 0.0, 0.0, 1.0])
    edges, counts = histogram(v, count=2.0 / 2**31)
    assert len(counts) <= 65_536 and len(edges) == len(counts) + 1
    assert counts.sum() == len(v) and edges[0] < v.min() and edges[-1] > v.max()
    widths = np.diff(edges)
    np.testing.assert_allclose(widths, widths[0], rtol=1e-6)


def test_a_16_bit_record_still_has_one_bin_per_count():
    count = 0.001
    edges, counts = histogram(np.array([-32768, 0, 32767]) * count, count=count)
    assert len(counts) == 65_536
    np.testing.assert_allclose(np.diff(edges), count)
