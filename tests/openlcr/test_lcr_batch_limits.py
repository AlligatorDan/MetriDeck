"""What decides between PASS and FAIL in an LCR batch, and what `metrideck lcr batch` answers."""
from __future__ import annotations

import json
import math
from dataclasses import replace

import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.instruments.openlcr.fake import CapacitorDut, FakeLCR
from metrideck.instruments.openlcr.protocol import format_bias_arg
from metrideck.instruments.openlcr.workflows import BatchResult, BatchRow, BatchSpec, SweepPoint, SweepResult

NOT_FINITE = [math.nan, math.inf, -math.inf]


def _measured(**changes):
    with FakeLCR(CapacitorDut(100e-6, esr_ohm=0.3)) as lcr:
        lcr.set_freq(1000)
        lcr.set_sec("ESR")
        return replace(lcr.measure(), **changes)


@pytest.mark.parametrize("bad", NOT_FINITE)
@pytest.mark.parametrize("name", ["nominal", "tol_pct", "tol_low", "tol_high", "sec_max", "sec_min"])
def test_a_limit_that_is_no_finite_number_passes_nothing(name, bad):
    spec = BatchSpec(**{"nominal": 100e-6, "unit": "F", "tol_pct": 20, name: bad})
    with pytest.raises(ValueError, match=name):
        spec.evaluate(_measured())
    with FakeLCR(CapacitorDut(100e-6)) as lcr, pytest.raises(ValueError, match=name):
        lcr.batch_session(spec)                             # before the first part is measured


def test_limits_that_overflow_pass_nothing():
    with pytest.raises(ValueError, match="not finite"):
        BatchSpec(nominal=1e300, unit="F", tol_pct=1e300).bounds()


@pytest.mark.parametrize("spec, reading, verdict, why", [
    ({}, {}, "PASS", "within spec"),
    ({"unit": "H"}, {}, "FAIL", "unit mismatch"),
    ({"freq_hz": 1000}, {}, "PASS", "within"),
    ({"freq_hz": 120}, {}, "FAIL", "frequency mismatch"),
    ({"tol_low": 105e-6}, {}, "FAIL", "outside"),           # its own lower limit, and 20 % upwards
    ({"tol_low": 50e-6}, {"value": 60e-6}, "PASS", "within"),
    ({"tol_high": 90e-6}, {}, "FAIL", "outside"),
    ({"sec_max": 0.5}, {"sec_value": 0.3}, "PASS", "within"),
    ({"sec_max": 0.5}, {"sec_value": 0.6}, "FAIL", "> max"),
    ({"sec_min": 0.5}, {"sec_value": 0.3}, "FAIL", "< min"),
    ({"sec_max": 0.5}, {"sec_value": None}, "FAIL", "no valid secondary reading"),
    ({"param": "Z"}, {"param": "ESR"}, "FAIL", "parameter mismatch"),       # both in ohms, say
    ({"param": "C"}, {}, "PASS", "within"),
    ({}, {"value": None}, "FAIL", "no valid primary reading"),
    # a part that lies exactly on a limit is a good one
    ({"tol_low": 95e-6}, {"value": 95e-6}, "PASS", "within"),
    ({"tol_high": 105e-6}, {"value": 105e-6}, "PASS", "within"),
    ({"sec_max": 0.5}, {"sec_value": 0.5}, "PASS", "within"),
    ({"sec_min": 0.5}, {"sec_value": 0.5}, "PASS", "within"),
    ({"sec_max": 0.5, "sec_param": "ESR"}, {"sec_param": "D", "sec_value": 0.01}, "FAIL", "secondary parameter mismatch"),
])
def test_verdicts(spec, reading, verdict, why):
    said = BatchSpec(**{"nominal": 100e-6, "unit": "F", "tol_pct": 20, **spec}).evaluate(_measured(**reading))
    assert said[0] == verdict and why in said[1]


@pytest.mark.parametrize("bias", [2, -1, 10, "MAYBE", 0.5, None])
def test_a_bias_that_the_meter_does_not_have(bias):
    with pytest.raises(ValueError, match="bias"):
        format_bias_arg(bias)


def test_a_new_connection_goes_on_with_the_batch():
    with FakeLCR(CapacitorDut(100e-6)) as lcr, FakeLCR(CapacitorDut(100e-6)) as again:
        session = lcr.batch_session(BatchSpec(nominal=100e-6, unit="F", tol_pct=20))
        session.record_manual()
        session.go_on_with(again)
        assert session.record_manual().part_number == 2
        again._link._identity = replace(again.identity, serial="another")
        if again.identity.serial == "another":
            session._lcr = lcr
            with pytest.raises(ValueError, match="not the meter"):
                session.go_on_with(again)


def test_texts_that_a_spreadsheet_would_take_for_a_formula():
    m = _measured()
    row = BatchRow(1, "=1+1", "2026-12-29", "+state", "@C", -1.5, "F", "-D", 0.1, "=u", 1.0, -89.0, "PASS", "=HYPERLINK()")
    with FakeLCR(CapacitorDut(100e-6)) as lcr:
        batch = BatchResult(lcr.identity, "2026-12-29", BatchSpec(1.0, "F", tol_pct=1), (row,))
        sweep = SweepResult(lcr.identity, "2026-12-29", "C", "D", "SER", 1.0, "MED", False,
                            (replace(SweepPoint.from_reading(m), param="=C"),))
    cells = batch.to_csv_rows()[1]
    assert [cells[i] for i in (1, 3, 4, 7, 9, 13)] == ["'=1+1", "'+state", "'@C", "'-D", "'=u", "'=HYPERLINK()"]
    assert cells[5] == -1.5 and cells[11] == -89.0          # numbers stay numbers
    assert sweep.to_csv_rows()[1][2] == "'=C"


def _batch(*args):
    result = CliRunner().invoke(cli.main, ["--json", "lcr", "--fake", "batch", "--unit", "uF", "--manual", *args])
    return result.exit_code, result.output


def test_the_exit_code_says_whether_all_parts_passed():
    code, said = _batch("--nominal", "100", "--tol-pct", "20", "--count", "2")
    assert code == 0 and json.loads(said)["summary"]["pass"] == 2
    code, said = _batch("--nominal", "47", "--tol-pct", "5", "--count", "2")
    assert code == 1 and json.loads(said)["summary"]["fail"] == 2


@pytest.mark.parametrize("args", [("--nominal", "nan"), ("--nominal", "100", "--sec-max", "nan"),
                                  ("--nominal", "100", "--tol-high", "inf"), ("--nominal", "100", "--count", "0")])
def test_arguments_that_cannot_be_judged_end_with_2(args):
    assert _batch("--tol-pct", "20", *args)[0] == 2


@pytest.mark.parametrize("args", [("lcr", "--fake", "watch", "--count", "-1"), ("lcr", "--fake", "watch", "--interval", "-1"),
                                  ("--fake", "watch", "--every", "-1"), ("--fake", "watch", "--count", "-1"),
                                  ("meter", "watch", "--count", "-1"), ("meter", "watch", "--interval", "-1")])
def test_negative_counts_and_intervals_are_refused(args):
    result = CliRunner().invoke(cli.main, list(args))
    assert result.exit_code == 2 and "range" in result.output
