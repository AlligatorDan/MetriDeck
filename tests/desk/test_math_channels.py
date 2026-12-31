import math

import numpy as np

from metrideck.records.math_channels import (
    MATH_IDS, MathDef, default_def, display_name, evaluate, next_free_id, parse_defs, result_unit,
    to_json, users_of, OPS, MAX_MATH, UNIT_MAX,
)
from metrideck.waveform import Trace

NAMES = {1: "CH1", 2: "CH2", 3: "C", 4: "D"}


def name_of(ch: int) -> str:
    return NAMES[ch]


def _tr(ch, volts, srate=1e6, unit="V", trigger=None, vdiv=1.0):
    return Trace(channel=ch, volts=np.asarray(volts, dtype=float), srate=srate, vdiv=vdiv, offset=0.0,
                 trigger_offset=trigger, unit=unit)


def _d(mid, op, args, params=None, label=""):
    expr = {"op": op, "args": args}
    if params is not None:
        expr["params"] = params
    return MathDef(id=mid, expr=expr, label=label)


def test_round_trip_keeps_unknown_op():
    raw = [
        {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}},
        {"id": "M2", "expr": {"op": "fft3d", "args": [{"ch": 1}], "x": 1}},
    ]
    assert to_json(parse_defs(raw)) == raw


def test_round_trip_keeps_empty_label_and_extra_keys():
    raw = [
        {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}, "label": ""},
        {"id": "M2", "expr": {"op": "fft3d", "args": [{"ch": 1}]}, "note": "keep me", "label": ""},
        {"id": "M3", "expr": {"op": "neg", "args": [{"ch": 1}]}, "label": 7},
    ]
    assert to_json(parse_defs(raw)) == raw
    unknown = parse_defs(raw)[1]
    assert unknown.op == "fft3d"


def test_parse_drops_malformed():
    raw = [
        "junk",
        {"id": "M9", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}},
        {"id": "M2", "expr": {"op": "neg", "args": [{"ch": 1}]}},
        {"id": "M1", "expr": {"op": "abs", "args": [{"ch": 1}]}},
        {"id": "M1", "expr": {"op": "neg", "args": [{"ch": 2}]}},
    ]
    defs = parse_defs(raw)
    assert [d.id for d in defs] == ["M1", "M2"]
    assert defs[0].op == "abs"          # the first M1 is kept
    assert parse_defs("not a list") == []


def test_names():
    m1 = _d("M1", "mul", [{"ch": 1}, {"ch": 2}])
    m2 = _d("M2", "integrate", [{"math": "M1"}])
    m3 = _d("M3", "scale", [{"ch": 3}], {"a": 10, "b": 0.5, "unit": ""})
    m4 = _d("M4", "scale", [{"ch": 3}], {"a": 1, "b": 0, "unit": ""})
    lp = _d("M1", "lowpass", [{"ch": 1}], {"fc": 1000})
    assert display_name(m1, name_of) == "CH1 × CH2"
    assert display_name(m2, name_of) == "∫ M1"
    assert display_name(m3, name_of) == "10·C + 0.5"
    assert display_name(m4, name_of) == "C"
    assert display_name(lp, name_of) == "LP 1 kHz CH1"
    assert display_name(_d("M1", "mul", [{"ch": 1}, {"ch": 2}], label="Power"), name_of) == "Power"
    assert display_name(MathDef("M1", {"op": "fft3d", "args": [{"ch": 1}]}), name_of) == "?fft3d"


def test_units():
    units = {1: "V", 2: "A", 3: "W", 4: "V"}
    unit_of = units.get
    assert result_unit(_d("M1", "mul", [{"ch": 1}, {"ch": 2}]), unit_of) == "W"
    assert result_unit(_d("M1", "div", [{"ch": 1}, {"ch": 4}]), unit_of) == ""
    assert result_unit(_d("M1", "div", [{"ch": 1}, {"ch": 2}]), unit_of) == "Ω"
    assert result_unit(_d("M1", "integrate", [{"ch": 3}]), unit_of) == "J"
    assert result_unit(_d("M1", "integrate", [{"ch": 1}]), unit_of) == "V·s"
    assert result_unit(_d("M1", "derivative", [{"ch": 1}]), unit_of) == "V/s"
    assert result_unit(_d("M1", "add", [{"ch": 1}, {"ch": 2}]), unit_of) is None
    assert result_unit(_d("M1", "scale", [{"ch": 1}], {"a": 1, "b": 0, "unit": "A"}), unit_of) == "A"
    assert result_unit(_d("M1", "scale", [{"ch": 1}], {"a": 1, "b": 0, "unit": "  "}), unit_of) == "V"
    assert len(result_unit(_d("M1", "scale", [{"ch": 1}], {"a": 1, "b": 0, "unit": "X" * 20}), unit_of)) == UNIT_MAX


