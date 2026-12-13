"""Units and labels of analysis results depend on the tool and kind that produced them."""
import pytest

from metrideck.desk import quantities as q


def test_period_statistics_are_seconds():
    p = {"kind": "periods"}
    assert q.fmt_result("stats", p, "mean", 1.0e-3) == "1 ms"
    assert q.fmt_result("stats", p, "std", 34.99e-9) == "34.99 ns"
    assert q.fmt_result("stats", p, "freq", 1000.0) == "1 kHz"
    assert q.fmt_result("stats", p, "count", 8) == "8"


def test_width_statistics_use_micro_sign():
    assert q.fmt_result("stats", {"kind": "widths"}, "mean", 497.4e-6) == "497.4 µs"


def test_duty_is_percent():
    assert q.fmt_result("stats", {"kind": "duty"}, "mean", 49.74) == "49.74 %"
    assert q.fmt_result("measurements", {}, "duty", 49.74) == "49.74 %"


def test_histogram_min_max_are_volts():
    assert q.fmt_result("stats", {"kind": "histogram"}, "max", 5.2) == "5.2 V"
    assert q.fmt_result("stats", {"kind": "histogram"}, "bins", 67) == "67"


def test_thd_is_percent_not_si_prefixed():
    assert q.fmt_result("spectrum", {"unit": "dBV"}, "thd_pct", 0.2656) == "0.2656 %"


def test_spectrum_peaks():
    p = {"unit": "dBV"}
    assert q.fmt_result("spectrum", p, "peak1_hz", 2000.0) == "2 kHz"
    assert q.fmt_result("spectrum", p, "peak1_amp", -9.04) == "-9.0 dBV"
    assert q.fmt_result("spectrum", {"unit": "Vrms"}, "peak1_amp", 0.35) == "350 mVrms"
    assert q.label("peak2_hz") == "Peak 2 frequency"


def test_spectrum_rows_show_harmonics_thd_and_peaks_relative_to_the_fundamental():
    summ = {"peak1_hz": 2000.0, "peak1_amp": -9.0, "peak2_hz": 1.343e6, "peak2_amp": -64.0, "thd_pct": 0.27,
            "h1_hz": 2000.0, "h1_amp": -9.0, "h2_hz": 4000.0, "h2_amp": -60.0}
    rows = q.spectrum_rows(summ, "dBV")
    assert rows[0] == ("Fundamental", "2 kHz", "-9.0 dBV", "")
    assert rows[1] == ("THD", "", "0.27 %", "")                     # right after the fundamental
    assert rows[2] == ("Harmonic 2", "4 kHz", "-60.0 dBV", "-51.0 dBc")
    assert rows[3] == ("Other peak 1", "1.343 MHz", "-64.0 dBV", "-55.0 dBc")   # peak 1 = the fundamental: left out
    vrms = q.spectrum_rows({"h1_hz": 1e3, "h1_amp": 1.0, "h2_hz": 2e3, "h2_amp": 0.01}, "Vrms")
    assert vrms[1][3] == "-40.0 dBc"


def test_labels_and_missing_values():
    assert q.label("rise_time") == "Rise time (10–90 %)"
    assert q.label("pk_pk") == "Spread (max − min)"
    assert q.fmt_result("measurements", {}, "freq", None) == "–"


def test_describe():
    assert q.describe("stats", {"kind": "periods"}, 1) == "Statistics – periods, CH1"
    assert q.describe_params({"kind": "pulses", "width_gt": 1e-4}) == "wider than 100 µs"
    assert q.points(400_000) == "400 k"


def test_peaks_near_the_noise_floor_are_flagged():
    summ = {"h1_hz": 1e3, "h1_amp": -10.0, "peak1_hz": 1e3, "peak1_amp": -10.0, "peak2_hz": 155.0,
            "peak2_amp": -70.0, "peak3_hz": 7e3, "peak3_amp": -30.0, "noise_amp": -75.0}
    rows = {r[0]: r for r in q.spectrum_rows(summ, "dBV")}
    assert rows["Noise floor (median)"][2] == "-75.0 dBV"
    assert rows["Other peak 1"][3].endswith("(at the noise floor)")
    assert "noise" not in rows["Other peak 2"][3]


def test_statistics_show_their_spread():
    summ = {"count": 999, "mean": 1e-3, "std": 22.5e-9, "min": 999.96e-6, "max": 1.00002e-3}
    lo = q.fmt_result("stats", {"kind": "periods"}, "min", summ["min"], summ)
    hi = q.fmt_result("stats", {"kind": "periods"}, "max", summ["max"], summ)
    assert lo == "999.96 µs" and hi == "1.00002 ms"
    assert q.fmt_result("stats", {"kind": "periods"}, "std", summ["std"], summ) == "22.5 ns"
    assert q.scaled(497.4e-6, "s") == (497.4, "µs") and q.scaled(49.75, "%") == (49.75, "%")


