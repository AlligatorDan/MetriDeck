"""Integration tests for Phase 3A-2 LAN oscilloscopes across Registry, Service, CLI, Datalog, and Desk."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

import metrideck
from metrideck.cli import main
from metrideck.datalog import CsvLogWriter, LogDefinition, LogRunner, ReadingRef, ScpiScopeSource, header_units
from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.protocols import WaveformSource
from metrideck.instruments import registry
from metrideck.instruments.models import get_model
from metrideck.instruments.registry import InstrumentConfig
from metrideck.instruments.scpi_scopes import FakeSiglentHD, SiglentHD
from metrideck.service import launch as service_launch
from metrideck.service.server import ScopeService
from metrideck.transport import FakeScpiTransport
from metrideck.waveform import Capture


# ---- Headless purity, registry & Python API ------------------------------------------------------

def test_headless_scpi_scopes_import_never_loads_pyside6():
    code = (
        "import sys, metrideck.instruments.scpi_scopes; "
        "assert 'PySide6' not in sys.modules, 'PySide6 leaked into scpi_scopes'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_registry_models_default_ports_and_untested_label(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    expected = {
        "siglent-sds800x-hd": (4, 5025),
        "siglent-sds802x-hd": (2, 5025),
        "rigol-dho800": (4, 5555),
        "rigol-dho802": (2, 5555),
    }
    for model_id, (n_ch, port) in expected.items():
        reg = REGISTRY.get(model_id)
        assert reg.model.tested_firmware is None
        assert reg.default_port == port
        desc = get_model(model_id)
        assert desc is not None
        assert len(desc.channels) == n_ch
        assert "waveform_source" in desc.capabilities
        assert "scalar_meter" not in desc.capabilities
        assert "normal" in desc.captures

    # Default port normalization: Rigol defaults to 5555, Siglent to 5025
    rigol_cfg = registry.add_instrument("rigol-dho800", address="192.168.1.60")
    assert rigol_cfg.address == "tcp://192.168.1.60:5555"
    sig_cfg = registry.add_instrument("siglent-sds800x-hd", address="192.168.1.61")
    assert sig_cfg.address == "tcp://192.168.1.61:5025"


def test_open_instrument_4ch_capture_and_npz_roundtrip(tmp_path):
    for model_id in ("siglent-sds800x-hd", "rigol-dho800"):
        with metrideck.open_instrument(model_id, fake=True) as scope:
            assert isinstance(scope, WaveformSource)
            for ch in (1, 2, 3, 4):
                scope.set_channel(ch, enabled=True)
            cap = scope.capture(depth=1000)
            assert cap.ch1 is not None and cap.ch2 is not None and cap.ch3 is not None and cap.ch4 is not None
            npz = tmp_path / f"{model_id}.npz"
            cap.save(npz)
            reloaded = Capture.load(npz)
            assert set(reloaded.traces.keys()) == {1, 2, 3, 4}
            assert reloaded.ch3 is not None and reloaded.ch4 is not None
            assert len(reloaded.ch4.volts) == 1000


# ---- Service-backed RemoteScpiTransport binary waveform transfer ---------------------------------

def test_service_remote_scpi_transport_binary_waveform_capture(tmp_path, monkeypatch):
    """Verify SiglentHD captures full binary WAVEDESC + IEEE-488.2 blocks through ScopeService."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    cfg = registry.add_instrument("siglent-sds800x-hd", address="tcp://192.168.1.88:5025", id="sds1")

    sim = FakeSiglentHD(channel_count=4, points=1500, max_chunk=1000)
    sim.ch_state[3]["on"] = True

    def _open_slot_link(inst_cfg: InstrumentConfig):
        assert inst_cfg.model == "siglent-sds800x-hd"
        return FakeScpiTransport(sim.handle, resource_name=inst_cfg.endpoint)

    svc = ScopeService(
        lambda _sn, _t: FakeScpiTransport(lambda _cmd: "Hantek,DSO2D15,0,3.0"),
        endpoint_dir=tmp_path / "svc",
        idle_s=60.0,
        instruments=[cfg],
        open_fluke_link=_open_slot_link,
    )
    svc.start()
    try:
        # Wait for service discovery file
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if service_launch.find_service() is not None:
                break
            time.sleep(0.05)
        assert service_launch.find_service() is not None

        # Open SiglentHD pointing at configured service slot "sds1"
        with SiglentHD.open("tcp://192.168.1.88:5025", instrument_id="sds1") as scope:
            cap = scope.capture()
            assert set(cap.traces.keys()) == {1, 2, 3}
            assert len(cap.ch1.volts) == 1500
            assert scope.measure(1)["vpp"] == pytest.approx(2.0, abs=0.1)
    finally:
        svc.stop()