def test_evaluate_aligned():
    t = np.arange(1000) / 1e6
    a, b = np.sin(2 * np.pi * 1e3 * t), np.cos(2 * np.pi * 1e3 * t)
    defs = [_d("M1", "mul", [{"ch": 1}, {"ch": 2}])]
    res = evaluate(defs, {1: _tr(1, a), 2: _tr(2, b)}, name_of)
    assert isinstance(res["M1"], Trace)
    assert np.allclose(res["M1"].volts, a * b)
    assert res["M1"].envelope is None


def test_evaluate_mismatched_grids():
    # CH1: 1000 samples at 1 MS/s, trigger at 500; CH2: 250 samples at 500 kS/s, trigger at 125
    t1 = (np.arange(1000) - 500) / 1e6
    t2 = (np.arange(250) - 125) / 5e5
    v2 = 1000.0 * t2                                   # a ramp, easy to interpolate
    ch1 = _tr(1, np.ones(1000), trigger=500)
    ch2 = _tr(2, v2, srate=5e5, trigger=125)
    res = evaluate([_d("M1", "sub", [{"ch": 1}, {"ch": 2}])], {1: ch1, 2: ch2}, name_of)["M1"]
    assert isinstance(res, Trace)
    assert len(res.volts) == 1000
    inside = (t1 >= -2.4e-4) & (t1 <= 2.4e-4)
    assert np.isfinite(res.volts[inside]).all()
    assert np.allclose(res.volts[inside], 1.0 - 1000.0 * t1[inside], atol=1e-9)
    assert np.isnan(res.volts[t1 < -2.6e-4]).all()
    assert np.isnan(res.volts[t1 > 2.6e-4]).all()


def test_div_by_zero_nan():
    ch1 = _tr(1, [1.0, 2.0, 3.0, 4.0])
    ch2 = _tr(2, [1.0, 0.0, 2.0, 0.0], unit="V")
    res = evaluate([_d("M1", "div", [{"ch": 1}, {"ch": 2}])], {1: ch1, 2: ch2}, name_of)["M1"]
    assert np.isnan(res.volts[[1, 3]]).all()
    assert np.allclose(res.volts[[0, 2]], [1.0, 1.5])


def test_chain_and_missing():
    t = np.arange(100) / 1e6
    ch1, ch2 = _tr(1, np.sin(t * 1e4)), _tr(2, np.ones(100))
    defs = [_d("M1", "mul", [{"ch": 1}, {"ch": 2}]), _d("M2", "integrate", [{"math": "M1"}])]
    ok = evaluate(defs, {1: ch1, 2: ch2}, name_of)
    assert isinstance(ok["M2"], Trace)
    assert ok["M2"].unit == "V²·s"
    res = evaluate(defs, {1: ch1}, name_of)
    assert res["M1"] == "needs CH2"
    assert res["M2"] == "needs M1"


def test_integrate_derivative_sine():
    srate, n = 1e6, 20000
    w = 2 * math.pi * 1e3
    t = np.arange(n) / srate
    tr = _tr(1, np.sin(w * t))
    res = evaluate([_d("M1", "integrate", [{"ch": 1}])], {1: tr}, name_of)["M1"]
    expected = (1 - np.cos(w * t)) / w
    assert np.max(np.abs(res.volts - expected)) <= 1e-3 * (2 / w)
    assert res.unit == "V·s"
    res = evaluate([_d("M1", "derivative", [{"ch": 1}])], {1: tr}, name_of)["M1"]
    assert np.max(np.abs(res.volts - w * np.cos(w * t))) <= 0.01 * w
    assert res.unit == "V/s"


