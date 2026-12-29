"""What a CSV file says about its columns is used, or the file is refused: never ignored without a word."""
from __future__ import annotations

import numpy as np
import pytest

from metrideck.importers import ImportFormatError, import_capture


def _import(tmp_path, text: str, encoding: str = "utf-8"):
    path = tmp_path / "scope.csv"
    path.write_text(text, encoding=encoding, newline="")
    return import_capture(path).capture


def _table(header: str, times, row=lambda i: str(10 + i), sep: str = ",") -> str:
    return header + "\n" + "".join(f"{t}{sep}{row(i)}\n" for i, t in enumerate(times))


# ---- headings ------------------------------------------------------------------------------------

@pytest.mark.parametrize("heading", [
    "t (ms)", "t_ms", "t(ms)", "t [ms]", "t/ms", "T (MS)", "t-axis (ms)", "t_rel (ms)", "X (ms)", "X_ms", "X-axis (ms)",
    "Second (ms)", "seconds (ms)", "Timestamp (ms)", "ms", "msec", "milliseconds", "Zeit (ms)", "Zeit seit Start (ms)",
    "Horizontal (ms)", "dt (ms)", "Time-ms", "Time ms.", "Time_msecs", "Time_millisec", "# Time (ms)", "Time for run 3 (ms)",
])
def test_every_way_to_write_a_time_in_ms(tmp_path, heading):
    capture = _import(tmp_path, _table(f"{heading},CH2 (mA)", range(10)))
    assert set(capture.traces) == {2}
    trace = capture.traces[2]
    assert (trace.unit, trace.srate, trace.volts[0]) == ("A", pytest.approx(1000), pytest.approx(0.010))


@pytest.mark.parametrize("header", [
    "Time_hours,CH1", "Time hours,CH1", "Time/hours,CH1", "Time_h,CH1", "Time_days,CH1", "Time_fs,CH1", "Time_div,CH1",
    "Time_samples,CH1", "Time (s) (hours),CH1", "Time (s) [hr],CH1", "Time (s) (ms),CH1", "Time,CH1\nhours,V",
    "Time,CH1\nks,V", "Time,CH1\nsamples,V", "Time (ms),CH1\ns,V",
])
def test_a_time_unit_that_is_not_understood_is_refused(tmp_path, header):
    with pytest.raises(ImportFormatError, match="time unit"):
        _import(tmp_path, _table(header, range(10)))


@pytest.mark.parametrize("header", ["Frequency (Hz),CH1 (dB)", "Sample,CH1,CH2", "Index,CH1"])
def test_a_first_column_that_is_no_time_is_refused(tmp_path, header):
    row = (lambda i: f"{i},{i}") if header.count(",") == 2 else str
    with pytest.raises(ImportFormatError, match="not a time"):
        _import(tmp_path, _table(header, range(10), row))


def test_remarks_between_the_headings_and_the_units(tmp_path):
    trace = _import(tmp_path, _table("Time,CH1\n# probe on R12\nms,mV", range(10))).ch1
    assert (trace.srate, trace.volts[0]) == (pytest.approx(1000), pytest.approx(0.010))
    trace = _import(tmp_path, _table("Time (ms),CH2 (mA)\n# a\n# b, c\n# d\n# e", range(10))).traces[2]
    assert (trace.srate, trace.unit) == (pytest.approx(1000), "A")


@pytest.mark.parametrize("header,channels", [
    ("Time (ms),1,2", {1: 1, 2: 2}), ("Time (ms),3,4", {3: 1, 4: 2}), (",CH3,CH4", {3: 1, 4: 2}),
    ("Source,CH2,CH4\nt (ms),mV,mA", {2: 0.001, 4: 0.002}),
])
def test_channels_named_by_a_number_or_beside_an_empty_cell(tmp_path, header, channels):
    capture = _import(tmp_path, _table(header, range(10), lambda i: "1,2"))
    assert {ch: trace.volts[0] for ch, trace in capture.traces.items()} == pytest.approx(channels)


def test_a_setting_with_the_word_time_is_not_a_heading(tmp_path):
    trace = _import(tmp_path, "Time Base,1\n" + "".join(f"{i * 1e-3:g},{i}\n" for i in range(10))).ch1
    assert trace.srate == pytest.approx(1000) and len(trace.volts) == 10


# ---- units of the channels -----------------------------------------------------------------------

