"""Settings files and reports: what cannot be read, was changed elsewhere or is out of the ordinary is not lost."""
from __future__ import annotations

import csv
import json
from datetime import datetime

import numpy as np
import openpyxl
import pytest

from metrideck import config
from metrideck.records import analyses, report
from metrideck.config import DeskConfig
from metrideck.records.library import Library
from metrideck.importers import import_capture
from metrideck.waveform import Capture, Trace


# ---- the settings of the desktop -------------------------------------------------------------------------------------
def _config(tmp_path, **raw):
    path = tmp_path / "metrideck.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_a_damaged_settings_file_is_kept_as_a_copy(tmp_path):
    path = tmp_path / "metrideck.json"
    for n, name in enumerate(("metrideck.damaged.json", "metrideck.damaged-2.json")):
        path.write_text(f'{{"theme": "light", {n}', encoding="utf-8")
        cfg = DeskConfig.load(path)
        assert "damaged" in cfg.problem
        cfg.save()
        assert (tmp_path / name).read_text(encoding="utf-8") == f'{{"theme": "light", {n}'
        assert json.loads(path.read_text(encoding="utf-8"))["theme"] == "dark"


def test_a_settings_file_that_was_locked_at_the_start_is_not_replaced_by_defaults(tmp_path, monkeypatch):
    path = _config(tmp_path, theme="light", math={"hantek": [{"id": "M1"}]}, captures_dir="D:/mine")
    monkeypatch.setattr(config, "_READ_WAIT_S", 0)
    read = config.Path.read_bytes
    monkeypatch.setattr(config.Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError(13, "locked")))
    cfg = DeskConfig.load(path)
    assert "locked" in cfg.problem and cfg.theme == "dark"
    cfg.window["geometry"] = "abc"
    with pytest.raises(OSError):
        cfg.save()                                          # still locked: nothing is written over it
    monkeypatch.setattr(config.Path, "read_bytes", read)
    cfg.save()
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert (kept["theme"], kept["math"], kept["captures_dir"], kept["window"]) == (
        "light", {"hantek": [{"id": "M1"}]}, "D:/mine", {"geometry": "abc"})


def test_two_windows_keep_each_others_changes(tmp_path):
    path = _config(tmp_path, theme="dark", math={"a": [1], "b": [2]}, later="a newer version wrote this")
    one, two = DeskConfig.load(path), DeskConfig.load(path)
    one.theme, one.math["a"] = "light", [3]
    one.save()
    del two.math["b"]
    two.math["c"] = [4]
    two.save()
    one.window["geometry"] = "x"
    one.save()                                              # its older `math["b"]` does not come back
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept["theme"] == "light" and kept["math"] == {"a": [3], "c": [4]} and kept["window"] == {"geometry": "x"}
    assert kept["later"] == "a newer version wrote this"


# ---- captures whose settings file is damaged -------------------------------------------------------------------------
def _capture(volts, envelope=None, unit="V"):
    trace = Trace(1, np.asarray(volts, float), 1e3, 1.0, 0.0, unit=unit, envelope=envelope)
    return Capture(traces={1: trace}, triggered=True, timestamp=datetime(2026, 12, 29, 12, 0), fresh=True)


def _texts(path):
    return [str(c.value) for row in openpyxl.load_workbook(path)["Summary"].iter_rows() for c in row if c.value is not None]


def _export(tmp_path, lib, *recs):
    out = report.export_report(list(recs), name="r", sections=report.selection({}), reports_dir=tmp_path / "reports")
    return next(iter([out] if out.suffix == ".xlsx" else out.glob("*.xlsx")))