def test_service_remote_scpi_transport_large_capture_over_131k_points_and_lock_atomicity(tmp_path, monkeypatch):
    """C1 & H5: >131k-pt WORD capture stays below 256 KiB service frame limit, and concurrent clients never interleave."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    cfg = registry.add_instrument("siglent-sds800x-hd", address="tcp://192.168.1.89:5025", id="sds-big")

    # 160,000 pts > 131,072 pts (256 KiB / 2 bytes) with max_chunk=200_000 — would crash without C1 fix!
    sim = FakeSiglentHD(channel_count=4, points=160_000, max_chunk=200_000)
    cmd_log: list[str] = []

    def _recording_handler(cmd: str):
        cmd_log.append(cmd.strip().upper())
        return sim.handle(cmd)

    svc = ScopeService(
        lambda _sn, _t: FakeScpiTransport(lambda _cmd: "Hantek,DSO2D15,0,3.0"),
        endpoint_dir=tmp_path / "svc",
        idle_s=60.0,
        instruments=[cfg],
        open_fluke_link=lambda inst_cfg: FakeScpiTransport(_recording_handler, resource_name=inst_cfg.endpoint),
    )
    svc.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and service_launch.find_service() is None:
            time.sleep(0.05)

        # C1: 160,000-point WORD capture over service succeeds cleanly via chunk capping
        with SiglentHD.open("tcp://192.168.1.89:5025", instrument_id="sds-big") as scope:
            cap = scope.capture(channels=[1], depth=None)
            assert len(cap.ch1.volts) == 160_000

        # H5: Two concurrent clients capturing CH1 vs CH2 never interleave :WAV:SOUR / :WAV:DATA?
        sim.points = 4000
        sim.max_chunk = 1000
        cmd_log.clear()
        errors: list[Exception] = []
        results: dict[int, int] = {}

        def _worker(ch: int):
            try:
                with SiglentHD.open("tcp://192.168.1.89:5025", instrument_id="sds-big") as sc:
                    c = sc.capture(channels=[ch], depth=None)
                    results[ch] = len(c.traces[ch].volts)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(1,))
        t2 = threading.Thread(target=_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert not errors, f"concurrent capture errors: {errors}"
        assert results == {1: 4000, 2: 4000}

        # Verify strictly non-interleaved ordering: all 4 :WAV:DATA? chunks for the first SOURCE
        # complete BEFORE the second :WAV:SOURCE is issued (H5).
        src_indices = [i for i, c in enumerate(cmd_log) if c.startswith(":WAVEFORM:SOURCE ")]
        assert len(src_indices) == 2
        assert cmd_log[src_indices[0]] != cmd_log[src_indices[1]]
        first_data = [i for i in range(src_indices[0], src_indices[1]) if cmd_log[i] == ":WAVEFORM:DATA?"]
        second_data = [i for i in range(src_indices[1], len(cmd_log)) if cmd_log[i] == ":WAVEFORM:DATA?"]
        assert len(first_data) == 4
        assert len(second_data) == 4
        assert max(first_data) < src_indices[1]
    finally:
        svc.stop()


# ---- CLI tests -----------------------------------------------------------------------------------

def test_cli_drivers_list_capture_measure_and_add(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    runner = CliRunner()

    # drivers list shows oscilloscope archetype
    r_drv = runner.invoke(main, ["--json", "drivers", "list"])
    assert r_drv.exit_code == 0, r_drv.output
    rows = {r["id"]: r for r in json.loads(r_drv.output)}
    assert rows["siglent-sds800x-hd"]["archetype"] == "oscilloscope"
    assert rows["rigol-dho800"]["archetype"] == "oscilloscope"

    # --fake -i siglent-sds800x-hd capture --npz
    out_npz = tmp_path / "sig.npz"
    r_cap = runner.invoke(main, ["--json", "--fake", "-i", "siglent-sds800x-hd", "capture", "--npz", str(out_npz)])
    assert r_cap.exit_code == 0, r_cap.output
    assert out_npz.exists()
    cap = Capture.load(out_npz)
    assert cap.ch1 is not None and cap.ch2 is not None

    # --fake -i rigol-dho800 measure ch1 vpp freq
    r_meas = runner.invoke(main, ["--json", "--fake", "-i", "rigol-dho800", "measure", "ch1", "vpp", "freq"])
    assert r_meas.exit_code == 0, r_meas.output
    data = json.loads(r_meas.output)
    assert data["vpp"] == pytest.approx(2.0, abs=0.1)
    assert data["freq"] == pytest.approx(1000.0, rel=0.02)

    # instruments add rigol-dho800 defaults port to 5555
    r_add = runner.invoke(main, ["instruments", "add", "rigol-dho800", "--address", "192.168.1.90"])
    assert r_add.exit_code == 0, r_add.output
    assert "tcp://192.168.1.90:5555" in r_add.output


# ---- Datalog integration -------------------------------------------------------------------------

def test_scpi_scope_source_datalog_rows(tmp_path):
    with SiglentHD.open(fake=True) as scope:
        src = ScpiScopeSource(scope, "sds1")
        defn = LogDefinition(
            name="lan-scope-log",
            readings=(ReadingRef("sds1", "ch1.vpp"), ReadingRef("sds1", "ch2.freq")),
            interval_s=0.2,
            max_rows=2,
        )
        sources = {"sds1": src}
        writer = CsvLogWriter(
            tmp_path,
            defn,
            sources,
            started=datetime.now(timezone.utc),
            units=header_units(defn, sources),
        )
        runner = LogRunner(defn, sources, writer)
        ending = runner.run()
        assert ending == "rows"
        text = writer.csv_path.read_text(encoding="utf-8")
        lines = text.strip().splitlines()
        assert len(lines) == 3
        assert "sds1.ch1.vpp" in lines[0]
        assert "sds1.ch2.freq" in lines[0]

        # M6: one bad channel name fails only that reading, never the valid channels in the row
        mixed = src.read(["ch1.vpp", "ch9.vpp"])
        assert mixed["ch1.vpp"][0] == pytest.approx(2.0, abs=0.1)
        assert mixed["ch1.vpp"][1] is None
        assert mixed["ch9.vpp"][0] is None
        assert "out of range" in (mixed["ch9.vpp"][1] or "")


# ---- Desk UI: ScpiScopePanel, InstrumentsPage, BenchView, ADR-001 zero duplication ---------------

def test_desk_scpi_scope_panel_capture_live_controls_and_theme(qtbot, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.records.library import Library
    from metrideck.desk.scpi_scope_panel import ScpiScopePanel

    lib = Library(tmp_path / "lib")
    cfg4 = InstrumentConfig("sds1", "siglent-sds800x-hd", port=None, address="tcp://192.168.1.50:5025")
    panel = ScpiScopePanel(cfg4, lib, fake=True)
    qtbot.addWidget(panel)

    # 4 channels created; untested badge visible
    assert set(panel.ch_boxes.keys()) == {1, 2, 3, 4}
    assert not panel._untested_badge.isHidden()

    # Read settings populates controls
    panel.request_read_settings()
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)
    assert panel.ch_boxes[1].isChecked() is True
    assert panel.ch_boxes[3].isChecked() is False

    # Capture saves to Library and plots traces
    saved: list[object] = []
    panel.capture_saved.connect(saved.append)
    panel.capture_button.click()
    qtbot.waitUntil(lambda: len(saved) == 1 and not panel.saves_pending(), timeout=5000)
    assert panel.last_capture is not None
    assert panel.last_capture.ch1 is not None

    # Hide/Show controls toggle works (checked = controls visible)
    assert panel.controls_toggle.isChecked() is True
    panel.controls_toggle.setChecked(False)
    assert panel._controls_scroll.isHidden()
    panel.controls_toggle.setChecked(True)
    assert not panel._controls_scroll.isHidden()

    # Live mode toggles on and off cleanly
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: panel.save_frame_button.isEnabled(), timeout=5000)
    panel.live_button.setChecked(False)
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)

    # Theme toggle Dark -> Light -> Dark
    panel.apply_theme(False)
    panel.apply_theme(True)

    # Non-blocking shutdown
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)

    # 2-channel Rigol DHO802 only creates CH1 & CH2
    cfg2 = InstrumentConfig("dho2", "rigol-dho802", port=None, address="tcp://192.168.1.51:5555")
    panel2 = ScpiScopePanel(cfg2, lib, fake=True)
    qtbot.addWidget(panel2)
    assert set(panel2.ch_boxes.keys()) == {1, 2}
    panel2.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


def test_desk_waveforms_owns_lan_scope_with_zero_meters_duplication_and_bench_capture(qtbot, tmp_path, monkeypatch):
    """ADR-001: LAN scope lives in InstrumentsPage (Waveforms) + BenchView, NEVER duplicated in MetersPage."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool, Signal
    from PySide6.QtWidgets import QWidget

    from metrideck.config import DeskConfig
    from metrideck.desk.instruments_page import BENCH, InstrumentsPage
    from metrideck.records.library import Library
    from metrideck.desk.meters_page import MetersPage
    from metrideck.desk.scpi_scope_panel import ScpiScopePanel

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    registry.add_instrument("siglent-sds800x-hd", address="tcp://192.168.1.50:5025", id="sds1")
    registry.add_instrument("rigol-dho800", address="192.168.1.51", id="dho1")

    class _StubCaptureTab(QWidget):
        capture_saved = Signal(object)
        controls_changed = Signal()
        record_changed = Signal(object)
        message = Signal(str)
        bench_capture_done = Signal(object, object, object)

        def __init__(self):
            super().__init__()
            self.last_capture = None
            self.last_capture_name = None
            self.last_capture_settings = None
            self.last_capture_math = None

        def bench_summary(self) -> str:
            return "Hantek stub"

        def request_bench_capture(self, tag, group, *, captures_dir=None):
            self.bench_capture_done.emit(tag, None, "no scope")

        def bench_saving(self):
            return None

        def capture_in_progress(self) -> bool:
            return False

        def shutdown(self) -> bool:
            return True

    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "desk.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")

    meters = MetersPage(lib, cfg, make_fluke_worker=lambda _c: None)
    qtbot.addWidget(meters)
    # ADR-001: Zero duplication — neither LAN scope appears in MetersPage or its watch deck!
    assert "sds1" not in meters.panels
    assert "dho1" not in meters.panels
    assert meters.ordered_ids() == []

    stub_hantek = _StubCaptureTab()
    page = InstrumentsPage(stub_hantek, lib, meter_panels=meters.panels)
    page.set_demo(True)
    qtbot.addWidget(page)

    assert "sds1" in page.panels and isinstance(page.panels["sds1"], ScpiScopePanel)
    assert "dho1" in page.panels and isinstance(page.panels["dho1"], ScpiScopePanel)
    assert "sds1" in page.instrument_list.ids()
    assert "dho1" in page.instrument_list.ids()
    assert "sds1" in page.bench_page.lanes
    assert "dho1" in page.bench_page.lanes

    # Selecting LAN scope switches stack to its ScpiScopePanel
    page.select("sds1")
    assert page.stack.currentWidget() is page.panels["sds1"]

    # BenchView Capture All captures both LAN scopes in parallel
    page.select(BENCH)
    manifests: list[object] = []
    page.group_finished.connect(manifests.append)
    page.bench_page.capture()
    qtbot.waitUntil(lambda: len(manifests) == 1, timeout=10_000)
    manifest = manifests[0]
    assert "sds1" in manifest["captured"]
    assert "dho1" in manifest["captured"]

    page.shutdown()
    meters.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