@pytest.mark.parametrize("header,unit,value", [
    ("Time (s),CH1 (mv)", "V", 0.1), ("Time (s),CH1 (ma)", "A", 0.1), ("Time (s),CH1 (ua)", "A", 1e-4),
    ("Time (s),CH1 (kv)", "V", 1e5), ("Time (s),CH1 (a)", "A", 100), ("Time (s),CH1 (MV)", "V", 1e8),
    ("Time (s),ch1_mv", "V", 0.1), ("Time,CH1\ns,mv", "V", 0.1), ("Vertical Units,mv\nTime (s),CH1", "V", 0.1),
    ("Time (s),CH1 mV", "V", 0.1), ("Time (s),C1_mA", "A", 0.1), ("Time (s),I_load_mA", "A", 0.1),
    ("Time (s),Voltage_mV", "V", 0.1), ("Time (s),CH1 (millivolts)", "V", 0.1), ("Time (s),CH1 (milliamp)", "A", 0.1),
    ("Time (s),CH1 (k\u2126)", "Ω", 1e5), ("Time (s),CH1 (\u2126)", "Ω", 100), ("Time (s),CH1 (mS)", "S", 0.1),
    ("Time (s),CH1 (kHz)", "Hz", 1e5), ("Time (s),CH1 (mhz)", "Hz", 1e8), ("Time (s),CH1 (deg)", "deg", 100),
    ("Time (s),Channel A", "V", 100), ("Time (s),CH1 (filtered)", "V", 100), ("Time (s),CH1 max", "V", 100),
])
def test_units_as_people_write_them(tmp_path, header, unit, value):
    trace = _import(tmp_path, _table(header, range(10), lambda i: "100")).ch1
    assert (trace.unit, trace.volts[0]) == (unit, pytest.approx(value))


# ---- the character between the columns ------------------------------------------------------------

_EUROPEAN = "".join(f"{i},5;{i}5,5\n" for i in range(10))


@pytest.mark.parametrize("text", [
    "Time (ms);CH1 (mV)\n" + _EUROPEAN + "End of export\n",
    "Time (ms);CH1 (mV)\n" + _EUROPEAN + "# end\n# made by, somebody\n",
    "Note: a, b\nTime (ms);CH1 (mV)\n" + _EUROPEAN,
    "Time (ms)\tCH1 (mV)\n" + _EUROPEAN.replace(";", "\t"),
    "Note: a, b\nTime (ms)\tCH1 (mV)\n" + _EUROPEAN.replace(";", "\t"),
], ids=["footer", "remarks", "comma above", "tab", "tab, comma above"])
def test_decimal_commas(tmp_path, text):
    capture = _import(tmp_path, text)
    assert set(capture.traces) == {1}
    assert capture.ch1.srate == pytest.approx(1000)
    np.testing.assert_allclose(capture.ch1.volts, [(i * 10 + 5.5) / 1000 for i in range(10)])


def test_decimal_commas_in_the_files_of_the_makers(tmp_path):
    trace = _import(tmp_path, "X;CH1;Start;Increment\nSequence;Volt;-2,5e-03;1e-06\n"
                    + "".join(f"{i};{i},5;;\n" for i in range(10))).ch1
    assert (trace.srate, trace.volts[3]) == (pytest.approx(1e6), 3.5)
    trace = _import(tmp_path, "Record Length;10;Points;0,000;0,5\nSample Interval;0,001;s;0,001;1,5\n"
                    + "".join(f";;;0,00{i};{i},5\n" for i in range(2, 10))).ch1
    assert (trace.srate, trace.volts[3]) == (pytest.approx(1000), 3.5)


# ---- lines that are missing, or there twice --------------------------------------------------------

