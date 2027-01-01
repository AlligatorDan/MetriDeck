"""CSV captures keep their time, their units and their channel numbers, or are refused."""
from __future__ import annotations

import numpy as np
import pytest

from metrideck.records.report import write_trace_csv
from metrideck.importers import ImportFormatError, import_capture
from metrideck.waveform import Capture, Trace


def _import(tmp_path, text: str | bytes, encoding: str = "utf-8"):
    path = tmp_path / "scope.csv"
    path.write_bytes(text if isinstance(text, bytes) else text.encode(encoding))
    return import_capture(path).capture


def _rows(row, n: int = 10) -> str:
    return "".join(row(i) + "\n" for i in range(n))


# ---- time ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("n,digits", [(20_000, 3), (5_000, 4)])
def test_the_rate_of_a_rounded_time_column(tmp_path, n, digits):
    """Rigol prints -5.11e-03 for 200 samples in a row."""
    dt = 5e-8
    text = "X,CH1\nSecond,Volt,\n" + _rows(lambda i: f"{(i - n // 2) * dt + 5e-3:.{digits - 1}e},{i % 7}", n)
    trace = _import(tmp_path, text).ch1
    assert len(trace.volts) == n
    assert trace.srate == pytest.approx(1 / dt, rel=0.02)


@pytest.mark.parametrize("header,scale", [
    ("time_ms,ch1", 1e-3), ("Time [ms],ch1", 1e-3), ("Time (ms),CH1 (V)", 1e-3), ("Time/ms,CH1", 1e-3),
    ("Time (µs),CH1 (V)", 1e-6), ("Time (μs),CH1 (V)", 1e-6), ("time_us,ch1", 1e-6), ("Time (ns),CH1", 1e-9),
    ("time_s,ch1", 1.0), ("time_from_trigger,ch1", 1.0), ("Time (relative) (s),CH1", 1.0),
    ("Time (min),CH1", 60.0), ("time_ps,ch1", 1e-12), ("Time (relative) (ms),CH1", 1e-3), ("Time,Channel A\n(ms),(V)", 1e-3), ("Time,CH1\nms,V", 1e-3),
])
def test_time_units(tmp_path, header, scale):
    trace = _import(tmp_path, f"{header}\n" + _rows(lambda i: f"{i},{i * 0.1:.1f}")).ch1
    assert trace.srate == pytest.approx(1 / scale)
    assert len(trace.volts) == 10


def test_a_file_in_the_windows_code_page(tmp_path):
    trace = _import(tmp_path, "Time (µs),CH1 (V)\n" + _rows(lambda i: f"{i},{i}"), "cp1252").ch1
    assert trace.srate == pytest.approx(1e6)


@pytest.mark.parametrize("header", ["Time (fortnights),CH1", "Time [div],CH1", "Time,CH1\n(div),(V)"])
def test_an_unknown_time_unit_is_refused(tmp_path, header):
    with pytest.raises(ImportFormatError, match="time unit"):
        _import(tmp_path, f"{header}\n" + _rows(lambda i: f"{i},{i}"))


def test_bad_samples_keep_their_place(tmp_path):
    capture = _import(tmp_path, "time_s,ch1,ch2\n" + _rows(
        lambda i: f"{i * 1e-3:g},{'inf' if 3 <= i <= 6 else i},{'' if i == 2 else 1}"))
    assert capture.ch1.srate == pytest.approx(1000)
    np.testing.assert_array_equal(capture.ch1.volts, [0, 1, 2, np.nan, np.nan, np.nan, np.nan, 7, 8, 9])
    np.testing.assert_array_equal(capture.ch2.volts, [1, 1, np.nan, 1, 1, 1, 1, 1, 1, 1])


def test_missing_rows_leave_a_gap(tmp_path):
    trace = _import(tmp_path, "time_s,ch1\n" + "".join(f"{i * 1e-3:g},{i}\n" for i in range(20) if i not in (5, 6))).ch1
    assert trace.srate == pytest.approx(1000) and len(trace.volts) == 20
    assert np.flatnonzero(np.isnan(trace.volts)).tolist() == [5, 6]


@pytest.mark.parametrize("times", [(0, 1, 2, 3, 100, 101), (0.001, 0.01, 0.1, 1, 10), (0, 1, 2, 3.5, 4, 5.5),
                                   (0, 1, 2, 1, 2, 3)])
def test_uneven_time_is_refused(tmp_path, times):
    with pytest.raises(ImportFormatError, match="evenly"):
        _import(tmp_path, "time_s,ch1\n" + "".join(f"{t},{i}\n" for i, t in enumerate(times)))


def test_the_time_column_wins_over_a_sample_interval_that_contradicts_it(tmp_path):
    trace = _import(tmp_path, "Sample Interval,1e-6\nTIME,CH1\n" + _rows(lambda i: f"{i * 1e-5:.6e},{i}")).ch1
    assert trace.srate == pytest.approx(1e5)


def test_metridecks_own_export_comes_back_the_same(tmp_path):
    volts = np.arange(10.0)
    volts[3:7] = np.nan
    Capture({1: Trace(1, volts, 1000.0, 1, 0, trigger_offset=4)}, True).to_csv(tmp_path / "own.csv")
    trace = import_capture(tmp_path / "own.csv").capture.ch1
    np.testing.assert_array_equal(trace.volts, volts)
    assert trace.trigger_index == 4 and trace.srate == pytest.approx(1000)

    write_trace_csv(tmp_path / "amps.csv", Trace(1, np.arange(10.0), 1000.0, 1, 0, unit="A"))
    assert import_capture(tmp_path / "amps.csv").capture.ch1.unit == "A"


