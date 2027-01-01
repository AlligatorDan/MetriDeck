"""A math channel made from a clipped trace is clipped, and the report says which channels are."""
from __future__ import annotations

import json

import numpy as np
import pytest
from click.testing import CliRunner

from metrideck import hardware as hw
from metrideck.cli import main
from metrideck.records import analyses
from metrideck.records.math_channels import evaluate, parse_defs
from metrideck.waveform import Capture, Trace

openpyxl = pytest.importorskip("openpyxl")

SR = 1e6
STEP = 2.0 / hw.COUNTS_PER_DIV          # at 2 V/div
DIFFERENCE = [{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}},
              {"id": "M2", "expr": {"op": "abs", "args": [{"math": "M1"}]}}]


def _capture(high: float) -> Capture:
    x = np.arange(20_000) % 1000
    wave = np.clip(np.where(x < 500, high, -high), hw.ADC_MIN * STEP, hw.ADC_MAX * STEP)
    return Capture({1: Trace(1, wave, SR, 2.0, 0.0), 2: Trace(2, np.zeros_like(wave), SR, 2.0, 0.0)}, True)


def test_a_math_channel_of_a_clipped_trace_is_clipped():
    results = evaluate(parse_defs(DIFFERENCE), dict(_capture(14.0).traces))
    assert results["M1"].clipped and results["M2"].clipped
    assert results["M1"].window(0.0, before=1e-3, after=1e-3).clipped
    assert not evaluate(parse_defs(DIFFERENCE), dict(_capture(4.0).traces))["M1"].clipped


def test_an_analysis_of_it_is_refused_or_has_the_warning():
    cap = _capture(14.0)
    refused = analyses.rerun({"channel": "M1", "tool": "events", "params": {"kind": "outside", "lo": -3, "hi": 3}},
                             cap, DIFFERENCE)
    assert "M1" in refused.error and "clipped" in refused.error
    measured = analyses.rerun({"channel": "M1", "tool": "measurements", "params": {}}, cap, DIFFERENCE)
    assert measured.warning.startswith("M1: ") and "clipped" in measured.warning


def test_the_report_marks_the_clipped_channels(library):
    library.save_capture(_capture(14.0), name="Rail", settings={})
    result = CliRunner().invoke(main, ["--json", "report", "Rail"])
    assert result.exit_code == 0, result.output
    sheet = openpyxl.load_workbook(json.loads(result.stdout)["workbook"])["Summary"]
    rows = [[c for c in row if c is not None] for row in sheet.iter_rows(values_only=True)]
    start = rows.index(["Key numbers per channel"])
    marked = {row[0]: "Clipped" in str(row[-1]) for row in rows[start + 2:start + 4]}
    assert marked == {"CH1": True, "CH2": False}