@pytest.mark.parametrize("n", [5, 6, 10, 50, 1000])
@pytest.mark.parametrize("unit", [1, 0.001])
def test_one_missing_line_leaves_a_gap(tmp_path, n, unit):
    digits = 0 if unit == 1 else 3
    text = "Time (s),CH1\n" + "".join(f"{i * unit:.{digits}f},{i}\n" for i in range(n) if i != n // 2)
    trace = _import(tmp_path, text).ch1
    assert len(trace.volts) == n and trace.srate == pytest.approx(1 / unit)
    assert np.flatnonzero(np.isnan(trace.volts)).tolist() == [n // 2]


@pytest.mark.parametrize("n", [4, 10, 50, 1000])
@pytest.mark.parametrize("twice", [0, 0.5])
def test_a_line_that_is_there_twice_is_refused(tmp_path, n, twice):
    times = sorted([*range(n), int(n * twice)])
    with pytest.raises(ImportFormatError, match="twice|evenly"):
        _import(tmp_path, _table("Time (s),CH1", times))


@pytest.mark.parametrize("dt", [1.1, 1.25, 1.01, 0.9, 0.8, 2 / 3, 1.5, 1.6, 0.3, 0.07])
@pytest.mark.parametrize("start", [0.0, 0.3, -17.6])
def test_an_even_time_printed_with_too_few_digits_is_still_accepted(tmp_path, dt, start):
    n = 1000
    trace = _import(tmp_path, _table("Time (ms),CH1", [f"{start + i * dt:.0f}" for i in range(n)], lambda i: str(i % 7))).ch1
    assert len(trace.volts) == n and not np.isnan(trace.volts).any()
    assert trace.srate == pytest.approx(1000 / dt, rel=2 / n)


def test_a_sample_interval_in_the_file_decides_whether_it_is_rounding(tmp_path):
    rows = _table("Time (s),CH1", [0, 1, 2, 4, 5])
    trace = _import(tmp_path, "Sample Interval,1.25\n" + rows).ch1
    assert len(trace.volts) == 5 and trace.srate == pytest.approx(0.8)
    trace = _import(tmp_path, "Sample Interval,1\n" + rows).ch1
    assert len(trace.volts) == 6 and np.isnan(trace.volts[3])


def test_a_gap_far_from_the_trigger(tmp_path):
    """Eight digits are more than a float32 has: these times were not rounded to one."""
    times = [f"{10 + i * 1e-6:.8f}" for i in range(20)]
    trace = _import(tmp_path, _table("Time (s),CH1", times[:10] + times[11:])).ch1
    assert len(trace.volts) == 20 and np.isnan(trace.volts[10]) and trace.srate == pytest.approx(1e6, rel=1e-3)
    with pytest.raises(ImportFormatError, match="evenly"):
        _import(tmp_path, _table("Time (s),CH1", times[:10] + times[9:]))


def test_times_computed_in_float32(tmp_path):
    times = [repr(float(np.float32(1.0 + i * 1e-6))) for i in range(1000)]
    trace = _import(tmp_path, _table("Time (s),CH1", times)).ch1
    assert len(trace.volts) == 1000 and trace.srate == pytest.approx(1e6, rel=1e-3)


@pytest.mark.parametrize("n", [5, 10, 1000])
def test_the_sequence_of_a_rigol_file_is_counted(tmp_path, n):
    head = "X,CH1,Start,Increment\nSequence,Volt,0,1e-6\n"
    lines = [f"{i},{i}\n" for i in range(n)]
    trace = _import(tmp_path, head + "".join(lines[:n // 2] + lines[n // 2 + 1:])).ch1
    assert len(trace.volts) == n and np.flatnonzero(np.isnan(trace.volts)).tolist() == [n // 2]
    assert trace.srate == pytest.approx(1e6)
    with pytest.raises(ImportFormatError, match="twice|evenly"):
        _import(tmp_path, head + "".join(lines[:n // 2] + lines[n // 2 - 1:]))


def test_a_rigol_file_with_the_time_in_x(tmp_path):
    trace = _import(tmp_path, "X,CH1,Start,Increment\nSecond,Volt,-2.5e-3,1e-6\n"
                    + "".join(f"{-2.5e-3 + i * 1e-6:.6e},{i}\n" for i in range(10))).ch1
    assert trace.srate == pytest.approx(1e6) and trace.trigger_index == 2500


@pytest.mark.parametrize("bad", ["NaN", "", "inf", "OL"])
def test_a_sample_without_its_time_is_refused(tmp_path, bad):
    times = [f"{i * 1e-3:.3f}" for i in range(10)]
    times[5] = bad
    with pytest.raises(ImportFormatError, match="has no time"):
        _import(tmp_path, _table("Time (s),CH1", times))


def test_words_after_the_numbers_are_no_samples(tmp_path):
    trace = _import(tmp_path, _table("Time (s),CH1", range(10)) + "Mean,14.5\nEnd of file\n").ch1
    assert len(trace.volts) == 10


# ---- samples without a reading ---------------------------------------------------------------------

@pytest.mark.parametrize("reading", ["NaN", "", "OL", "---", "inf", "-inf"])
def test_overloaded_from_the_first_sample(tmp_path, reading):
    trace = _import(tmp_path, _table("Time (s),CH1", range(10), lambda i: reading if i < 2 else str(i))).ch1
    assert len(trace.volts) == 10 and trace.trigger_index == 0
    assert np.flatnonzero(np.isnan(trace.volts)).tolist() == [0, 1]


def test_overloaded_from_the_first_sample_in_a_tektronix_file(tmp_path):
    trace = _import(tmp_path, "Record Length,10,Points,0.000,NaN\nSample Interval,0.001,s,0.001,1\n"
                    + "".join(f",,,0.00{i},{i}\n" for i in range(2, 10))).ch1
    assert len(trace.volts) == 10 and np.isnan(trace.volts[0]) and trace.srate == pytest.approx(1000)


def test_a_channel_without_any_reading_does_not_vanish(tmp_path):
    capture = _import(tmp_path, _table("Time (s),CH1,CH2", range(10), lambda i: f"{i},OL"))
    assert set(capture.traces) == {1, 2} and np.isnan(capture.traces[2].volts).all()


def test_more_columns_than_headings_are_refused(tmp_path):
    with pytest.raises(ImportFormatError, match="more columns"):
        _import(tmp_path, _table("Time (s),CH1", range(10), lambda i: f"{i},999"))


def test_the_time_unit_of_a_tektronix_file(tmp_path):
    text = "Record Length,10,Points,0,1\nHorizontal Units,ms,,1,1\n" + "".join(f",,,{i},{i}\n" for i in range(2, 10))
    assert _import(tmp_path, text).ch1.srate == pytest.approx(1000)