def test_next_capture_name():
    from metrideck.desk.capture_tab import next_name
    assert next_name("Capture 1") == "Capture 2" and next_name("run 009") == "run 010"

def test_parse_typed_accepts_what_the_app_prints():
    assert q.parse_typed("100 µs", "s") == pytest.approx(100e-6)
    assert q.parse_typed("1 ms", "s") == pytest.approx(1e-3)
    assert q.parse_typed("2.5 V", "V") == 2.5
    assert q.parse_typed("100u", "s") == pytest.approx(100e-6)
    assert q.parse_typed("1e-4", "s") == pytest.approx(1e-4)
    with pytest.raises(ValueError):
        q.parse_typed("s", "s")


def test_measured_frequency_and_period_keep_six_digits():
    assert q.fmt_result("measurements", None, "freq", 999.997) == "999.997 Hz"
    assert q.digits_for("measurements", "vpp", None) == 4


def test_parse_typed_takes_lowercase_volts_and_hertz_but_not_seconds():
    assert q.parse_typed("2.5 v", "V") == 2.5
    assert q.parse_typed("1 khz", "Hz") == pytest.approx(1e3)
    assert q.parse_typed("500 mv", "V") == pytest.approx(0.5)
    with pytest.raises(ValueError):
        q.parse_typed("1 mS", "s")          # 'S' is not stripped: never read as seconds


# ---- G9: units that carry no SI prefix, and G11: the axis names ------------------------------------

def test_units_that_take_no_si_prefix_are_shown_plain():
    assert q.eng(0.0123, "°C") == "0.0123 °C" and q.eng(-6.0, "dBV") == "-6 dBV"
    assert q.fmt(-6.0, "dBV") == "-6.0 dBV"                          # the dB wording, as in a report
    assert q.eng(1.5e-3, "dBm50") == "0.0015 dBm50" and q.eng(0.5, "%") == "0.5 %"
    assert q.eng(12.3, "°") == "12.3 °" and q.eng(0.25, "°F") == "0.25 °F"
    assert q.fmt(0.0123, "°C") == "0.0123 °C" and q.fmt(2.5, "%") == "2.5 %"
    assert q.scaled(0.0123, "°C") == (0.0123, "°C")          # no 'm°C' in a spreadsheet cell either
    for u in ("A", "V", "Hz", "s", "Ω", "Vrms"):             # everything else keeps the SI prefixes
        assert q.eng(0.0123, u) == f"12.3 m{u}"


def test_parse_typed_refuses_a_prefix_on_those_units():
    assert q.parse_typed("12.3 °C", "°C") == pytest.approx(12.3)
    assert q.parse_typed("-6.0 dBV", "dBV") == pytest.approx(-6.0)
    assert q.parse_typed("45", "%") == pytest.approx(45)
    with pytest.raises(ValueError):
        q.parse_typed("12.3 m°C", "°C")
    with pytest.raises(ValueError):
        q.parse_typed("6 mdBV", "dBV")


def test_unit_names_for_chart_axes():
    assert q.unit_name("V") == "Volts" and q.axis_title("V") == "Volts (V)"     # today's title
    for u, name in (("A", "Amps"), ("Ω", "Ohms"), ("F", "Farads"), ("s", "Seconds"), ("Hz", "Hertz"),
                    ("°", "Degrees"), ("°C", "Degrees Celsius"), ("°F", "Degrees Fahrenheit"),
                    ("%", "Percent")):
        assert q.unit_name(u) == name and q.axis_title(u) == f"{name} ({u})"
    assert q.unit_name("dBV") == "dBV" and q.unit_name("dBA") == "dBA"          # a dB unit: its own name
    assert q.unit_name("Wb") == "Wb" and q.axis_title("Wb") == "Wb (Wb)"        # unknown: the unit itself


def test_result_units_follow_the_trace_they_came_from():
    assert q.unit("measurements", {}, "vpp", trace_unit="A") == "A"
    assert q.unit("stats", {"kind": "histogram"}, "max", trace_unit="°C") == "°C"
    assert q.unit("measurements", {}, "freq", trace_unit="A") == "Hz"           # not a trace unit
    assert q.unit("stats", {"kind": "periods"}, "mean") == "s"                  # default: today's answers
    assert q.fmt_result("measurements", {}, "vpp", 2.0, None, trace_unit="A") == "2 A"
    assert q.fmt_result("stats", {"kind": "histogram"}, "max", 0.0123, None, trace_unit="°C") == "0.0123 °C"