def test_lowpass_highpass():
    srate, n = 1e6, 20000
    t = np.arange(n) / srate
    s1 = np.sin(2 * np.pi * 1e3 * t)
    s100 = np.sin(2 * np.pi * 1e5 * t)
    tr = _tr(1, s1 + s100)

    def amp(y, s):
        return 2 * np.mean(y * s)

    lp = evaluate([_d("M1", "lowpass", [{"ch": 1}], {"fc": 1e4})], {1: tr}, name_of)["M1"]
    assert abs(amp(lp.volts, s1) - 1) <= 0.02
    assert abs(amp(lp.volts, s100)) <= 0.02

    hp = evaluate([_d("M1", "highpass", [{"ch": 1}], {"fc": 1e4})], {1: tr}, name_of)["M1"]
    assert abs(amp(hp.volts, s1)) <= 0.02
    assert abs(amp(hp.volts, s100) - 1) <= 0.02

    # NaN positions are restored after filtering
    v = (s1 + s100).copy()
    v[500] = np.nan
    lp_nan = evaluate([_d("M1", "lowpass", [{"ch": 1}], {"fc": 1e4})], {1: _tr(1, v)}, name_of)["M1"]
    assert np.isnan(lp_nan.volts[500])
    assert np.isnan(lp_nan.volts).sum() == 1

    for fc in (5e5, 6e5):
        bad = evaluate([_d("M1", "lowpass", [{"ch": 1}], {"fc": fc})], {1: tr}, name_of)["M1"]
        assert bad == "cutoff must be between 0 and 500 kHz"


def test_envelope_uses_midpoint():
    mids = np.array([1.0, 2.0, 3.0])
    tr = Trace(channel=1, volts=mids, srate=1e6, vdiv=1.0, offset=0.0,
               envelope=(mids - 0.5, mids + 0.5))
    res = evaluate([_d("M1", "scale", [{"ch": 1}], {"a": 2, "b": 0, "unit": ""})], {1: tr}, name_of)["M1"]
    assert res.envelope is None
    assert np.allclose(res.volts, 2 * mids)


def test_ids_and_users():
    m1 = _d("M1", "mul", [{"ch": 1}, {"ch": 2}])
    m3 = _d("M3", "neg", [{"ch": 1}])
    assert next_free_id([m1, m3]) == "M2"
    four = [_d(m, "neg", [{"ch": 1}]) for m in MATH_IDS]
    assert next_free_id(four) is None
    assert MAX_MATH == 4
    m2 = _d("M2", "integrate", [{"math": "M1"}])
    assert users_of([m1, m2], "M1") == ["M2"]
    assert users_of([m1, m2], "M2") == []


def test_default_def():
    v = _tr(1, [1.0])
    d = default_def("M1", {1: v, 2: _tr(2, [1.0])})
    assert d.id == "M1" and d.op == "sub"
    assert [a["ch"] for a in d.args] == [1, 2]

    d = default_def("M1", {1: v, 2: _tr(2, [1.0], unit="A")})
    assert d.op == "scale"
    assert d.args == [{"ch": 1}]
    assert d.params == {"a": 1, "b": 0, "unit": ""}

    d = default_def("M1", {1: v, 2: _tr(2, [1.0], unit="A"), 3: _tr(3, [1.0])})
    assert d.op == "sub" and [a["ch"] for a in d.args] == [1, 3]
    assert set(OPS) >= {"sub", "scale"}


def test_out_of_range_channel_is_invalid_and_does_not_abort():
    names = {1: "CH1", 2: "CH2"}                     # dict-backed: name_of(5) raises KeyError

    def strict_name(ch: int) -> str:
        return names[ch]

    traces = {1: _tr(1, [1.0, 2.0]), 2: _tr(2, [3.0, 4.0])}
    defs = [
        _d("M1", "mul", [{"ch": 1}, {"ch": 5}]),
        _d("M2", "add", [{"ch": 0}, {"ch": 1}]),
        _d("M3", "neg", [{"ch": 1}]),
    ]
    res = evaluate(defs, traces, strict_name)
    assert res["M1"] == "invalid args"
    assert res["M2"] == "invalid args"
    assert isinstance(res["M3"], Trace)
    assert display_name(defs[0], strict_name) == "CH1 × ?"


