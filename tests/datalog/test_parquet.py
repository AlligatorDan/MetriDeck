"""Tests for optional Parquet log export (`metrideck.datalog.parquet`)."""
from __future__ import annotations

import builtins
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from metrideck.datalog import CsvLogWriter, LogDefinition, ReadingRef, export_log_parquet, parquet_available

STARTED = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _block_pyarrow(monkeypatch):
    for key in list(sys.modules):
        if key == "pyarrow" or key.startswith("pyarrow."):
            monkeypatch.delitem(sys.modules, key, raising=False)
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pyarrow" or name.startswith("pyarrow."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_parquet_module_does_not_eagerly_import_pyarrow(monkeypatch):
    _block_pyarrow(monkeypatch)
    # Re-importing the module succeeds even when pyarrow is unavailable
    import importlib
    from metrideck.datalog import parquet as parquet_mod

    importlib.reload(parquet_mod)
    assert parquet_mod.parquet_available() is False


def test_missing_pyarrow_raises_clear_install_hint(tmp_path, monkeypatch):
    _block_pyarrow(monkeypatch)
    csv_path = tmp_path / "log.csv"
    csv_path.write_text("time,elapsed_s\n", encoding="utf-8")

    assert parquet_available() is False
    with pytest.raises(RuntimeError, match=r'metrideck\[parquet\]'):
        export_log_parquet(csv_path)


def test_missing_csv_raises_file_not_found(tmp_path):
    if not parquet_available():
        pytest.skip("pyarrow not installed")
    with pytest.raises(FileNotFoundError):
        export_log_parquet(tmp_path / "does_not_exist.csv")


def test_export_log_parquet_writes_atomically_with_sidecar_metadata(tmp_path):
    pyarrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    d = LogDefinition(
        name="Parquet test",
        readings=(ReadingRef("hantek", "ch1.freq"), ReadingRef("fluke123", "A.main")),
        interval_s=1.0,
    )
    w = CsvLogWriter(
        tmp_path,
        d,
        {"hantek": object(), "fluke123": object()},
        started=STARTED,
        units={"hantek": {"ch1.freq": "Hz"}, "fluke123": {"A.main": None}},
    )
    w.commit_row(STARTED, 0.0, {ReadingRef("hantek", "ch1.freq"): 1000.0, ReadingRef("fluke123", "A.main"): 3.31})
    w.commit_row(STARTED + timedelta(seconds=1), 1.0,
                 {ReadingRef("hantek", "ch1.freq"): None, ReadingRef("fluke123", "A.main"): 3.29})
    w.close("rows")

    out = export_log_parquet(w.csv_path)
    assert out == w.csv_path.with_suffix(".parquet")
    assert out.is_file()
    assert list(tmp_path.glob("*.tmp")) == []

    table = pq.read_table(out)
    assert table.num_rows == 2
    assert table.column_names == ["time", "elapsed_s", "hantek.ch1.freq [Hz]", "fluke123.A.main"]
    assert table["hantek.ch1.freq [Hz]"].to_pylist() == [1000.0, None]
    assert table["fluke123.A.main"].to_pylist() == [3.31, 3.29]

    meta = table.schema.metadata
    assert meta is not None and b"metrideck.sidecar" in meta
    sidecar = json.loads(meta[b"metrideck.sidecar"].decode("utf-8"))
    assert sidecar["name"] == "Parquet test"
    assert sidecar["rows"] == 2
    assert sidecar["stop_reason"] == "rows"

    # Custom output path works without sidecar as well
    bare_csv = tmp_path / "bare.csv"
    bare_csv.write_text("time,elapsed_s,x\n2026-12-13T12:00:00+00:00,0.0,42.5\n", encoding="utf-8")
    custom_out = tmp_path / "nested" / "custom.parquet"
    assert export_log_parquet(bare_csv, custom_out) == custom_out
    bare_table = pq.read_table(custom_out)
    assert bare_table["x"].to_pylist() == [42.5]
    assert isinstance(pyarrow.__version__, str)


def test_export_log_parquet_cleans_up_temp_on_failure(tmp_path, monkeypatch):
    pq = pytest.importorskip("pyarrow.parquet")

    csv_path = tmp_path / "log.csv"
    csv_path.write_text("time,elapsed_s,x\n2026-12-13T12:00:00+00:00,0.0,1.0\n", encoding="utf-8")
    out_path = tmp_path / "log.parquet"
    out_path.write_bytes(b"existing-parquet")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pq, "write_table", boom)
    with pytest.raises(OSError, match="disk full"):
        export_log_parquet(csv_path, out_path)

    assert out_path.read_bytes() == b"existing-parquet"
    assert list(tmp_path.glob("*.tmp")) == []