def test_readable_fluke_settings_formats_record_keys_and_values():
    raw = {
        "Instrument": "Fluke 123",
        "Fluke identity": "FLUKE 123;V02.04;2009-01-12;English,French",
        "Channel 1 label": "A",
        "Channel 2 label": "B",
        ":CHANnel1:COUPling": "DC",
        ":CHANnel2:COUPling": "AC",
        ":CHANnel1:SCALe": "0.5",
        ":CHANnel2:SCALe": "2",
        ":CHANnel1:POSition": "-3",
        ":CHANnel2:POSition": "1",
        "Fluke first sample (s from trigger)": "-2e-05",
        "Fluke waveform clock": "20261201 193920",
        "A range": "500 mV/div",
        "A position": "-3.00 div",
        "Timebase": "500 µs/div",
        "Serial port": "COM6",
    }
    shown = dict(q.readable_fluke_settings(raw))
    assert shown["Meter"] == "Fluke 123 · firmware V02.04 (2009-01-12)"
    assert shown["A coupling"] == "DC"
    assert shown["B coupling"] == "AC"
    assert shown["A range"] == "500 mV/div"
    assert shown["B range"] == "2 V/div"
    assert shown["A position"] == "-3.00 div"
    assert shown["B position"] == "+1.00 div"
    assert shown["First sample"] == "-20 µs from trigger"
    assert shown["Meter clock"] == "2026-12-01 19:39:20"
    assert shown["Timebase"] == "500 µs/div"
    assert shown["Serial port"] == "COM6"
    for omitted in ("Channel 1 label", "Channel 2 label", ":CHANnel1:COUPling",
                    ":CHANnel1:SCALe", ":CHANnel1:POSition", ":CHANnel2:POSition",
                    "Fluke identity", "Fluke first sample (s from trigger)",
                    "Fluke waveform clock"):
        assert omitted not in shown
    # no duplicate A range or A position
    names = [k for k, _v in q.readable_fluke_settings(raw)]
    assert names.count("A range") == 1
    assert names.count("A position") == 1


def test_readable_fluke_settings_an_empty_identity_keeps_the_instrument():
    shown = dict(q.readable_fluke_settings({"Instrument": "Fluke 123", "Fluke identity": "  "}))
    assert shown.get("Instrument") == "Fluke 123"
    assert "Meter" not in shown


def test_short_channel_label_fluke_fallback_without_both_channel_labels():
    b_only = {"Instrument": "Fluke 123", "Channel 2 label": "B"}
    assert q.short_channel_label(1, b_only) == "A"
    assert q.short_channel_label(2, b_only) == "B"
    assert q.short_channel_label(1, {"Channel 2 label": "B"}) == "A"
    assert q.short_channel_label(2, {"Channel 1 label": "A"}) == "B"
    assert q.short_channel_label(1, {"Instrument": "Hantek DSO2D15"}) == "CH1"


def test_reading_label_names_inputs_and_slots_in_words():
    assert q.reading_label("A.main") == "A Main" and q.reading_label("B.avg") == "B Average"
    assert q.reading_label("A.max_time") == "A Maximum time"
    assert q.reading_label("R2") == "R2"


def test_reading_text_shows_unit_or_dash():
    assert q.reading_text(None, "V") == "–" and q.reading_text(0.699, "V") == "0.699 V"
    assert q.reading_text(3.0, None) == "3" and q.reading_text(1000.0, "Hz") == "1000 Hz"


def test_dimensionless_unit_formatting():
    assert q.eng(-0.03101, "") == "-0.03101"
    assert q.eng(0.001, "") == "0.001"
    assert q.fmt(-0.03101, "") == "-0.03101"
    assert "()" not in q.axis_title("")


def test_dimensionless_value_has_no_si_prefix():
    """F7: a dimensionless value is a plain number, never an SI prefix; fmt shows nan like None."""
    assert q.fmt(-0.03101, "") == "-0.03101"
    assert q.fmt(float("nan")) == "–"
    assert q.fmt(float("nan"), "V") == "–"


def test_huge_digit_channel_is_invalid_not_fatal(int_digit_limit):
    if not int_digit_limit:
        pytest.skip("this Python build has no integer-string digit limit to test")
    assert q.normalize_channel("1" * 5000) is None
    assert q.normalize_channel("-" + "9" * 5000) is None


def test_huge_digit_test_skips_where_no_digit_limit_exists(monkeypatch, request):
    """I3 demo: on a Python build without `sys.get_int_max_str_digits` there is no digit limit to
    test - the fixture reports the limit inactive, and the huge-digit test skips its
    limit-specific assertions instead of failing on that build."""
    import sys
    monkeypatch.delattr(sys, "get_int_max_str_digits", raising=False)
    assert request.getfixturevalue("int_digit_limit") is False
    with pytest.raises(pytest.skip.Exception):
        test_huge_digit_channel_is_invalid_not_fatal(False)


def test_underscore_channel_accepted():
    assert q.normalize_channel("0_1") == 1
    assert q.normalize_channel(" 2 ") == 2


def test_channel_padded_with_separator_control_characters_is_accepted():
    assert q.normalize_channel("\x1c2\x1f") == 2
