"""`metrideck lcr batch`: what was measured is not lost, and a secondary limit says what it limits."""
from __future__ import annotations

import csv
import json

import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.errors import DsoError
from metrideck.instruments.openlcr.workflows import BatchSession

BATCH = ["lcr", "--fake", "batch", "--unit", "uF", "--nominal", "100", "--tol-pct", "50"]


def _csv_parts(path) -> list[str]:
    with path.open(newline="") as handle:
        return [row["label"] for row in csv.DictReader(handle)]


def test_parts_measured_before_a_timeout_are_shown_and_saved(tmp_path):
    out = tmp_path / "out.csv"
    said = CliRunner().invoke(cli.main, [*BATCH, "--count", "3", "--timeout-s", "0.5", "--csv", str(out)])
    assert said.exit_code == 2, said.output
    assert "Part #1" in said.output and "1 of 3 parts" in said.output and "timed out" in said.output
    assert _csv_parts(out) == ["Part #1"]


@pytest.mark.parametrize("error, code", [(KeyboardInterrupt(), 130), (DsoError("the meter is gone"), 2),
                                         (RuntimeError("no such thing"), 2)])
def test_parts_measured_before_any_error_are_saved_everywhere(tmp_path, monkeypatch, error, code):
    real = BatchSession.record_manual

    def second_fails(self, label=None):
        if self.rows:
            raise error
        return real(self, label)

    monkeypatch.setattr(BatchSession, "record_manual", second_fails)
    out = tmp_path / "out.csv"
    said = CliRunner().invoke(cli.main, ["--json", *BATCH, "--manual", "--count", "3", "--csv", str(out),
                                         "--xlsx", str(tmp_path / "reports")])
    assert said.exit_code == code, said.output
    assert _csv_parts(out) == ["Part #1"]
    data = json.loads(said.stdout)
    assert data["complete"] is False and data["summary"]["total"] == 1 and data["report"]


@pytest.mark.parametrize("stops", [False, True])
def test_one_output_that_cannot_be_written_does_not_cost_the_others(tmp_path, stops):
    count = ["--count", "2", "--timeout-s", "0.5"] if stops else ["--manual"]
    said = CliRunner().invoke(cli.main, [*BATCH, *count, "--csv", str(tmp_path / "no" / "out.csv"),
                                         "--xlsx", str(tmp_path / "reports")])
    assert said.exit_code == 2, said.output
    assert "Part #1" in said.output and "does not exist" in said.output and "report " in said.output
    assert ("timed out" in said.output) is stops


def test_an_error_before_the_first_part_saves_nothing(tmp_path, monkeypatch):
    def fails(self, label=None):
        raise DsoError("the meter is gone")

    monkeypatch.setattr(BatchSession, "record_manual", fails)
    out = tmp_path / "out.csv"
    said = CliRunner().invoke(cli.main, [*BATCH, "--manual", "--csv", str(out)])
    assert said.exit_code == 2 and not out.exists()


@pytest.mark.parametrize("named", [[], ["--sec-param", "auto"]])
@pytest.mark.parametrize("limit", ["--sec-max", "--sec-min"])
def test_a_secondary_limit_needs_its_quantity(limit, named):
    said = CliRunner().invoke(cli.main, [*BATCH, "--manual", limit, "0.5", *named])
    assert said.exit_code == 2 and "need --sec-param" in said.output and "PASS" not in said.output


def test_a_secondary_limit_with_its_quantity_is_judged():
    said = CliRunner().invoke(cli.main, [*BATCH, "--manual", "--sec-max", "1e9", "--sec-param", "ESR"])
    assert "need --sec-param" not in said.output and "LCR batch:" in said.output
