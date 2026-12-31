"""What a check or a measurement says must be true of the signal: the findings of the review before v0.5.2 (K61, K70, K71,
K79 to K82 and the small ones on analysis)."""
import numpy as np
import pytest

from metrideck import analysis
from metrideck import hardware as hw
from metrideck.analysis import UnusableSignal
from metrideck.records import analyses
from metrideck.records.math_channels import _integrate
from metrideck.errors import ProtocolError
from metrideck.fake import FakeTransport
from metrideck.waveform import Capture, Trace, read_transfer

SR = 1e6


def _trap(n=20_000, period=1000, edge=80, high=5.0):
    x = np.arange(n) % period
    return np.interp(x, [0, edge, period / 2, period / 2 + edge, period], [0, 1, 1, 0, 0]) * high


def _trace(v, vdiv=2.0, offset=0.0):
    return Trace(1, np.asarray(v, dtype=float), SR, vdiv, offset)


# ---- runts

@pytest.mark.parametrize("polarity", ["positive", "negative"])
@pytest.mark.parametrize("cut", ["whole", "inside the next pulse"])
def test_the_last_runt_is_found_also_if_the_record_ends_inside_the_next_pulse(polarity, cut):
    v = np.zeros(1000)
    v[100:150] = v[300:350] = 5.0
    v[600:650] = 2.0                            # the runt
    if cut == "inside the next pulse":
        v[900:] = 5.0
    if polarity == "negative":
        v = 5.0 - v
    found = analysis.runts(v, SR, low=1.0, high=4.0, polarity=polarity)
    assert [(e.index, e.value) for e in found] == [(600, 2.0 if polarity == "positive" else 3.0)]


def test_a_runt_that_the_record_cuts_off_is_not_reported():
    v = np.zeros(1000)
    v[:50] = 2.0
    v[400:450] = 5.0
    v[950:] = 2.0
    assert analysis.runts(v, SR, low=1.0, high=4.0) == []


# ---- a level that no edge can pass

@pytest.mark.parametrize("level", [0.3, 0.5, 4.5, 4.7])
def test_a_level_too_close_to_top_or_bottom_is_refused_and_does_not_pass_a_check(level):
    v = _trap()
    v[5200:5203] = 0.0                          # a glitch that the check is there for
    for find in (lambda: analysis.pulses(v, SR, width_lt=10e-6, polarity="negative", level=level),
                 lambda: analysis.gaps(v, SR, longer_than=1.0, level=level),
                 lambda: analysis.period_outliers(v, SR, level=level)):
        with pytest.raises(UnusableSignal, match="too close to the top or bottom"):
            find()


def test_a_level_well_inside_still_finds_the_glitch():
    v = _trap()
    v[5200:5203] = 0.0
    assert len(analysis.pulses(v, SR, width_lt=10e-6, polarity="negative", level=1.0)) == 1


# ---- rise and fall time

def test_rise_time_does_not_depend_on_overshoot_spikes_or_noise():
    clean, k = _trap(), np.arange(20_000) % 1000
    want = _trace(clean).rise_time()
    assert want == pytest.approx(64e-6, abs=1e-6)
    ringing = clean + 1.5 * np.exp(-(k - 80) / 10) * (k >= 80) * (k < 300)
    spike = clean.copy()
    spike[5300] = 7.0
    noisy = clean + np.random.default_rng(1).normal(0, 0.05, len(clean))
    for v in (ringing, spike, noisy):
        assert _trace(v).rise_time() == pytest.approx(want, abs=2e-6)
        assert _trace(v).fall_time() == pytest.approx(want, abs=2e-6)


@pytest.mark.parametrize("wave, share", [(np.sin, 0.295), (lambda x: np.abs((x / np.pi) % 2 - 1), 0.4)])
def test_a_signal_that_never_rests_is_measured_between_its_extremes(wave, share):
    v = wave(2 * np.pi * np.arange(20_000) / 1000)
    assert _trace(v, vdiv=0.5).rise_time() == pytest.approx(share * 1e-3, rel=0.02)


def test_an_edge_that_turns_back_is_not_joined_with_the_next_one():
    """It crosses the middle, falls again and gets through at the second try: neither try is a rise of 200 us."""
    one = np.concatenate([np.zeros(300), np.linspace(0, 3.5, 20), np.linspace(3.5, 0, 20), np.zeros(160),
                          np.linspace(0, 5, 11), np.full(300, 5.0), np.linspace(5, 0, 11), np.zeros(100)])
    tr = _trace(np.tile(one, 5))
    assert tr.rise_time() == pytest.approx(8e-6, abs=2e-6)
    assert _trace(np.tile(one[:520], 5)).rise_time() != pytest.approx(200e-6, rel=0.5)


# ---- spectrum and cycles

def test_the_highest_line_of_a_spectrum_can_be_a_peak():
    v = np.where(np.arange(1000) % 2, 1.0, -1.0) + 0.1 * np.sin(2 * np.pi * np.arange(1000) / 50)
    peaks = analysis.spectrum(v, SR, window="rect", unit="V").peaks(2)
    assert peaks[0] == (SR / 2, pytest.approx(1.0))
    assert peaks[1] == (pytest.approx(SR / 50), pytest.approx(0.1))


