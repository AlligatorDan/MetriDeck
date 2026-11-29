"""Units and labels of analysis results depend on the tool and kind that produced them."""
import pytest

from hantek_dso2000.desk import quantities as q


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
    from hantek_dso2000.desk.capture_tab import next_name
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