# ---- channels ------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,channels", [
    ("time_s,MATH,CH1,CH2\n", {1: 2, 2: 3, 3: 1}),
    ("time_s,CH2,MATH\n", {1: 2, 2: 1}),
    ("time_s,a,b,c\n", {1: 1, 2: 2, 3: 3}),
    ("Source,CH2,CH4\nSecond,Volt,Volt\n", {2: 1, 4: 2}),
    ("Time,CH2,CH4\nSecond,Volt,Volt\n", {2: 1, 4: 2}),
    (",CH3,CH4\nSecond,Volt,Volt\n", {3: 1, 4: 2}),
    ('"Time Scale (s/DIV) =",1E-7,\n"Channel Data","CH 2","CH 3"\n"Time (s)","Voltage (V)","Voltage (V)"\n', {2: 1, 3: 2}),
    ("Time,Channel A,Channel B\n(ms),(V),(V)\n", {1: 1, 2: 2}),
])
def test_channels_keep_their_numbers(tmp_path, text, channels):
    """`channels`: number -> the column of the file, which holds its own number."""
    width = text.strip().splitlines()[-1].count(",")
    capture = _import(tmp_path, text + _rows(lambda i: ",".join([f"{i * 1e-3:g}", *map(str, range(1, width + 1))])))
    assert {ch: trace.volts[0] for ch, trace in capture.traces.items()} == channels


def test_rigol_math_next_to_a_channel(tmp_path):
    capture = _import(tmp_path, "X,CH2,MATH,Start,Increment\nSequence,Volt,Volt,0,1e-6\n" + _rows(
        lambda i: f"{i},{i},{-i}"))
    assert {ch: trace.volts[3] for ch, trace in capture.traces.items()} == {2: 3, 1: -3}
    assert len(capture.traces[2].volts) == 10


def test_a_column_without_a_number_in_it_is_no_channel(tmp_path):
    capture = _import(tmp_path, "Time(s),CH1V,CH2V,t0 = -5e-06, tInc = 1e-06\n" + _rows(lambda i: f"{i * 1e-6:g},{i},2"))
    assert set(capture.traces) == {1, 2}


# ---- amplitude -----------------------------------------------------------------------------------

@pytest.mark.parametrize("header,unit,value", [
    ("Time (s),CH1 (mV)", "V", 0.1), ("Time (s),CH1 [kV]", "V", 1e5), ("Time (s),CH1 (A)", "A", 100),
    ("Time (s),CH1 (mA)", "A", 0.1), ("time_s,value_A", "A", 100), ("time_s,ch1_mV", "V", 0.1), ("time_s,ch1", "V", 100),
    ("Time,Channel A\n(s),(mV)", "V", 0.1), ("Vertical Units,A\nTIME,CH1", "A", 100), ("Time (s),CH1 (dB)", "dB", 100),
    ("Second,Ampere", "A", 100), ("Time (s),CH1 (W)", "W", 100), ("Time (s),CH1 (filtered)", "V", 100),
])
def test_amplitude_units(tmp_path, header, unit, value):
    trace = _import(tmp_path, f"{header}\n" + _rows(lambda i: f"{i * 1e-3:g},100")).ch1
    assert (trace.unit, trace.volts[0]) == (unit, pytest.approx(value))


@pytest.mark.parametrize("heading,unit", [
    ("value_J", "J"), ("value_C", "C"), ("value_V·s", "V·s"), ("value_V²", "V²"), ("value_A/s", "A/s"),
    ("speed (m/s)", "m/s"), ("CH1 (V/s)", "V/s"), ("CH1_V/s", "V/s"), ("ch1_J", "J"),
])
def test_a_unit_that_is_not_known_is_kept_with_a_note(tmp_path, heading, unit):
    """Issue #80: these all became volts without a word."""
    path = tmp_path / "scope.csv"
    path.write_text(f"time_s,{heading}\n" + _rows(lambda i: f"{i * 1e-3:g},100"), encoding="utf-8")
    imported = import_capture(path)
    trace = next(iter(imported.capture.traces.values()))
    assert (trace.unit, trace.volts[0]) == (unit, 100)
    assert repr(unit) in imported.settings["Import notes"]


@pytest.mark.parametrize("name", ["Vout", "Vo", "R1"])
def test_a_name_after_the_channel_is_not_taken_for_a_unit_but_is_said(tmp_path, name):
    path = tmp_path / "scope.csv"
    path.write_text(f"time_s,CH1_{name}\n" + _rows(lambda i: f"{i * 1e-3:g},100"), encoding="utf-8")
    imported = import_capture(path)
    assert imported.capture.ch1.unit == "V" and repr(name) in imported.settings["Import notes"]


@pytest.mark.parametrize("unit", ["J", "V/s"])
def test_a_unit_survives_the_way_out_and_back(tmp_path, unit):
    trace = Trace(1, np.arange(10.0), 1000.0, 1.0, 0.0, unit=unit)
    write_trace_csv(tmp_path / "report.csv", trace)
    Capture({1: trace}, True).to_csv(tmp_path / "capture.csv")
    for name in ("report.csv", "capture.csv"):
        assert next(iter(import_capture(tmp_path / name).capture.traces.values())).unit == unit
