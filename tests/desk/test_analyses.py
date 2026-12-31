import json

import numpy as np
import pytest

from metrideck.records import analyses, report
from metrideck.records.math_channels import evaluate, parse_defs
from metrideck.waveform import Trace
from .conftest import make_capture


def test_measurements_on_square():
    tr = make_capture().ch1
    r = analyses.run(tr, "measurements", {})
    assert r.error is None
    assert r.summary["freq"] == pytest.approx(1000, rel=0.01)
    assert r.summary["vpp"] > 0
    assert set(r.summary) == {"freq", "period", "vpp", "vmin", "vmax", "mean", "rms", "duty", "rise_time"}


def test_events_pulses_found_with_params():
    tr = make_capture().ch1
    r = analyses.run(tr, "events", {"kind": "pulses", "width_gt": 1e-4})
    assert r.error is None
    assert r.events and r.summary["count"] == len(r.events) > 0
    assert r.summary["first_time_s"] == r.events[0].time


def test_events_none_found_is_empty_list_not_error():
    tr = make_capture().ch1
    r = analyses.run(tr, "events", {"kind": "pulses", "width_lt": 1e-6})
    assert r.error is None and r.events == [] and r.summary["count"] == 0
    assert r.summary["first_time_s"] is None


def test_unusable_signal_is_an_error_not_no_events():
    tr = Trace(1, np.zeros(1000), 1e6, 1.0, 0.0)
    r = analyses.run(tr, "events", {"kind": "pulses", "width_gt": 1e-4})
    assert r.error and r.error.startswith("no usable signal on CH1")
    assert r.events is None
    r = analyses.run(tr, "stats", {"kind": "periods"})
    assert r.error and r.summary == {}


def test_stats_kinds():
    tr = make_capture().ch1
    p = analyses.run(tr, "stats", {"kind": "periods"})
    assert p.summary["count"] >= 2 and p.summary["freq"] == pytest.approx(1000, rel=0.01)
    assert set(p.summary) == {"count", "mean", "std", "min", "max", "pk_pk", "freq"}
    d = analyses.run(tr, "stats", {"kind": "duty"})
    assert d.summary["mean"] == pytest.approx(50, abs=2)
    w = analyses.run(tr, "stats", {"kind": "widths", "polarity": "negative"})
    assert w.summary["mean"] == pytest.approx(5e-4, rel=0.05)
    h = analyses.run(tr, "stats", {"kind": "histogram", "bins": 16})
    assert h.summary["bins"] == 16 and h.histogram is not None
    assert h.summary["min"] == pytest.approx(0) and h.summary["max"] == pytest.approx(5)


def test_spectrum_peak_and_thd():
    tr = make_capture().ch2
    r = analyses.run(tr, "spectrum", {})
    assert r.error is None and r.spectrum is not None
    assert r.summary["peak1_hz"] == pytest.approx(1000, rel=0.01)
    assert np.isfinite(r.summary["thd_pct"])
    sq = analyses.run(make_capture().ch1, "spectrum", {"peaks": 3}).summary   # square: several harmonics
    assert "peak3_hz" in sq and "peak4_hz" not in sq


@pytest.mark.parametrize("tool,params", [
    ("bogus", {}), ("events", {"kind": "bogus"}), ("events", {"kind": "pulses"}),
    ("events", {}), ("stats", {"kind": "bogus"}), ("stats", {"kind": "widths", "polarity": "x"}),
    ("spectrum", {"window": "nope"}),
])
def test_bad_caller_input_raises(tool, params):
    with pytest.raises(ValueError):
        analyses.run(make_capture().ch1, tool, params)


def test_entry_rerun_roundtrip():
    cap = make_capture()
    for tool, params, ch in [("events", {"kind": "pulses", "width_gt": 1e-4}, 1), ("spectrum", {}, 2),
                             ("stats", {"kind": "periods"}, 1), ("measurements", {}, 1)]:
        r = analyses.run(cap.channel(ch), tool, params)
        e = analyses.entry(r)
        assert set(e) == {"tool", "channel", "params", "summary", "error", "time"}
        again = json.loads(json.dumps(e))
        assert again == e
        assert analyses.rerun(again, cap).summary == r.summary