@pytest.mark.parametrize("unit, of_one", [("V", 1.0), ("Vrms", 1.0), ("dBV", 0.0)])
def test_dc_and_the_highest_line_have_their_own_rms(unit, of_one):
    dc = analysis.spectrum(np.full(1000, 1.0), SR, window="rect", unit=unit, remove_dc=False)
    assert dc.amplitude[0] == pytest.approx(of_one)
    top = analysis.spectrum(np.where(np.arange(1000) % 2, 1.0, -1.0), SR, window="rect", unit=unit)
    assert top.amplitude[-1] == pytest.approx(of_one)
    sine = analysis.spectrum(np.sin(2 * np.pi * np.arange(1000) / 50), SR, window="rect", unit=unit)
    assert sine.amplitude[20] == pytest.approx({"V": 1.0, "Vrms": 2 ** -0.5, "dBV": -3.0103}[unit], abs=1e-4)


def test_the_index_of_a_cycle_counts_from_the_first_sample_given():
    v = _trap()
    lead = np.concatenate([np.full(37, np.nan), v])
    assert (analysis.cycles(lead, SR).rise_index == analysis.cycles(v, SR).rise_index + 37).all()


# ---- integral

def test_an_integral_ends_at_a_gap_and_starts_at_the_first_value():
    x = np.ones(10)
    assert _integrate(x, 1.0).tolist() == list(range(10))
    x[:2] = np.nan
    x[6] = np.nan
    got = _integrate(x, 1.0)
    assert np.isnan(got[:2]).all() and got[2:6].tolist() == [0, 1, 2, 3] and np.isnan(got[6:]).all()
    assert np.isnan(_integrate(np.full(4, np.nan), 1.0)).all()


# ---- clipping

@pytest.mark.parametrize("offset", [0.0, 3.0, -3.0])
def test_clipping_is_seen_with_an_offset(offset):
    step = 2.0 / hw.COUNTS_PER_DIV
    top, bottom = hw.ADC_MAX * step - offset, hw.ADC_MIN * step - offset
    middle = (top + bottom) / 2
    assert _trace([middle, top, middle], offset=offset).clipped
    assert _trace([middle, bottom, middle], offset=offset).clipped
    assert not _trace([middle, top - 2 * step, bottom + 2 * step], offset=offset).clipped


def test_a_capture_with_a_guessed_scale_does_not_count_as_clipped():
    assert not Trace(1, _trap(), SR, 5 / 6, 0.0).clipped        # an imported CSV: 5 V at "0.833 V/div"


def test_analyse_says_that_a_signal_is_clipped():
    step = 2.0 / hw.COUNTS_PER_DIV
    tr = _trace(np.clip(_trap(high=14.0), hw.ADC_MIN * step, hw.ADC_MAX * step))
    for kind, more in (("runts", {"low": 1.0, "high": 4.0}), ("outside", {"lo": -1.0, "hi": 11.0})):
        assert "clipped" in analyses.run(tr, "events", {"kind": kind, **more}).error
    for tool, params in (("measurements", {}), ("spectrum", {}), ("stats", {"kind": "histogram"})):
        res = analyses.run(tr, tool, params)
        assert res.error is None and "clipped" in res.warning and "clipped" in analyses.entry(res)["warning"]
    clean = analyses.run(_trace(_trap()), "measurements", {})
    assert clean.warning is None and "warning" not in analyses.entry(clean)


# ---- files

def test_a_csv_has_one_time_column_so_other_rates_and_triggers_are_refused(tmp_path):
    a = Trace(1, np.arange(10.0), 1e3, 1.0, 0.0)
    for b in (Trace(2, np.arange(10.0), 2e3, 1.0, 0.0), Trace(2, np.arange(10.0), 1e3, 1.0, 0.0, trigger_offset=2)):
        with pytest.raises(ValueError, match="CH2 has another sample rate or trigger position"):
            Capture({1: a, 2: b}, True).to_csv(tmp_path / "x.csv")
        assert not (tmp_path / "x.csv").exists()
    Capture({1: a, 2: Trace(2, np.arange(10.0), 1e3, 1.0, 0.0)}, True).to_csv(tmp_path / "x.csv")


# ---- packets of the Hantek

class _Packets(FakeTransport):
    """Changes the list of packets of one transfer on the way."""

    def __init__(self, change):
        super().__init__()
        self.depth = 40_000                     # ten packets
        self.change, self.queue = change, None

    def read_raw(self, *a, **k):
        if self.queue is None:
            whole = [super().read_raw(*a, **k)]
            while int(whole[-1][20:29]) + len(whole[-1]) - hw.HEADER_LEN < int(whole[-1][11:20]):
                super().write(hw.WAVEFORM_QUERY)
                whole.append(super().read_raw(*a, **k))
            self.queue = self.change(whole)
        return self.queue.pop(0)


@pytest.mark.parametrize("change", [lambda p: p[:1] + p[:0:-1], lambda p: p[:1] + p[1:2] + p[1:],
                                    lambda p: p[:1] + p[2:] + p[-1:]], ids=["order", "twice", "missing"])
def test_a_packet_that_is_missing_or_repeated_is_no_capture(change):
    t = _Packets(lambda p: p)
    read_transfer(t)                                            # as it comes: fine
    t = _Packets(change)
    with pytest.raises(ProtocolError, match="missing or came twice"):
        read_transfer(t)
