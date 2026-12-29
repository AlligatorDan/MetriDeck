"""Numbers that were wrong without a word: units, limits that are no numbers, measurements at the end of a record."""
from __future__ import annotations

import math

import numpy as np
import pytest

from metrideck import analysis
from metrideck.arb import ARB_POINTS, arb_block, arb_codes
from metrideck.scope import Scope
from metrideck.units import format_eng, parse_eng, parse_reply, parse_unit
from metrideck.waveform import Capture, Trace


# ---- units and replies -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("mu", ["u", "\u00b5", "\u03bc"])
def test_every_way_to_write_micro(mu):
    assert parse_eng(f"500{mu}") == pytest.approx(5e-4)
    assert parse_unit(f"{mu}V") == ("V", 1e-6)


def test_a_number_that_is_too_large_is_not_infinite():
    with pytest.raises(ValueError, match="too large"):
        parse_eng("1e999")


def test_beyond_giga_there_is_an_exponent_and_no_wrong_prefix():
    assert format_eng(2.5e12, "Hz") == "2.5e+12 Hz"
    assert format_eng(2.5e9, "Hz") == "2.5 GHz"


@pytest.mark.parametrize("text, unit", [("mV", ("V", 1e-3)), ("MV", ("V", 1e6)), ("kOhm", ("Ω", 1e3)), ("s", ("s", 1.0)),
                                        ("S", ("S", 1.0)), ("dBV", ("dBV", 1.0)), ("rpm", None), ("mdB", None), ("", None)])
def test_a_unit_and_its_prefix(text, unit):
    assert parse_unit(text) == (unit and (unit[0], pytest.approx(unit[1])))


@pytest.mark.parametrize("reply, value, unit", [
    ("5.0", 5.0, ""), ("+1.25E-03", 1.25e-3, ""), ("5.12 mV", 5.12e-3, "V"), ("CH1:VOLT 5.0", 5.0, ""),
    ("C1:VDIV 5.00E-01V", 0.5, "V"), ("VOLT=5.12 mV", 5.12e-3, "V"), ("3.3 VDC", 3.3, "V"), ("2 kOhm", 2000.0, "Ω"),
    ("1.00E+09Sa/s", 1e9, ""), ("10 Mpts", 1e7, "")])
def test_the_number_in_a_reply(reply, value, unit):
    assert parse_reply(reply) == (pytest.approx(value), unit)


@pytest.mark.parametrize("reply", ["", "ERR", "-113,\"Undefined header\"", "ERROR 5", "CMD ERR 5", "1.0,2.0", "3.3 3.4", "5 rpm",
                                   "CH1", "5 MV", "12:30:00", "0x10"])
def test_a_reply_without_one_clear_number_is_refused(reply):
    """The first digits of an error message used to be the reading."""
    with pytest.raises(ValueError):
        parse_reply(reply)


# ---- limits that are no numbers -----------------------------------------------------------------------------------
SQUARE = np.tile(np.r_[np.zeros(50), np.ones(50)], 20)


@pytest.mark.parametrize("search", [
    lambda: analysis.pulses(SQUARE, 1e6, width_lt=math.nan), lambda: analysis.pulses(SQUARE, 1e6, width_gt=math.nan),
    lambda: analysis.gaps(SQUARE, 1e6, longer_than=math.nan), lambda: analysis.period_outliers(SQUARE, 1e6, tol=math.nan),
    lambda: analysis.period_outliers(SQUARE, 1e6, expected=math.nan)])
def test_a_search_with_a_limit_that_is_no_number_does_not_find_nothing(search):
    with pytest.raises(ValueError, match="not a number"):
        search()


def test_a_check_with_a_limit_that_is_no_number_does_not_pass():
    with Scope.open(fake=True) as scope:
        for low, high in ((math.nan, 1.0), (0.0, math.nan), (2.0, 1.0)):
            with pytest.raises(ValueError, match="limits"):
                scope.check(1, "vpp", low, high)


def test_a_record_without_one_whole_cycle_has_no_good_periods():
    """Nothing was found in it, and the check for outliers passed."""
    with pytest.raises(analysis.UnusableSignal, match="two rising edges"):
        analysis.period_outliers(np.r_[np.zeros(50), np.ones(50)], 1e6)
    assert analysis.period_outliers(SQUARE, 1e6) == []


@pytest.mark.parametrize("answer", ["nan", "9.9E37", "9.91e37", "inf"])
def test_the_scopes_word_for_no_value_is_no_value(answer, monkeypatch):
    with Scope.open(fake=True) as scope:
        real = scope.transport.query
        monkeypatch.setattr(scope.transport, "query", lambda cmd: answer if "ITEM? " in cmd else real(cmd))
        assert scope.measure(1, "vpp", invalid="none") == {"vpp": None}


# ---- edges that the record cuts off ------------------------------------------------------------------------------------
def _trace(volts, srate=1e6, unit="V") -> Trace:
    return Trace(1, np.asarray(volts, float), srate, 1.0, 0.0, unit=unit)


def _ramp(n):
    return np.linspace(0, 1, n)