def test_key_numbers():
    k = analyses.key_numbers(make_capture().ch1)
    assert set(k) == {"freq", "vpp", "vmin", "vmax", "duty", "rise_time"}
    assert k["freq"] == pytest.approx(1000, rel=0.01)


def test_frequency_digits_follow_the_capture_length():
    """Edges fall on whole samples: a short capture is good to 4 digits, a deep one to 6."""
    assert analyses.timing_digits(make_capture(4000, 1e3).traces[1]) == 4
    assert analyses.timing_digits(make_capture(400_000, 1e3).traces[1]) == 6


def test_key_numbers_frequency_has_the_same_digits_as_measurements():
    tr = make_capture(4000, 1234.5678).traces[1]
    assert analyses.key_numbers(tr)["freq"] == analyses.run(tr, "measurements", {}).summary["freq"]


M1_MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
M1_ADD = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}


def _math_trace(defn, cap):
    return evaluate(parse_defs([defn]), dict(cap.traces))["M1"]


def test_entry_and_rerun_on_math():
    cap = make_capture()
    res = analyses.run(_math_trace(M1_MUL, cap), "measurements", {})
    e = analyses.entry(res, channel="M1", math=M1_MUL)
    assert e["channel"] == "M1" and e["math"] == M1_MUL
    assert analyses.rerun(e, cap, [M1_MUL]).summary == res.summary
    missing = analyses.rerun(e, cap, [])
    assert missing.error and not missing.summary


def test_entry_without_math_keeps_its_keys():
    e = analyses.entry(analyses.run(make_capture().ch1, "measurements", {}))
    assert "math" not in e and e["channel"] == 1


def test_refresh_math_entries():
    cap = make_capture()
    e_m1 = analyses.entry(analyses.run(_math_trace(M1_MUL, cap), "measurements", {}), channel="M1", math=M1_MUL,
                          math_inputs=analyses.math_inputs_for("M1", [M1_MUL]))
    e_ch = analyses.entry(analyses.run(cap.channel(1), "measurements", {}))
    same = analyses.refresh_math_entries([e_m1, e_ch], [M1_MUL], cap)
    assert same[0] is e_m1 and same[1] is e_ch
    changed = analyses.refresh_math_entries([e_m1, e_ch], [M1_ADD], cap)
    assert changed[0]["math"] == M1_ADD and changed[0]["channel"] == "M1"
    assert changed[0]["summary"] == analyses.rerun(changed[0], cap, [M1_ADD]).summary
    assert changed[0]["summary"] != e_m1["summary"]
    assert changed[1] is e_ch
    assert analyses.refresh_math_entries([e_m1, e_ch], [], cap) == [e_ch]


M2_INT = {"id": "M2", "expr": {"op": "integrate", "args": [{"math": "M1"}]}}


def test_refresh_reruns_a_dependant_of_a_changed_definition():
    cap = make_capture()
    defs = [M1_MUL, M2_INT]
    tr = evaluate(parse_defs(defs), dict(cap.traces))["M2"]
    e_m2 = analyses.entry(analyses.run(tr, "measurements", {}), channel="M2", math=M2_INT,
                          math_inputs=analyses.math_inputs_for("M2", [M1_MUL, M2_INT]))
    out = analyses.refresh_math_entries([e_m2], [M1_ADD, M2_INT], cap)
    assert out[0]["math"] == M2_INT and out[0]["math_inputs"] == [M1_ADD]
    assert out[0]["summary"] != e_m2["summary"]
    assert out[0]["summary"] == analyses.rerun(out[0], cap, [M1_ADD, M2_INT]).summary


def test_refresh_gives_a_dependant_of_a_removed_definition_an_error():
    cap = make_capture()
    tr = evaluate(parse_defs([M1_MUL, M2_INT]), dict(cap.traces))["M2"]
    e_m2 = analyses.entry(analyses.run(tr, "measurements", {}), channel="M2", math=M2_INT,
                          math_inputs=analyses.math_inputs_for("M2", [M1_MUL, M2_INT]))
    out = analyses.refresh_math_entries([e_m2], [M2_INT], cap)
    assert len(out) == 1 and out[0]["channel"] == "M2"
    assert out[0]["error"] and "M1" in out[0]["error"]
    assert out[0]["math_inputs"] == []
    assert analyses.refresh_math_entries([e_m2], [M1_MUL, M2_INT], cap) == [e_m2]