def test_oversized_integer_parameter_is_invalid():
    huge = 10 ** 400
    traces = {1: _tr(1, [1.0, 2.0])}
    defs = [
        _d("M1", "scale", [{"ch": 1}], {"a": huge, "b": 0, "unit": ""}),
        _d("M2", "scale", [{"ch": 1}], {"a": 1, "b": -huge, "unit": ""}),
        _d("M3", "lowpass", [{"ch": 1}], {"fc": huge}),
    ]
    res = evaluate(defs, traces, name_of)
    assert res["M1"] == "invalid a"
    assert res["M2"] == "invalid b"
    assert res["M3"] == "invalid fc"
    assert display_name(defs[2], name_of) == "LP ? CH1"


def test_filters_at_cutoff_dc_and_tiny_fc():
    import warnings
    srate = 100_000.0
    n = 4096
    fc = 1000.0
    t = np.arange(n) / srate
    sine = np.sin(2 * np.pi * fc * t)
    tr = Trace(1, sine, srate, 1.0, 0.0)
    lp_def, hp_def = parse_defs([
        {"id": "M1", "expr": {"op": "lowpass", "args": [{"ch": 1}], "params": {"fc": fc}}},
        {"id": "M2", "expr": {"op": "highpass", "args": [{"ch": 1}], "params": {"fc": fc}}},
    ])
    res = evaluate([lp_def, hp_def], {1: tr})
    mid = slice(n // 4, 3 * n // 4)
    gain_lp = np.std(res["M1"].volts[mid]) / np.std(sine[mid])
    gain_hp = np.std(res["M2"].volts[mid]) / np.std(sine[mid])
    assert abs(gain_lp - 0.7071) < 0.01
    assert abs(gain_hp - 0.7071) < 0.01

    dc_tr = Trace(1, np.full(n, 2.5), srate, 1.0, 0.0)
    hp_dc = evaluate([hp_def], {1: dc_tr})["M2"]
    assert np.allclose(hp_dc.volts, 0.0, atol=1e-9)

    tiny = parse_defs([
        {"id": "M1", "expr": {"op": "lowpass", "args": [{"ch": 1}], "params": {"fc": 1e-300}}},
        {"id": "M2", "expr": {"op": "highpass", "args": [{"ch": 1}], "params": {"fc": 1e-300}}},
    ])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        tiny_res = evaluate(tiny, {1: tr})
    assert not any(issubclass(w.category, RuntimeWarning) for w in caught)
    assert np.isfinite(tiny_res["M1"].volts).all() and np.isfinite(tiny_res["M2"].volts).all()


def test_math_trace_has_no_adc_scale_and_empty_unit_factors():
    srate = 100_000.0
    t = np.arange(1000) / srate
    tr1 = Trace(1, np.sin(2 * np.pi * 1000 * t), srate, 1.0, 0.0, sample_resolution=0.04, unit="V")
    tr2 = Trace(2, np.ones(1000), srate, 1.0, 0.0, sample_resolution=0.04, unit="V")
    defs = parse_defs([
        {"id": "M1", "expr": {"op": "div", "args": [{"ch": 1}, {"ch": 2}]}},
        {"id": "M2", "expr": {"op": "mul", "args": [{"math": "M1"}, {"ch": 1}]}},
        {"id": "M3", "expr": {"op": "div", "args": [{"math": "M1"}, {"ch": 1}]}},
        {"id": "M4", "expr": {"op": "integrate", "args": [{"math": "M1"}]}},
    ])
    res = evaluate(defs, {1: tr1, 2: tr2})
    assert res["M1"].vdiv == 0.0 and res["M1"].offset == 0.0
    assert res["M1"].sample_resolution is None and res["M1"].count == 0.0
    assert res["M1"].unit == ""
    assert res["M2"].unit == "V"
    assert res["M3"].unit == "1/V"
    assert res["M4"].unit == "s"

    deriv = parse_defs([{"id": "M1", "expr": {"op": "derivative", "args": [{"ch": 1}]}}])
    # derivative of "" (via div): 1/s
    deriv_dimless = parse_defs([
        {"id": "M1", "expr": {"op": "div", "args": [{"ch": 1}, {"ch": 2}]}},
        {"id": "M2", "expr": {"op": "derivative", "args": [{"math": "M1"}]}},
    ])
    assert evaluate(deriv_dimless, {1: tr1, 2: tr2})["M2"].unit == "1/s"
    assert evaluate(deriv, {1: tr1})["M1"].unit == "V/s"