def test_an_edge_that_is_cut_off_has_no_rise_time():
    """A record that starts at 40 % of an edge made it look faster than it is."""
    whole = _trace(np.r_[np.zeros(100), _ramp(101), np.ones(100)])
    assert whole.rise_time() == pytest.approx(80e-6, rel=0.03)
    cut = np.r_[_ramp(101)[40:], np.ones(100), _ramp(101)[::-1], np.zeros(100)]
    assert _trace(cut).rise_time() is None
    assert _trace(cut).fall_time() == pytest.approx(80e-6, rel=0.03)
    both = np.r_[cut, _ramp(101), np.ones(100)]
    assert _trace(both).rise_time() == pytest.approx(80e-6, rel=0.03), "the whole edge counts, the cut one does not"


def test_rms_of_small_values_in_single_precision():
    volts = np.full(100_000, 1.1, np.float32)
    assert Trace(1, volts, 1e6, 1.0, 0.0).rms() == pytest.approx(1.1, rel=1e-6)
    assert Trace(1, np.full(100, 1e-25, np.float32), 1e6, 1.0, 0.0).rms() == pytest.approx(1e-25, rel=1e-6)


# ---- spectrum -------------------------------------------------------------------------------------------------------
def _tone(cycles, distortion=0.0, n=4000):
    phase = 2 * np.pi * cycles * np.arange(n) / n
    return np.sin(phase) + distortion * np.sin(3 * phase)


@pytest.mark.parametrize("window", ["hann", "flattop"])
def test_thd_does_not_take_the_fundamental_for_a_harmonic(window):
    """With few cycles the skirt of the fundamental was read as distortion: a pure sine had several per cent."""
    for cycles in (12, 20, 50):
        assert analysis.spectrum(_tone(cycles), 1e6, window=window).thd() < 0.2
        assert analysis.spectrum(_tone(cycles, 0.1), 1e6, window=window).thd() == pytest.approx(10, abs=0.3)


def test_thd_of_too_few_cycles_is_refused():
    with pytest.raises(ValueError, match="cycles"):
        analysis.spectrum(_tone(2), 1e6, window="flattop").thd()


def test_thd_without_any_harmonic_in_reach_is_not_zero():
    with pytest.raises(ValueError, match="harmonic"):
        analysis.spectrum(_tone(1500), 1e6, window="hann").thd()


def test_a_peak_is_not_higher_than_the_line_beside_it():
    """The parabola through the slope of another peak has its top (or its lowest point) somewhere else."""
    spectrum = analysis.spectrum(_tone(20.3), 1e6, window="hann", unit="V")
    top = int(np.argmax(spectrum.amplitude))
    for k in (top - 2, top - 1, top + 1, top + 2):
        freq, amplitude = spectrum._peak_at(k)
        assert (freq, amplitude) == (pytest.approx(spectrum.freq[k]), pytest.approx(spectrum.amplitude[k]))


# ---- files --------------------------------------------------------------------------------------------------------
def _capture(**traces) -> Capture:
    return Capture(traces={tr.channel: tr for tr in traces.values()}, triggered=True)


def test_a_csv_has_all_the_digits_and_the_unit(tmp_path):
    volts = 3.0 + np.arange(5) * 1e-7
    current = Trace(2, np.arange(5) * 1e-3, 1e9, 1.0, 0.0, unit="A")
    _capture(a=_trace(volts, srate=1e9), b=current).to_csv(tmp_path / "c.csv")
    head, *rows = (tmp_path / "c.csv").read_text().splitlines()
    assert head == "time_from_trigger,ch1,ch2 (A)"
    assert len({row.split(",")[1] for row in rows}) == 5, "six digits made one value of them"
    from metrideck.importers import import_capture
    again = import_capture(tmp_path / "c.csv").capture
    assert again.ch2.unit == "A" and again.ch2.volts == pytest.approx(current.volts)
    assert again.ch1.volts == pytest.approx(volts, abs=1e-9)


def test_a_csv_of_channels_of_different_length_is_refused(tmp_path):
    longer = Trace(2, np.zeros(9), 1e6, 1.0, 0.0)
    with pytest.raises(ValueError, match="same length"):
        _capture(a=_trace(np.zeros(5)), b=longer).to_csv(tmp_path / "c.csv")
    assert not (tmp_path / "c.csv").exists()


def test_a_save_that_fails_leaves_the_file_that_was_there(tmp_path, monkeypatch):
    path = tmp_path / "keep"
    _capture(a=_trace([1, 2, 3])).save(path)
    assert Capture.load(tmp_path / "keep.npz").ch1.volts == pytest.approx([1, 2, 3])

    def disk_full(fh, **arrs):
        fh.write(b"half")
        raise OSError("no space left on device")
    monkeypatch.setattr(np, "savez_compressed", disk_full)
    with pytest.raises(OSError, match="no space"):
        _capture(a=_trace([4, 5, 6])).save(path)
    monkeypatch.undo()
    assert Capture.load(tmp_path / "keep.npz").ch1.volts == pytest.approx([1, 2, 3])
    assert [p.name for p in tmp_path.iterdir()] == ["keep.npz"]


def test_an_arbitrary_waveform_of_samples_is_not_cut_to_codes():
    """-1..1 as codes is 0 almost everywhere."""
    samples = np.linspace(0, 1, ARB_POINTS)
    with pytest.raises(ValueError, match="arb_codes"):
        arb_block(samples)
    assert arb_block(arb_codes(samples)) and arb_block(np.asarray(arb_codes(samples), float))
