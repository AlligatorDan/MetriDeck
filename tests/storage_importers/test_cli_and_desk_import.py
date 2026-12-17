"""Tests for Phase 3A-3 headless purity, CLI `metrideck import` / `--format` / `--from`, and Desk `LibraryTab` Import."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import numpy as np
import pytest
from click.testing import CliRunner

import metrideck
from metrideck.cli import main
from metrideck.importers import build_rigol_rg01_bin, build_tek_wfm003
from metrideck.instruments.scpi_scopes.siglent_hd import WaveDesc, pack_wavedesc


def test_headless_storage_and_importers_never_load_pyside6():
    code = (
        "import sys, metrideck, metrideck.storage, metrideck.importers; "
        "assert 'PySide6' not in sys.modules, 'PySide6 leaked into storage/importers'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_cli_import_all_formats_and_error_exit_code_2(tmp_path):
    pytest.importorskip("pyarrow")
    runner = CliRunner()
    lib_dir = tmp_path / "lib"

    # Tektronix WFM#003 -> Library as Parquet
    t = np.arange(1000, dtype=np.float64) / 200_000.0
    v = np.sin(2.0 * np.pi * 1000.0 * t)
    tek_path = tmp_path / "bench_tek.wfm"
    tek_path.write_bytes(build_tek_wfm003(v, srate=200_000.0))

    res = runner.invoke(
        main,
        [
            "--json",
            "import",
            str(tek_path),
            "--name",
            "Tek Rail",
            "--notes",
            "imported from MSO",
            "--storage",
            "parquet",
            "--captures-dir",
            str(lib_dir),
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["format"] == "tek-wfm"
    assert data["storage_format"] == "parquet"
    assert data["channels"] == [1]
    assert data["points"] == 1000
    assert data["saved"].endswith(".parquet")

    # M5: `metrideck stats/spectrum --from <parquet>` works seamlessly on Parquet Library captures!
    r_from = runner.invoke(main, ["--json", "stats", "ch1", "periods", "--from", data["saved"]])
    assert r_from.exit_code == 0, r_from.output
    assert json.loads(r_from.output)["mean"] == pytest.approx(1e-3, rel=0.05)

    # Import Rigol RG01 .bin & Siglent WAVEDESC .bin
    rigol_path = tmp_path / "rigol.bin"
    rigol_path.write_bytes(build_rigol_rg01_bin({1: v, 2: 0.5 * v}, srate=200_000.0))
    r_rig = runner.invoke(main, ["import", str(rigol_path), "--captures-dir", str(lib_dir)])
    assert r_rig.exit_code == 0, r_rig.output
    assert "rigol-wfm" in r_rig.output

    desc = WaveDesc(1, 1, len(v), 0, 1, 1.0, 0.0, 7680.0, 12, 1.0 / 200_000.0, 0.0, 1.0)
    sig_path = tmp_path / "sig_wd.bin"
    sig_path.write_bytes(pack_wavedesc(desc) + np.round(v * 7680.0).astype("<i2").tobytes())
    r_sig = runner.invoke(main, ["import", str(sig_path), "--captures-dir", str(lib_dir)])
    assert r_sig.exit_code == 0, r_sig.output
    assert "siglent-bin" in r_sig.output

    # H3: Parse/format errors AND truncated WAVEDESC (ProtocolError) MUST exit with code 2 (no traceback!)
    for bad_name, bad_bytes in (("corrupt.wfm", b"GARBAGE"), ("trunc_wd.bin", b"WAVEDESC" + b"\x00" * 350)):
        bad = tmp_path / bad_name
        bad.write_bytes(bad_bytes)
        r_bad = runner.invoke(main, ["import", str(bad), "--captures-dir", str(lib_dir)])
        assert r_bad.exit_code == 2, f"{bad_name} exited {r_bad.exit_code}: {r_bad.output}"
        assert "Traceback" not in r_bad.output


def test_cli_capture_format_parquet_and_preflight_validation_m2(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    runner = CliRunner()

    # Hantek fake capture -> parquet
    out1 = tmp_path / "hantek_cap"
    r1 = runner.invoke(main, ["--json", "--fake", "capture", "--out", str(out1), "--format", "parquet"])
    assert r1.exit_code == 0, r1.output
    d1 = json.loads(r1.output)
    assert d1["storage_format"] == "parquet"
    assert d1["saved"].endswith(".parquet")
    cap1 = metrideck.load_capture_data(d1["saved"])
    assert cap1.points > 0

    # Siglent HD fake capture -> parquet
    out2 = tmp_path / "siglent_cap"
    r2 = runner.invoke(
        main,
        ["--json", "--fake", "-i", "siglent-sds800x-hd", "capture", "--out", str(out2), "--format", "parquet"],
    )
    assert r2.exit_code == 0, r2.output
    d2 = json.loads(r2.output)
    assert d2["storage_format"] == "parquet"
    assert d2["saved"].endswith(".parquet")
    cap2 = metrideck.load_capture_data(d2["saved"])
    assert set(cap2.traces) == {1, 2}

    # M2: missing optional backend fails BEFORE opening/acquiring from scope!
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: False)
    opened = []
    monkeypatch.setattr("metrideck.cli_scpi._open_lan_scope", lambda *_a, **_kw: opened.append(True))
    r_fail = runner.invoke(
        main,
        ["--fake", "-i", "siglent-sds800x-hd", "capture", "--out", str(tmp_path / "x.h5"), "--format", "hdf5"],
    )
    assert r_fail.exit_code != 0
    assert opened == []

    # Nits: passing both --out and --npz fails cleanly; --out + --csv resolving to same file fails cleanly
    r_both = runner.invoke(main, ["--fake", "capture", "--out", str(tmp_path / "a"), "--npz", str(tmp_path / "b")])
    assert r_both.exit_code != 0
    assert "not both" in r_both.output

    same = tmp_path / "collide"
    r_same = runner.invoke(
        main,
        ["--fake", "capture", "--out", str(same), "--format", "parquet", "--csv", f"{same}.parquet"],
    )
    assert r_same.exit_code != 0
    assert "same file" in r_same.output


def test_desk_library_tab_import_button_and_async_import(qtbot, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")

    from metrideck.desk.config import DeskConfig
    from metrideck.desk.library import Library
    from metrideck.desk.library_tab import LibraryTab

    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "desk.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    tab = LibraryTab(lib, cfg)
    qtbot.addWidget(tab)

    assert tab.import_button.text() == "Import…"
    assert tab.open_button.text() == "Open capture…"
    assert tab.import_button.isEnabled()

    # Create a Rigol CSV fixture and import via LibraryTab.import_path()
    csv_path = tmp_path / "bench_rigol.csv"
    lines = ["X,CH1,Start,Increment", "Sequence,Volt,-1.0e-3,2.0e-6"]
    for i in range(500):
        lines.append(f"{i},{np.sin(2 * np.pi * i / 50.0):.5f},")
    csv_path.write_text("\n".join(lines), encoding="utf-8")

    opened: list[object] = []
    tab.open_requested.connect(opened.append)
    tab.import_path(csv_path)
    qtbot.waitUntil(lambda: len(opened) == 1 and tab.import_button.isEnabled(), timeout=5000)

    rec = opened[0]
    assert rec.name == "bench_rigol"
    assert rec.points == 500
    assert rec.channels == [1]
    assert rec.load_capture().ch1.vpp() == pytest.approx(2.0, abs=0.05)

    # Error path emits message with exception class and re-enables button
    msgs: list[str] = []
    tab.message.connect(msgs.append)
    bad = tmp_path / "bad.wfm"
    bad.write_bytes(b"NOPE")
    tab.import_path(bad)
    qtbot.waitUntil(
        lambda: any("ImportFormatError" in m for m in msgs) and tab.import_button.isEnabled(),
        timeout=5000,
    )

    tab.shutdown()