def test_desk_scpi_scope_panel_error_recovery_live_stop_and_close_mid_bench_capture(qtbot, tmp_path, monkeypatch):
    """M3, M4, M5: drops broken driver on DsoError, stops Live on error, and delivers Capture-all on mid-run close."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.records.library import Library
    from metrideck.desk.scpi_scope_panel import ScpiScopePanel
    from metrideck.errors import ServiceGone

    lib = Library(tmp_path / "lib")
    cfg = InstrumentConfig("sds_err", "siglent-sds800x-hd", port=None, address="tcp://192.168.1.50:5025")

    # M3 & M5: First driver raises ServiceGone -> Live stops automatically AND _driver is cleared; second open succeeds!
    open_calls = 0

    def _fake_open(_model, _ep, **_kw):
        nonlocal open_calls
        open_calls += 1
        if open_calls == 1:
            def _boom(_cmd: str):
                raise ServiceGone("service restarted")
            return SiglentHD(FakeScpiTransport(_boom), channel_count=4)
        return FakeSiglentHD.create_driver(channel_count=4, points=1000)

    monkeypatch.setattr("metrideck.desk.scpi_scope_panel.REGISTRY.open_driver", _fake_open)
    panel = ScpiScopePanel(cfg, lib, fake=False)
    qtbot.addWidget(panel)

    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: not panel.saves_pending() and not panel._live, timeout=5000)
    assert panel._live is False
    assert panel._driver is None  # M3: broken driver dropped!
    assert open_calls == 1

    # Next Capture re-opens cleanly via open_driver (#2)
    saved: list[object] = []
    panel.capture_saved.connect(saved.append)
    panel.capture_button.click()
    qtbot.waitUntil(lambda: len(saved) == 1 and not panel.saves_pending(), timeout=5000)
    assert open_calls == 2

    # Save current frame works offline without touching the scope driver (non-blocking #4)
    panel._close_driver_locked()
    monkeypatch.setattr(
        "metrideck.desk.scpi_scope_panel.REGISTRY.open_driver",
        lambda *_a, **_kw: (_ for _ in ()).throw(ServiceGone("offline")),
    )
    panel.request_save_current_frame()
    qtbot.waitUntil(lambda: len(saved) == 2 and not panel.saves_pending(), timeout=5000)
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)

    # M4: Closing panel mid-bench-capture still emits bench_capture_done with the saved record!
    entered = threading.Event()
    release = threading.Event()
    sim = FakeSiglentHD(channel_count=4, points=1000)

    def _gated(cmd: str):
        if cmd.strip().upper() == ":WAVEFORM:DATA?":
            entered.set()
            release.wait(timeout=5.0)
        return sim.handle(cmd)

    drv = SiglentHD(FakeScpiTransport(_gated), channel_count=4)
    panel_bench = ScpiScopePanel(cfg, lib, driver=drv)
    qtbot.addWidget(panel_bench)
    bench_answers: list[tuple] = []
    panel_bench.bench_capture_done.connect(lambda tag, rec, reason: bench_answers.append((tag, rec, reason)))
    panel_bench.request_bench_capture("tag1", {"id": "g1"})
    assert entered.wait(timeout=5.0)
    panel_bench.shutdown()  # closed while capture is still in flight!
    release.set()
    qtbot.waitUntil(lambda: len(bench_answers) == 1, timeout=5000)
    assert bench_answers[0][0] == "tag1"
    assert bench_answers[0][1] is not None
    assert bench_answers[0][2] is None
    assert QThreadPool.globalInstance().waitForDone(10_000)
    drv.close()