def test_refresh_reruns_a_math_entry_saved_without_its_snapshot():
    """An entry made without `math_inputs` is of unknown age: M1 removed -> its error; kept -> re-run once."""
    cap = make_capture()
    e_m2 = analyses.entry(analyses.run(evaluate(parse_defs([M1_MUL, M2_INT]), dict(cap.traces))["M2"],
                                       "measurements", {}), channel="M2", math=M2_INT)
    assert "math_inputs" not in e_m2
    removed = analyses.refresh_math_entries([e_m2], [M2_INT], cap)
    assert removed[0]["error"] and "M1" in removed[0]["error"]
    kept = analyses.refresh_math_entries([e_m2], [M1_MUL, M2_INT], cap)
    assert kept[0] is not e_m2 and kept[0]["summary"] == e_m2["summary"]
    assert kept[0]["math_inputs"] == analyses.math_inputs_for("M2", [M1_MUL, M2_INT])


def test_unrelated_edit_leaves_a_snapshotted_entry_untouched():
    cap = make_capture()
    m3 = {"id": "M3", "expr": {"op": "neg", "args": [{"ch": 1}]}}
    before = [M1_MUL, M2_INT]
    tr = evaluate(parse_defs(before), dict(cap.traces))["M2"]
    e_m2 = analyses.entry(analyses.run(tr, "measurements", {}), channel="M2", math=M2_INT,
                          math_inputs=analyses.math_inputs_for("M2", before))
    e_ch = analyses.entry(analyses.run(cap.channel(1), "measurements", {}))
    out = analyses.refresh_math_entries([e_ch, e_m2], before + [m3], cap)
    assert out[0] is e_ch and out[1] is e_m2


def test_math_derivative_histogram_and_tiny_scale_measurements():
    srate = 100_000.0
    t = np.arange(1000) / srate
    # 10 kV/s slope derivative on a trace with fine sample_resolution
    tr = Trace(1, np.sin(2 * np.pi * 1000 * t), srate, 0.5, 0.0, sample_resolution=0.02, unit="V")
    defs = parse_defs([
        {"id": "M1", "expr": {"op": "derivative", "args": [{"ch": 1}]}},
        {"id": "M2", "expr": {"op": "scale", "args": [{"ch": 1}], "params": {"a": 0.01, "b": 0.0, "unit": ""}}},
    ])
    res = evaluate(defs, {1: tr})
    hist = analyses.run(res["M1"], "stats", {"kind": "histogram"})
    assert hist.error is None and hist.summary["bins"] <= 256
    meas = analyses.run(res["M2"], "measurements", {})
    assert meas.error is None and meas.summary["freq"] is not None
    assert abs(meas.summary["freq"] - 1000.0) < 20.0


def test_nan_tails_and_interior_gaps_in_analyses():
    srate = 100_000.0
    n = 1000
    t = (np.arange(n) - 500) / srate
    clean = np.sin(2 * np.pi * 1000.0 * t)

    # Leading and trailing NaNs only: every analysis succeeds and times match
    tailed = clean.copy()
    tailed[:50] = np.nan
    tailed[-50:] = np.nan
    tr_tail = Trace(0, tailed, srate, 0.0, 0.0, trigger_offset=500, unit="V")

    kn_tail = analyses.key_numbers(tr_tail)
    assert kn_tail["freq"] is not None and abs(kn_tail["freq"] - 1000.0) < 20.0
    assert kn_tail["vpp"] is not None and kn_tail["vpp"] > 1.9
    meas_tail = analyses.run(tr_tail, "measurements", {})
    assert meas_tail.error is None and meas_tail.summary["freq"] is not None
    hist_tail = analyses.run(tr_tail, "stats", {"kind": "histogram"})
    assert hist_tail.error is None and hist_tail.summary["bins"] > 0
    per_tail = analyses.run(tr_tail, "stats", {"kind": "periods"})
    assert per_tail.error is None and per_tail.summary["count"] > 0
    ev_tail = analyses.run(tr_tail, "events", {"kind": "pulses", "width_lt": 0.002})
    assert ev_tail.error is None and ev_tail.summary["count"] > 0
    sp_tail = analyses.run(tr_tail, "spectrum", {"unit": "dBV"})
    assert sp_tail.error is None and np.isfinite(sp_tail.spectrum.amplitude).all()

    # Interior NaN gap: amplitude + histogram work; timing/events/spectrum report gap error or None
    gapped = tailed.copy()
    gapped[400:405] = np.nan
    tr_gap = Trace(0, gapped, srate, 0.0, 0.0, trigger_offset=500, unit="V")

    kn_gap = analyses.key_numbers(tr_gap)
    assert kn_gap["vpp"] is not None and kn_gap["vmin"] is not None and kn_gap["vmax"] is not None
    assert kn_gap["freq"] is None and kn_gap["duty"] is None and kn_gap["rise_time"] is None
    meas_gap = analyses.run(tr_gap, "measurements", {})
    assert meas_gap.error is None and meas_gap.summary["vpp"] is not None
    assert meas_gap.summary["freq"] is None and meas_gap.summary["period"] is None
    hist_gap = analyses.run(tr_gap, "stats", {"kind": "histogram"})
    assert hist_gap.error is None and hist_gap.summary["bins"] > 0
    for tool, params in (("stats", {"kind": "periods"}),
                         ("events", {"kind": "pulses", "width_lt": 0.002}),
                         ("spectrum", {"unit": "dBV"})):
        r = analyses.run(tr_gap, tool, params)
        assert r.error is not None and "gaps" in r.error


