"""End-to-end integration tests for OpenLCR across Service, CLI, Library, Report, Log correlation, and pytest."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pytest
from click.testing import CliRunner

from metrideck import FakeLCR, OpenLCR, TriggerRule, cli
from metrideck.datalog import CsvLogWriter, HantekSource, LogDefinition, LogRunner, OpenLcrSource, ReadingRef, Waveform
from metrideck.config import DeskConfig
from metrideck.records.library import Library
from metrideck.records.report import export_group_report, export_report
from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.instruments.openlcr import BatchSpec, CapacitorDut, FakeLCRLink
from metrideck.instruments.registry import HANTEK, InstrumentConfig, add_instrument
from metrideck.scope import Scope
from metrideck.service.server import ScopeService


def test_openlcr_through_scope_service_all_rpcs(tmp_path):
    """OpenLCR works end-to-end over protocol-2 ScopeService RPCs (identity, query, write, screen, framed blocks)."""
    fake_lcr = FakeLCRLink(dut=CapacitorDut(capacitance_f=10e-6, esr_ohm=0.25))
    cfg = InstrumentConfig("openlcr", "openlcr", "FAKELCR")
    service = ScopeService(
        lambda resource, ms: FakeTransport(),
        idle_s=60,
        endpoint_dir=tmp_path / "svc",
        instruments=[HANTEK, cfg],
        open_fluke_link=lambda c: fake_lcr,
    )
    ep = service.start()
    try:
        from metrideck.instruments.openlcr.remote import RemoteOpenLcrLink

        link = RemoteOpenLcrLink.connect(ep, "openlcr", name="test-lcr", share=True)
        with OpenLCR(link) as lcr:
            assert lcr.identity.model == "LC1020E"
            assert lcr.opc() is True
            r = lcr.measure()
            assert r.is_stable and r.value is not None

            # Write + verify via SYST:ERR?
            assert lcr.set_freq("10K") == 10000
            assert lcr.config().freq_hz == 10000

            # Binary BMP screen transfer over service payload
            bmp = lcr.screenshot_bmp()
            assert bmp[:2] == b"BM" and len(bmp) == 153666

            # Framed block exports over service
            assert isinstance(lcr.export_log(), list)
            assert isinstance(lcr.export_match(), list)
            assert isinstance(lcr.export_hist("1H"), list)

            # Sweep through service
            sweep = lcr.sweep((100, 1000, 10000), preserve=True)
            assert len(sweep.points) == 3
            assert lcr.config().freq_hz == 10000  # preserved

        # Fluke RPC ops are refused on an OpenLCR slot
        bad_link = RemoteOpenLcrLink.connect(ep, "openlcr", name="bad-op", share=True)
        try:
            with pytest.raises(DsoError, match="not a Fluke connection"):
                bad_link.transport._request({"op": "fluke_identity"})
        finally:
            bad_link.close()

        # Slot status publishes string identity (JSON-serializable)
        st = service.status_v2()["instruments"]["openlcr"]
        assert isinstance(st["identity"], str) and "OpenLCR" in st["identity"]
    finally:
        service.stop()


def test_cli_lcr_fake_commands_and_exports(tmp_path, monkeypatch):
    """`metrideck lcr --fake` supports info, measure, watch, set, sweep, batch, screen, and export."""
    cfg_path = tmp_path / "desk.json"
    captures_dir = tmp_path / "captures"
    reports_dir = tmp_path / "reports"
    DeskConfig(path=cfg_path, captures_dir=captures_dir, reports_dir=reports_dir, logs_dir=tmp_path / "logs").save()
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(cfg_path))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))

    runner = CliRunner()

    res_info = runner.invoke(cli.main, ["--json", "lcr", "--fake", "info"])
    assert res_info.exit_code == 0, res_info.output
    assert json.loads(res_info.output)["identity"]["model"] == "LC1020E"

    res_meas = runner.invoke(cli.main, ["--json", "lcr", "--fake", "measure", "--stable"])
    assert res_meas.exit_code == 0, res_meas.output
    assert json.loads(res_meas.output)["state"] == "stable"

    res_watch = runner.invoke(cli.main, ["--json", "lcr", "--fake", "watch", "--count", "2", "--interval", "0"])
    assert res_watch.exit_code == 0, res_watch.output
    assert len(res_watch.output.strip().splitlines()) == 2

    res_set = runner.invoke(cli.main, ["--json", "lcr", "--fake", "set", "--freq", "10K", "--sec", "ESR"])
    assert res_set.exit_code == 0, res_set.output
    assert json.loads(res_set.output)["freq_hz"] == 10000

    sweep_csv = tmp_path / "sweep.csv"
    res_sweep = runner.invoke(cli.main, [
        "--json", "lcr", "--fake", "sweep",
        "--freqs", "100,1K,10K,100K",
        "--name", "Bulk Cap Sweep",
        "--csv", str(sweep_csv),
        "--save",
        "--xlsx", str(reports_dir),
    ])
    assert res_sweep.exit_code == 0, res_sweep.output
    sw_json = json.loads(res_sweep.output)
    assert len(sw_json["points"]) == 4
    assert sweep_csv.is_file()
    assert Path(sw_json["library"]).is_file()
    assert Path(sw_json["report"]).is_dir()

    batch_csv = tmp_path / "batch.csv"
    res_batch = runner.invoke(cli.main, [
        "--json", "lcr", "--fake", "batch",
        "--nominal", "1e-4", "--unit", "F", "--param", "C", "--tol-pct", "20",
        "--count", "2", "--manual",
        "--name", "Cap Reel Batch",
        "--csv", str(batch_csv),
        "--save",
        "--xlsx", str(reports_dir),
    ])
    assert res_batch.exit_code == 0, res_batch.output
    ba_json = json.loads(res_batch.output)
    assert ba_json["summary"]["total"] == 2
    assert ba_json["summary"]["pass"] == 2
    assert batch_csv.is_file()
    assert Path(ba_json["library"]).is_file()
    assert Path(ba_json["report"]).is_dir()

    bmp_path = tmp_path / "lcr_screen"
    res_screen = runner.invoke(cli.main, ["--json", "lcr", "--fake", "screen", str(bmp_path)])
    assert res_screen.exit_code == 0, res_screen.output
    saved_bmp = Path(json.loads(res_screen.output)["path"])
    assert saved_bmp.suffix == ".bmp" and saved_bmp.read_bytes()[:2] == b"BM"

    lib = Library(captures_dir)
    assert len(lib.list_lcr_sweeps()) == 1
    assert len(lib.list_lcr_batches()) == 1
    assert lib.list_captures() == []  # LCR records never pollute capture listings


def test_cross_instrument_openlcr_log_triggers_hantek_and_exports_group_report(tmp_path, monkeypatch):
    """Meter/LCR-only CLI log with `--trigger` captures Hantek into the same Library Group and exports to Excel."""
    cfg_path = tmp_path / "desk.json"
    captures_dir = tmp_path / "captures"
    logs_dir = tmp_path / "logs"
    reports_dir = tmp_path / "reports"
    reg_path = tmp_path / "instruments.json"
    DeskConfig(path=cfg_path, captures_dir=captures_dir, reports_dir=reports_dir, logs_dir=logs_dir).save()
    add_instrument("openlcr", "COM7", path=reg_path)
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(cfg_path))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg_path))

    runner = CliRunner()
    res = runner.invoke(cli.main, [
        "--fake", "log",
        "--read", "openlcr:primary",
        "--read", "openlcr:secondary",
        "--trigger", "openlcr:primary>0->both:hantek",
        "--every", "0.2",
        "--rows", "2",
        "--name", "esr_watch",
        "--out", str(logs_dir),
    ])
    assert res.exit_code == 0, res.output

    csv_files = list(logs_dir.glob("*_esr_watch.csv"))
    assert len(csv_files) == 1
    log_csv = csv_files[0]
    sidecar = json.loads(log_csv.with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["counts"]["bookmarks"] >= 1
    assert sidecar["counts"]["waveforms"] >= 1

    lib = Library(captures_dir)
    group_id = log_csv.stem
    captures = lib.captures_in_group(group_id)
    assert len(captures) >= 1
    assert "Correlated trigger:" in captures[0].notes

    # Also attach an LCR sweep and batch to the same group and export one unified Excel report
    with FakeLCR() as lcr:
        sw = lcr.sweep((100, 1000, 10000), name="Correlated Sweep")
        sess = lcr.batch_session(BatchSpec(nominal=1e-4, unit="F", param="C", tol_pct=20.0), name="Correlated Batch")
        sess.record_manual()
        ba = sess.result()

    grp = {"id": group_id, "started": sidecar["started"], "instruments": ["openlcr", "hantek"], "log": str(log_csv)}
    lib.save_lcr_sweep(sw, group=grp)
    lib.save_lcr_batch(ba, group=grp)

    report_dir = export_group_report(lib, group_id, name="Unified Bench Report", sections={}, reports_dir=reports_dir)
    xlsx = report_dir / "Unified Bench Report.xlsx"
    assert xlsx.is_file()

    wb = openpyxl.load_workbook(xlsx)
    ws = wb["Summary"]
    all_text = "\n".join(str(cell.value) for row in ws.iter_rows() for cell in row if cell.value is not None)
    assert "Correlated log & anomalies" in all_text
    assert "LCR frequency sweep" in all_text
    assert "LCR component batch" in all_text
    assert "PASS" in all_text
    assert len(ws._charts) >= 2  # waveform chart + LCR sweep log-frequency chart


def test_pytest_plugin_instrument_openlcr_fake(pytester):
    pytester.makepyfile("""
        from metrideck import OpenLCR

        def test_lcr_fixture(instrument):
            lcr = instrument("openlcr")
            assert isinstance(lcr, OpenLCR)
            r = lcr.measure()
            assert r.is_stable and r.value is not None
    """)
    result = pytester.runpytest("--metrideck-fake", "-q")
    result.assert_outcomes(passed=1)


def test_core_headless_modules_import_zero_pyside6():
    """Architectural Invariant #1: importing headless MetriDeck core never pulls in PySide6."""
    code = (
        "import sys; "
        "import metrideck; "
        "import metrideck.instruments.openlcr; "
        "import metrideck.datalog; "
        "import metrideck.records.library; "
        "import metrideck.records.report; "
        "import metrideck.cli_lcr; "
        "bad = [m for m in sys.modules if m.startswith('PySide6') or m.startswith('shiboken6')]; "
        "assert not bad, f'PySide6 imported in headless core: {bad}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_cli_lcr_set_warns_when_the_meter_sets_something_else_and_holds_the_meter(monkeypatch):
    """Review finding 7: `lcr set` reads each setting back, and one the meter set differently from the request
    (5500 Hz becomes one of its own frequencies) is a warning, not silence. The writes run under one hold."""
    from metrideck.instruments.openlcr import driver as lcr_driver

    held: list[str] = []
    real_hold = lcr_driver.OpenLCR.hold

    def hold(self, wait_s=None):
        held.append("hold")
        return real_hold(self, wait_s)

    monkeypatch.setattr(lcr_driver.OpenLCR, "hold", hold)
    runner = CliRunner()
    res = runner.invoke(cli.main, ["--json", "lcr", "--fake", "set", "--freq", "5500", "--sec", "ESR"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["freq_hz"] != 5500
    assert data["warnings"] == [f"FREQ: asked for 5500 Hz, the meter has {data['freq_hz']} Hz"]
    assert held == ["hold"]
    res = runner.invoke(cli.main, ["lcr", "--fake", "set", "--freq", "10K"])
    assert res.exit_code == 0 and "warning" not in res.output