def test_a_damaged_settings_file_beside_a_capture_is_named(tmp_path):
    lib = Library(tmp_path / "lib")
    rec = lib.save_capture(_capture([0, 1, 2]), name="x", notes="my notes", settings={"a": "b"}, client="t")
    rec.sidecar.write_text('{"name": "x", ', encoding="utf-8")
    for _ in range(2):                                      # the second list comes from the cache
        (listed,) = lib.list_captures()
        assert rec.sidecar.name in listed.damaged and "notes" in listed.damaged
    assert any(rec.sidecar.name in t for t in _texts(_export(tmp_path, lib, listed)))
    with pytest.raises(OSError):
        lib.set_notes(listed, "new")
    assert rec.sidecar.read_text(encoding="utf-8") == '{"name": "x", '


def test_a_capture_without_a_settings_file_is_not_damaged(tmp_path):
    lib = Library(tmp_path / "lib")
    rec = lib.save_capture(_capture([0, 1, 2]), name="x", notes="", settings={}, client="t")
    rec.sidecar.unlink()
    assert [r.damaged for r in lib.list_captures()] == [""]


# ---- reports ---------------------------------------------------------------------------------------------------------
def test_the_extremes_of_a_min_max_record_are_reported(tmp_path):
    low, high = np.array([-1.0, -1.0, -3.0, -1.0]), np.array([1.0, 2.5, 1.0, 1.0])
    cap = _capture((low + high) / 2, (low, high), unit="A")
    k = analyses.key_numbers(cap.ch1)
    assert (k["vmin"], k["vmax"], k["vpp"]) == (-3.0, 2.5, 5.5)
    path = tmp_path / "t.csv"
    report.write_trace_csv(path, cap.ch1)
    rows = list(csv.reader(path.open(encoding="utf-8")))
    assert rows[0] == ["time_s", "value_A", "value_A_min", "value_A_max"]
    assert [float(r[3]) for r in rows[1:]] == list(high)
    t, v = report._drawn(cap.ch1)
    assert v.max() == 2.5 and v.min() == -3.0 and len(t) == len(v) == 8


@pytest.mark.parametrize("unit", ["V", "A"])
def test_a_min_max_record_comes_back_from_both_csvs(tmp_path, unit):
    low, high = np.array([-1.0, -1.0, -3.0, -1.0]), np.array([1.0, 2.5, 1.0, 1.0])
    cap = _capture((low + high) / 2, (low, high), unit=unit)
    report.write_trace_csv(tmp_path / "report.csv", cap.ch1)
    cap.to_csv(tmp_path / "capture.csv")
    for name in ("report.csv", "capture.csv"):
        got = import_capture(tmp_path / name).capture
        assert list(got.traces) == [1] and got.ch1.unit == unit
        np.testing.assert_allclose(got.ch1.envelope, (low, high))


def test_a_small_voltage_is_not_reported_as_nothing(tmp_path):
    lib = Library(tmp_path / "lib")
    rec = lib.save_capture(_capture([0, 120e-6, 0, 120e-6]), name="x", notes="", settings={}, client="t")
    sheet = openpyxl.load_workbook(_export(tmp_path, lib, rec))["Summary"]
    shown = [c.number_format for row in sheet.iter_rows() for c in row
             if isinstance(c.value, float) and c.value == pytest.approx(120e-6)]
    assert shown and set(shown) == {"0.000E+00"}


def test_long_notes_are_reported_in_full(tmp_path):
    lib = Library(tmp_path / "lib")
    notes = "".join(f"{i:07d} " for i in range(10_000))
    rec = lib.save_capture(_capture([0, 1, 2]), name="x", notes=notes, settings={}, client="t")
    assert notes in "".join(_texts(_export(tmp_path, lib, rec)))


def test_an_imported_capture_is_reported_as_imported(tmp_path):
    source = tmp_path / "other scope.csv"
    source.write_text("Time (s),CH1 (furlong)\n0,1\n0.001,2\n0.002,3\n", encoding="utf-8")
    got = import_capture(source)
    lib = Library(tmp_path / "lib")
    rec = lib.save_capture(got.capture, name="x", notes="", settings=got.settings, client="t")
    texts = _texts(_export(tmp_path, lib, rec))
    assert any("Imported from other scope.csv" in t for t in texts) and "Captured" not in texts
    assert any("furlong" in t and "not known" in t for t in texts)
