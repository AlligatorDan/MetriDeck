import json

import numpy as np
import pytest

from freescope.desk import analyses
from freescope.desk.math_channels import evaluate, parse_defs
from freescope.waveform import Trace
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
