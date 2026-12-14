"""Phase 2 GUI integration tests: Fluke saved memory recall, LogTab correlation triggers & Parquet export,
ReportTab OpenLCR + correlated log export, and BenchView scalar-meter handling."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QFileDialog  # noqa: E402

from metrideck.datalog.definition import LogDefinition, ReadingRef, TriggerRule  # noqa: E402
from metrideck.desk.bench_view import BenchView  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.fluke_panel import FlukePanel  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.library import Library  # noqa: E402
from metrideck.desk import log_tab as log_tab_mod  # noqa: E402
from metrideck.desk.log_tab import LogTab  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.desk.openlcr_panel import OpenLcrPanel  # noqa: E402
from metrideck.desk.openlcr_worker import OpenLcrWorker  # noqa: E402
from metrideck.desk.report_tab import ReportTab  # noqa: E402
from metrideck.instruments.fluke import sim199c  # noqa: E402
from metrideck.waveform import Capture, Trace  # noqa: E402
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter  # noqa: E402
from metrideck.instruments.openlcr import (  # noqa: E402
    BatchSpec,
    CapacitorDut,
    FakeLCRLink,
    OpenLCR,
)
from metrideck.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_bench_view import FlukeStub, HantekStub  # noqa: E402
from .test_fluke_panel import until  # noqa: E402


# ---- P2.2: Fluke saved memory recall UI ------------------------------------------------------------

def test_fluke_panel_saved_memory_scan_and_recall_capture(qtbot, tmp_path):
    """Scanning saved memory on a simulated 199C finds stored registers and recalls+captures into Library."""
    link = sim199c.fake_link(mode="scope")
    port = link._port
    port.stored[15] = port.setup
    meter = FlukeScopeMeter(link)
    cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")
    library = Library(tmp_path / "caps")
    worker = FlukeWorker(cfg, connect=lambda *a, **kw: meter).start()
    panel = FlukePanel(cfg, library, worker)
    qtbot.addWidget(panel)
    try:
        assert not panel.memory_box.isHidden()
        panel.list_memory_button.click()
        until(qtbot, lambda: len(panel._memory_registers) == 1, timeout=10000)
        assert panel.memory_combo.count() == 1
        assert panel.memory_combo.currentData() == 15

        saved: list = []
        panel.capture_saved.connect(saved.append)
        panel.recall_capture_button.click()
        until(qtbot, lambda: len(saved) == 1 and not panel.capture_in_progress(), timeout=15000)
        rec = saved[0]
        assert rec.settings.get("Fluke recalled register") == "15"
        assert "(mem 15)" in rec.name
        assert bool(panel.view.curves)
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_fluke190_hides_saved_memory_box(qtbot, tmp_path):
    """Fluke 190 Series II has qs_registers=None, so Saved memory is hidden."""
    from .test_fluke_panel import StubFlukeWorker

    cfg = InstrumentConfig("fluke190", "fluke190", "FAKE190")
    panel = FlukePanel(cfg, Library(tmp_path / "caps"), StubFlukeWorker(cfg))
    qtbot.addWidget(panel)
    assert panel.memory_box.isHidden()


# ---- P2.4 & P2.1: LogTab OpenLCR readings, correlation triggers, and Parquet export ----------------

def test_log_tab_openlcr_readings_and_correlation_triggers_preset_roundtrip(qtbot, tmp_path, monkeypatch):
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    worker = LogWorker(library=lib)
    tab = LogTab(lib, cfg, worker)
    qtbot.addWidget(tab)

    tab.set_instruments([("hantek", "dso2d15"), ("openlcr", "openlcr")])
    assert "openlcr:primary" in tab.reading_checks
    assert "openlcr:z" in tab.reading_checks

    idx = tab.trigger_reading_combo.findData("openlcr:primary")
    assert idx >= 0
    tab.trigger_reading_combo.setCurrentIndex(idx)
    tab.trigger_op_combo.setCurrentIndex(tab.trigger_op_combo.findData("outside"))
    assert not tab.trigger_high_edit.isHidden()
    tab.trigger_threshold_edit.setText("90e-6")
    tab.trigger_high_edit.setText("110e-6")
    tab.trigger_action_combo.setCurrentIndex(tab.trigger_action_combo.findData("both"))
    tab.trigger_target_combo.setCurrentIndex(tab.trigger_target_combo.findData("hantek"))
    tab.add_trigger_button.click()

    assert len(tab.trigger_rules()) == 1
    assert tab.reading_checks["openlcr:primary"].isChecked()  # auto-ticked
    defn = tab.definition()
    assert len(defn.triggers) == 1
    rule = defn.triggers[0]
    assert rule.op == "outside" and rule.threshold == pytest.approx(90e-6)
    assert rule.threshold_high == pytest.approx(110e-6)
    assert rule.action == "both" and rule.capture_instrument == "hantek"

    preset_path = tmp_path / "corr_preset.json"
    defn.save_preset(preset_path)

    # Remove trigger, then load preset back
    tab.triggers_list.setCurrentRow(0)
    tab.remove_trigger_button.click()
    assert tab.trigger_rules() == ()

    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(preset_path), "")))
    tab.load_preset_button.click()
    assert len(tab.trigger_rules()) == 1
    assert tab.trigger_rules()[0] == rule


def test_log_tab_highlights_bookmarked_rows_and_parquet_missing_hint(qtbot, tmp_path, monkeypatch):
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    worker = LogWorker(library=lib)
    tab = LogTab(lib, cfg, worker)
    qtbot.addWidget(tab)

    tab._add_row({
        "row": 1,
        "time": "2026-12-13T20:00:00",
        "elapsed_s": 0.0,
        "values": {"openlcr:primary": 1.2e-4},
        "events": [{"kind": "bookmark", "label": "cap high", "value": 1.2e-4}],
    })
    assert tab.table.rowCount() == 1
    assert "cap high" in tab.table.item(0, 0).toolTip()

    # LogRunner emits (kind, event_dict) tuples from _stage(); verify those also highlight & tooltip.
    tab._add_row({
        "row": 2,
        "time": "2026-12-13T20:00:01",
        "elapsed_s": 1.0,
        "values": {"openlcr:primary": 1.5e-4},
        "events": [("bookmark", {"label": "tuple bookmark", "rule": "openlcr:primary>1e-4", "value": 1.5e-4})],
    })
    assert tab.table.rowCount() == 2
    assert "tuple bookmark" in tab.table.item(1, 0).toolTip()
    assert tab.table.item(1, 0).background().color().alpha() > 0

    # Non-capturable trigger target (openlcr) is refused upfront by preset_refusals().
    from metrideck.datalog.definition import LogDefinition, ReadingRef, TriggerRule
    bad_defn = LogDefinition(
        name="bad_target",
        readings=(ReadingRef("openlcr", "primary"),),
        interval_s=1.0,
        triggers=(TriggerRule(
            reading=ReadingRef("openlcr", "primary"),
            op="gt",
            threshold=1.0,
            action="capture",
            capture_instrument="openlcr",
        ),),
    )
    refusals = log_tab_mod.preset_refusals(bad_defn, {"openlcr:primary"}, models={"openlcr": "openlcr"})
    assert any("does not support waveform captures" in msg for msg in refusals)

    csv_file = tmp_path / "sample.csv"
    csv_file.write_text("row,time\n1,2026-12-13T20:00:00\n", encoding="utf-8")
    tab._last_csv_path = csv_file
    tab._paint_running()
    assert tab.export_parquet_button.isEnabled()

    heard: list[str] = []
    tab.message.connect(heard.append)
    monkeypatch.setattr(log_tab_mod, "parquet_available", lambda: False)
    tab.export_parquet_button.click()
    assert heard and "metrideck[parquet]" in heard[-1]


# ---- P2.3 & P2.4: ReportTab OpenLCR sweeps/batches + correlated log CSVs ---------------------------

def test_report_tab_exports_lcr_sweep_batch_and_correlated_log(qtbot, tmp_path):
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    lcr = OpenLCR(FakeLCRLink(CapacitorDut(100e-6, esr_ohm=0.25)))
    sweep = lcr.sweep([100, 1000, 10000], name="Cap sweep")
    batch_session = lcr.batch_session(BatchSpec(nominal=100e-6, unit="F", tol_pct=10.0), name="Cap batch")
    batch_session.record_manual(label="C1")
    batch = batch_session.result()

    group_id = "corr-group-1"
    log_csv = cfg.logs_dir / "corr.csv"
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    log_csv.write_text("row,time,elapsed_s,openlcr:primary\n1,2026-12-13T20:00:00,0.0,0.0001\n", encoding="utf-8")
    log_csv.with_suffix(".json").write_text(json.dumps({"name": "Corr log", "rows": 1}), encoding="utf-8")
    log_csv.with_suffix(".events.jsonl").write_text(
        json.dumps({"kind": "bookmark", "row": 1, "reading": "openlcr:primary",
                    "value": 0.0001, "label": "triggered"}) + "\n",
        encoding="utf-8",
    )
    group = {"id": group_id, "started": "2026-12-13T20:00:00",
             "instruments": ["openlcr", "hantek"], "log": str(log_csv)}
    cap_rec = lib.save_capture(make_capture(), name="Trig cap", settings={}, group=group)
    sweep_rec = lib.save_lcr_sweep(sweep, group=group)
    batch_rec = lib.save_lcr_batch(batch, group=group)

    tab = ReportTab(lib, cfg, lambda: None)
    qtbot.addWidget(tab)
    tab.refresh()
    tab.lister.wait()

    assert not tab.lcr_box.isHidden()
    assert tab.lcr_list.count() == 2

    # Add whole group ticks capture AND grouped LCR sweep & batch!
    tab.capture_list.setCurrentRow(0)
    tab.group_button.click()
    assert [r.npz for r in tab._checked()] == [cap_rec.npz]
    assert {r.path for r in tab._checked_lcr()} == {sweep_rec.path, batch_rec.path}
    assert "correlated log" in tab.summary_label.text()

    tab.name_edit.setText("phase2 combined")
    tab.export_button.click()
    qtbot.waitUntil(lambda: not tab._tasks, timeout=20000)
    assert tab._folder is not None and (tab._folder / "phase2 combined.xlsx").is_file()
    assert (tab._folder / "corr.csv").is_file()


# ---- BenchView scalar meter skipping ---------------------------------------------------------------

def test_bench_view_skips_scalar_openlcr_gracefully_during_capture_all(qtbot, tmp_path):
    from metrideck.desk.capture_tab import CaptureTab

    lib = Library(tmp_path / "caps")
    hantek = HantekStub()
    tab = CaptureTab(hantek, lib, lambda _w: None, lambda _w: None)
    qtbot.addWidget(tab)

    lcr_cfg = InstrumentConfig("openlcr", "openlcr", "COM7")
    lcr_worker = OpenLcrWorker(lcr_cfg, connect_fn=lambda: OpenLCR(FakeLCRLink())).start()
    lcr_panel = OpenLcrPanel(lcr_cfg, lib, lcr_worker)
    qtbot.addWidget(lcr_panel)
    try:
        bench = BenchView(lib, {HANTEK.id: tab}, meter_panels={lcr_cfg.id: lcr_panel})
        qtbot.addWidget(bench)
        bench.set_instruments([HANTEK, lcr_cfg])
        assert lcr_cfg.id in bench.lanes
        assert "Scalar" in bench.lanes[lcr_cfg.id].settings_label.text()
        lcr_panel.refresh_button.click()
        until(qtbot, lambda: lcr_panel._last_reading is not None, timeout=5000)
        bench.refresh()
        assert "Hz" in bench.lanes[lcr_cfg.id].settings_label.text()

        bench.capture_button.click()
        qtbot.waitUntil(lambda: bench.manifest is not None, timeout=15000)
        assert HANTEK.id in bench.manifest["captured"]
        assert lcr_cfg.id in bench.manifest["skipped"]
        assert "scalar" in bench.manifest["skipped"][lcr_cfg.id].lower()
    finally:
        lcr_worker.shutdown(5.0)
        lcr_panel.shutdown()
        tab.shutdown()


def test_watch_deck_prunes_stale_custom_tiles_on_startup(qtbot):
    from metrideck.desk.meter_deck import MeterWatchDeck

    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    deck.load_state({
        "preset": "custom",
        "columns": 2,
        "collapsed": False,
        "tiles": [
            {"instrument": "fluke123", "reading": "A.main"},
            {"instrument": "removed_meter", "reading": "R1"},
        ],
    })
    deck.set_instruments([InstrumentConfig("fluke123", "fluke123", "COM8")])
    assert [(t.instrument, t.reading) for t in deck.tiles()] == [("fluke123", "A.main")]


def test_openlcr_panel_refuses_bias_with_0_6v_before_sweep(qtbot, tmp_path):
    lib = Library(tmp_path / "caps")
    cfg = InstrumentConfig("openlcr", "openlcr", "COM7")
    worker = OpenLcrWorker(cfg, connect_fn=lambda: OpenLCR(FakeLCRLink())).start()
    panel = OpenLcrPanel(cfg, lib, worker)
    qtbot.addWidget(panel)
    try:
        from PySide6.QtCore import QSignalBlocker
        with QSignalBlocker(panel.level_combo), QSignalBlocker(panel.bias_combo):
            panel.level_combo.setCurrentText("0.6")
            panel.bias_combo.setCurrentText("ON")
        heard: list[str] = []
        panel.message.connect(heard.append)
        panel.run_sweep_button.click()
        assert panel.last_failure is not None and "0.6" in panel.last_failure
        assert heard and "0.6" in heard[-1]
    finally:
        worker.shutdown(5.0)
        panel.shutdown()


def test_meters_tab_hides_waveform_view_by_default_and_has_resizable_unclipped_deck(qtbot, tmp_path):
    from metrideck.desk.meters_page import MetersPage
    from .test_fluke_panel import StubFlukeWorker

    cfg_path = tmp_path / "metrideck.json"
    cfg = DeskConfig(path=cfg_path, captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    fluke_cfg = InstrumentConfig("fluke123", "fluke123", "COM8")
    f199_cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")
    lcr_cfg = InstrumentConfig("openlcr", "openlcr", "COM7")

    workers: list[StubFlukeWorker] = []

    def make_fluke(c: InstrumentConfig):
        w = StubFlukeWorker(c.id)
        workers.append(w)
        return w

    page = MetersPage(
        lib,
        cfg,
        make_fluke,
        lambda c: OpenLcrWorker(c, connect_fn=lambda: OpenLCR(FakeLCRLink())).start(),
        logs_dir=cfg.logs_dir,
    )
    qtbot.addWidget(page)
    try:
        page.set_instruments([fluke_cfg, f199_cfg, lcr_cfg])
        page.resize(1280, 820)
        page.show()
        qtbot.waitUntil(lambda: page.deck.height() >= 160, timeout=3000)

        # Tiles fit cleanly with no vertical cut-off and splitter can be resized vertically.
        tile = page.deck.tile_widgets()[0]
        assert page.deck.height() >= tile.minimumHeight() + page.deck.toolbar_height()
        page.splitter.setSizes([280, 520])
        page._on_splitter_moved(280, 1)
        assert page.deck.saved_height() == 280
        assert DeskConfig.load(cfg_path).meter_deck["height"] == 280

        # Collapse still shrinks tightly to toolbar height, and expand restores saved height.
        page.deck.set_collapsed(True)
        qtbot.waitUntil(lambda: page.deck.height() <= page.deck.toolbar_height() + 8, timeout=3000)
        page.deck.set_collapsed(False)
        qtbot.waitUntil(lambda: page.deck.height() >= 250, timeout=3000)

        # FlukePanel starts in Meter mode (WaveformView hidden by default) and toggles cleanly.
        fluke_panel = page.panels["fluke123"]
        assert not fluke_panel.is_waveform_visible()
        assert fluke_panel.view.isHidden()
        assert not fluke_panel.meter_view.isHidden()

        fluke_panel.waveform_view_button.click()
        assert fluke_panel.is_waveform_visible()
        assert not fluke_panel.view.isHidden()
        assert fluke_panel.meter_view.isHidden()

        fluke_panel.waveform_view_button.click()
        assert not fluke_panel.is_waveform_visible()
        assert fluke_panel.view.isHidden()
        assert not fluke_panel.meter_view.isHidden()
    finally:
        page.shutdown()


def test_watch_deck_multi_row_adjustable_row_heights_and_reset_stats(qtbot, tmp_path):
    from metrideck.desk.meter_deck import DEFAULT_ROW_HEIGHT, MeterWatchDeck

    cfg_path = tmp_path / "metrideck.json"
    cfg = DeskConfig(path=cfg_path)
    meters = [
        InstrumentConfig("fluke123", "fluke123", "COM8"),
        InstrumentConfig("fluke199c", "fluke199c", "COM6"),
        InstrumentConfig("openlcr", "openlcr", "COM7"),
    ]
    deck = MeterWatchDeck(meters)
    qtbot.addWidget(deck)
    deck.resize(1200, 500)
    deck.show()

    # 3 meters with 2 per row -> 2 rows; 1 per row -> 3 rows
    deck.set_columns(2)
    assert deck.row_count() == 2
    deck.set_columns(1)
    assert deck.row_count() == 3
    deck.set_columns(2)
    assert deck.row_count() == 2

    # Independent per-row heights: Row 0 = 230 px, Row 1 = 128 px
    deck.set_row_height(0, 230)
    deck.set_row_height(1, 128)
    tiles = deck.tile_widgets()
    assert tiles[0].height() == 230
    assert tiles[1].height() == 230
    assert tiles[2].height() == 128

    # Dragging row 1's bottom grip adjusts row 1 independently without touching row 0
    tiles[2].row_resize_delta.emit(tiles[2].config, 32)
    tiles[2].row_resize_finished.emit()
    assert deck.row_height(0) == 230
    assert deck.row_height(1) == 160

    # Persist and reload per-row heights through DeskConfig
    cfg.meter_deck = deck.export_state()
    cfg.save()
    restored = MeterWatchDeck(meters)
    qtbot.addWidget(restored)
    restored.load_state(DeskConfig.load(cfg_path).meter_deck)
    assert restored.columns() == 2
    assert restored.row_height(0) == 230
    assert restored.row_height(1) == 160

    # Double-click grip reset restores default height for that row only
    tiles[0].row_resize_reset.emit(tiles[0].config)
    assert deck.row_height(0) == DEFAULT_ROW_HEIGHT
    assert deck.row_height(1) == 160

    # Per-tile reset button clears ONLY that tile; Reset stats button clears ALL tiles
    deck.update_fluke_readings("fluke123", {"A.main": 3.3})
    deck.update_fluke_readings("fluke123", {"A.main": 5.0})
    deck.update_fluke_readings("fluke199c", {"R1": 1.2})
    deck.update_fluke_readings("fluke199c", {"R1": 2.4})
    assert tiles[0].sparkline.min_val == pytest.approx(3.3)
    assert tiles[0].sparkline.max_val == pytest.approx(5.0)
    assert tiles[1].sparkline.min_val == pytest.approx(1.2)

    tiles[0].reset_button.click()
    assert tiles[0].sparkline.min_val is None
    assert "min – · avg – · max –" in tiles[0].stats_label.text()
    assert tiles[1].sparkline.min_val == pytest.approx(1.2)

    deck.update_fluke_readings("fluke123", {"A.main": 4.2})
    deck.reset_stats_button.click()
    assert all(t.sparkline.min_val is None and t.sparkline.max_val is None for t in tiles)
    assert all("min – · avg – · max –" in t.stats_label.text() for t in tiles)


def test_hantek_watch_deck_tiles_live_all_and_saved_layouts(qtbot, tmp_path):
    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.desk.meters_page import MetersPage
    from .test_fluke_panel import StubFlukeWorker

    cfg_path = tmp_path / "metrideck.json"
    cfg = DeskConfig(path=cfg_path, captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    fluke_cfg = InstrumentConfig("fluke123", "fluke123", "COM8")
    lcr_cfg = InstrumentConfig("openlcr", "openlcr", "COM7")

    page = MetersPage(
        lib,
        cfg,
        lambda c: StubFlukeWorker(c.id),
        lambda c: OpenLcrWorker(c, connect_fn=lambda: OpenLCR(FakeLCRLink())).start(),
        logs_dir=cfg.logs_dir,
    )
    qtbot.addWidget(page)
    try:
        page.set_instruments([fluke_cfg, lcr_cfg])
        # ADR-001: Hantek never becomes a panel in MetersPage, yet its scalar measurements work as watch tiles
        assert HANTEK.id not in page.panels

        page.deck.set_preset("custom")
        for existing in list(page.deck.tiles()):
            page.deck.remove_tile(existing)
        for key in ("ch1.vrms", "ch1.vpp", "ch1.vavg", "ch1.duty", "ch1.freq"):
            page.deck.add_tile(MeterTileConfig(HANTEK.id, key))
        page.deck.add_tile(MeterTileConfig("fluke123", "A.main"))
        page.deck.set_columns(3)
        page.deck.set_row_height(0, 185)
        page.deck.set_row_height(1, 145)

        # Feed a real square-wave capture -> Hantek tiles compute Vrms, Vpp, Vavg, Duty, Freq
        t = np.arange(4000) / 1e6
        sq = np.where((t * 1000.0) % 1.0 < 0.25, 4.0, 0.0)
        cap = Capture({1: Trace(1, sq, 1e6, 2.0, 0.0)}, triggered=True)
        page.update_hantek_capture(cap, {":TIMebase:SCALe": "500e-6"})
        by_key = {tile.config.reading: tile for tile in page.deck.tile_widgets()}
        assert "2 V" in by_key["ch1.vrms"].value_label.text()
        assert "4 V" in by_key["ch1.vpp"].value_label.text()
        assert "1 V" in by_key["ch1.vavg"].value_label.text()
        assert "25 %" in by_key["ch1.duty"].value_label.text()
        assert "1 kHz" in by_key["ch1.freq"].value_label.text()

        # Clicking a Hantek tile requests switching to Waveforms -> Hantek (no duplicate panel in Meters)
        scope_clicks: list[bool] = []
        page.scope_selected.connect(lambda: scope_clicks.append(True))
        by_key["ch1.vrms"].activated.emit(HANTEK.id)
        assert scope_clicks == [True]

        # Live All toggles Hantek live polling on/off alongside meters when Hantek tiles are present
        scope_live_events: list[bool] = []
        page.scope_live_requested.connect(scope_live_events.append)
        page.start_live_all()
        assert scope_live_events == [True]
        page.stop_live_all()
        assert scope_live_events == [True, False]

        # Save named layout, switch away to Overview, then recall and verify exact restoration + persistence
        page.deck.save_layout("Power Rail Check")
        assert page.deck.saved_layout_names() == ["Power Rail Check"]
        assert page.deck.active_layout_name() == "Power Rail Check"

        page.deck.set_preset("overview")
        assert len(page.deck.tiles()) == 2
        assert page.deck.active_layout_name() is None

        assert page.deck.recall_layout("Power Rail Check") is True
        assert len(page.deck.tiles()) == 6
        assert page.deck.columns() == 3
        assert page.deck.row_height(0) == 185
        assert page.deck.row_height(1) == 145
        assert page.deck.active_layout_name() == "Power Rail Check"

        # Persists cleanly across DeskConfig reload and JSON export/import
        reloaded = DeskConfig.load(cfg_path)
        assert "Power Rail Check" in reloaded.meter_deck.get("saved_layouts", {})
        export_path = tmp_path / "rail_layout.json"
        page.deck.export_layout_file(export_path)
        assert page.deck.delete_layout("Power Rail Check") is True
        assert page.deck.saved_layout_names() == []
        imported_name = page.deck.import_layout_file(export_path)
        assert imported_name == "Power Rail Check"
        assert len(page.deck.tiles()) == 6
        assert page.deck.row_height(0) == 185
    finally:
        page.shutdown()


def test_fluke_and_openlcr_poll_readings_start_immediately_in_parallel(qtbot):
    """Live All fires initial reads immediately on each worker's own thread (no 1.0s/0.5s stagger)."""
    fluke_cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")
    lcr_cfg = InstrumentConfig("openlcr", "openlcr", "COM7")
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    fluke_worker = FlukeWorker(
        fluke_cfg,
        connect=lambda *a, **kw: meter,
    ).start()
    lcr_worker = OpenLcrWorker(lcr_cfg, connect_fn=lambda: OpenLCR(FakeLCRLink())).start()
    fluke_got: list[dict] = []
    lcr_got: list[object] = []
    fluke_worker.readings.connect(fluke_got.append)
    lcr_worker.reading_ready.connect(lcr_got.append)
    try:
        from PySide6.QtCore import Q_ARG, QMetaObject
        # Even with a long 10s interval, both emit their first reading immediately at t = 0 in parallel!
        QMetaObject.invokeMethod(fluke_worker, "poll_readings", Qt.QueuedConnection, Q_ARG(float, 10.0))
        lcr_worker.poll_readings(10.0)
        qtbot.waitUntil(lambda: bool(fluke_got) and bool(lcr_got), timeout=3000)
    finally:
        QMetaObject.invokeMethod(fluke_worker, "stop_polling", Qt.QueuedConnection)
        lcr_worker.stop_polling()
        fluke_worker.shutdown(5.0)
        lcr_worker.shutdown(5.0)