def test_math_events_export_matches_times(tmp_path):
    """Events exported from a math trace with a leading NaN tail (division by zero at the head):
    the sample index counts from the untrimmed trace, so index x sample interval == the row's
    time (the trigger sits on sample 0) (math F4). Checked on the rows the real export writer
    emits, not only on the in-memory Event objects."""
    srate = 100_000.0
    n = 1000
    x = np.arange(n)
    ch1 = Trace(1, np.where((x % 100) < 50, 2.0, -2.0), srate, 1.0, 0.0, trigger_offset=0)
    ch2 = Trace(2, np.where(x < 37, 0.0, 1.0), srate, 1.0, 0.0, trigger_offset=0)
    m1 = evaluate(parse_defs([{"id": "M1", "expr": {"op": "div", "args": [{"ch": 1}, {"ch": 2}]}}]),
                  {1: ch1, 2: ch2})["M1"]
    assert np.isnan(m1.volts[:37]).all() and np.isfinite(m1.volts[37:]).all()
    r = analyses.run(m1, "events", {"kind": "pulses", "width_gt": 1e-4})
    assert r.error is None and r.summary["count"] > 0
    for ev in r.events:
        assert ev.index * (1.0 / srate) == pytest.approx(ev.time)
    csv_path = tmp_path / "m1_events.csv"
    report._write_events_csv(csv_path, r.events)
    rows = np.loadtxt(csv_path, delimiter=",", skiprows=1)
    assert rows.shape == (len(r.events), 4)          # index, time_s, width_s, value
    for index, time_s in zip(rows[:, 0], rows[:, 1]):
        assert index * (1.0 / srate) == pytest.approx(time_s)


def test_refresh_math_entries_stores_unit_error_instead_of_raising():
    cap = make_capture()
    m1_v = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}
    m1_a = {"id": "M1", "expr": {"op": "scale", "args": [{"ch": 1}], "params": {"a": 1.0, "b": 0.0, "unit": "A"}}}
    tr_v = evaluate(parse_defs([m1_v]), dict(cap.traces))["M1"]
    sp_entry = analyses.entry(analyses.run(tr_v, "spectrum", {"unit": "dBV"}), channel="M1", math=m1_v,
                              math_inputs=[])
    refreshed = analyses.refresh_math_entries([sp_entry], [m1_a], cap)
    assert len(refreshed) == 1
    assert refreshed[0]["error"] and "voltage" in refreshed[0]["error"]
    assert refreshed[0]["summary"] == {}


def test_math_rerun_uses_capture_native_channel_names():
    from metrideck.waveform import Capture
    cap = Capture({1: make_capture().traces[1]}, triggered=True)
    m1 = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}
    e = {"tool": "measurements", "channel": "M1", "params": {}}
    res = analyses.rerun(e, cap, [m1], name_of=lambda ch: {1: "A", 2: "B"}.get(ch, f"CH{ch}"))
    assert res.error == "needs B"
