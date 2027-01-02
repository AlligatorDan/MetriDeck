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

from PySide6.QtCore import Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QFileDialog  # noqa: E402

from metrideck.datalog.definition import LogDefinition, ReadingRef, TriggerRule  # noqa: E402
from metrideck.desk.bench_view import BenchView  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.fluke_panel import FlukePanel  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk import log_tab as log_tab_mod  # noqa: E402
from metrideck.desk.log_tab import LogTab  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.desk.openlcr_panel import OpenLcrPanel  # noqa: E402
from metrideck.desk.openlcr_worker import OpenLcrWorker  # noqa: E402
from metrideck.desk.report_tab import ReportTab  # noqa: E402
from metrideck.instruments.fluke import sim199c  # noqa: E402
from metrideck.instruments.fluke.codec import edit_setup  # noqa: E402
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
    worker = FlukeWorker(cfg, connect=lambda *a, **kw: meter, captures_dir=tmp_path / "caps").start()
    panel = FlukePanel(cfg, library, worker)
    qtbot.addWidget(panel)
    try:
        assert not panel.memory_box.isHidden()
        panel.list_memory_button.click()
        until(qtbot, lambda: len(panel._memory_registers) == 1, timeout=10000)
        assert panel.memory_combo.count() == 1
        assert panel.memory_combo.currentData() == 15
        # the scan's answer arrives before the worker says it is free, and the button follows the latter: on a
        # loaded runner a click in between lands on a disabled button (seen on GitHub's ubuntu runner)
        until(qtbot, panel.recall_capture_button.isEnabled, timeout=10000)

        saved: list = []
        panel.capture_saved.connect(saved.append)
        asked: list[str] = []
        before = port.setup

        def say_no(title: str, text: str) -> bool:
            asked.append(text)
            return False

        panel._confirm = say_no                    # it asks first, and No changes nothing
        panel.recall_capture_button.click()
        assert len(asked) == 1 and "replaced by register 15's" in asked[0] and "backup" in asked[0]
        qtbot.wait(200)
        assert not any(line.startswith("RS") for line in port.log) and port.setup == before

        panel._confirm = lambda title, text: True
        panel.recall_capture_button.click()
        until(qtbot, lambda: len(saved) == 1 and not panel.capture_in_progress(), timeout=15000)
        rec = saved[0]
        assert rec.settings.get("Fluke recalled register") == "15"
        assert rec.settings.get("Fluke capture") == "live, under setup register 15 as recalled"
        backup = Path(rec.settings["Fluke setup backup"])           # the setup it had, saved before RS
        assert backup.parent == tmp_path / "caps" / "setup-backups" / "fluke199c"
        assert bytes.fromhex(json.loads(backup.read_text(encoding="utf-8"))["raw_hex"]) == before
        assert "(setup 15)" in rec.name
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
        # A drag moves many times; the config is written once it rests, not per move (review finding 13)
        saves: list[int] = []
        real_save = page.config.save
        page.config.save = lambda *a, **kw: (saves.append(1), real_save(*a, **kw))[1]
        for top in (300, 295, 290, 285, 280):
            page.splitter.setSizes([top, 800 - top])
            page._on_splitter_moved(top, 1)
        assert page.deck.saved_height() == 280
        assert saves == []
        qtbot.waitUntil(lambda: len(saves) == 1, timeout=3000)
        assert DeskConfig.load(cfg_path).meter_deck["height"] == 280
        page.splitter.setSizes([270, 530])
        page._on_splitter_moved(270, 1)
        page.config.save = real_save
        page._save_splitter_height()            # what closing the page does with a drag not rested yet
        assert DeskConfig.load(cfg_path).meter_deck["height"] == 270
        assert len(saves) == 1
        page.splitter.setSizes([280, 520])
        page._on_splitter_moved(280, 1)
        page._save_splitter_height()
        assert DeskConfig.load(cfg_path).meter_deck["height"] == 280

        # Collapse still shrinks tightly to toolbar height, and expand restores saved height.
        page.deck.set_collapsed(True)
        qtbot.waitUntil(lambda: page.deck.height() <= page.deck.toolbar_height() + 8, timeout=3000)
        page.deck.set_collapsed(False)
        qtbot.waitUntil(lambda: page.deck.height() >= 250, timeout=3000)

        # FlukePanel starts in Meter mode (WaveformView hidden by default) and toggles button text cleanly.
        fluke_panel = page.panels["fluke123"]
        assert not fluke_panel.is_waveform_visible()
        assert fluke_panel.waveform_view_button.text() == "Waveform view"
        assert fluke_panel.view.isHidden()
        assert not fluke_panel.meter_view.isHidden()

        fluke_panel.waveform_view_button.click()
        assert fluke_panel.is_waveform_visible()
        assert fluke_panel.waveform_view_button.text() == "Meter view"
        assert not fluke_panel.view.isHidden()
        assert fluke_panel.meter_view.isHidden()

        fluke_panel.waveform_view_button.click()
        assert not fluke_panel.is_waveform_visible()
        assert fluke_panel.waveform_view_button.text() == "Waveform view"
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

        # Clicking a Hantek tile shows the Hantek's own view below the deck; it no longer jumps to Waveforms
        scope_clicks: list[bool] = []
        page.scope_selected.connect(lambda: scope_clicks.append(True))
        by_key["ch1.vrms"].activated.emit(HANTEK.id)
        assert scope_clicks == []
        assert page.current() == HANTEK.id
        assert page.stack.currentWidget() is page.hantek_panel
        assert HANTEK.id not in page.panels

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


NO_TRIGGER = "no waveform (test): the scope waits for a trigger"


def test_a_failed_hantek_poll_is_a_deck_notice_until_the_next_good_frame(qtbot, tmp_path):
    """The Meters tab says a failed poll for its Hantek tiles, named as the Hantek's; a good frame or the end of
    polling clears it, and a poll that ends after polling stopped says nothing."""
    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.desk.meters_page import MetersPage
    from .test_fluke_panel import StubFlukeWorker

    cfg = DeskConfig(path=tmp_path / "metrideck.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    page = MetersPage(
        Library(cfg.captures_dir),
        cfg,
        lambda c: StubFlukeWorker(c.id),
        lambda c: OpenLcrWorker(c, connect_fn=lambda: OpenLCR(FakeLCRLink())).start(),
        logs_dir=cfg.logs_dir,
    )
    qtbot.addWidget(page)
    try:
        page.set_instruments([])
        page.deck.set_preset("custom")
        page.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.vrms"))
        messages: list[str] = []
        page.message.connect(messages.append)
        said = f"Hantek DSO2D15: {NO_TRIGGER}"

        page.on_hantek_poll_failed(NO_TRIGGER)           # not polling: a late answer nobody asked for
        assert page.deck.notice_label.text() == "" and messages == []

        page.start_live_all()
        page.on_hantek_poll_failed(NO_TRIGGER)
        assert said in page.deck.notice_label.text()
        assert messages == [said]

        t = np.arange(4000) / 1e6
        sq = np.where((t * 1000.0) % 1.0 < 0.25, 4.0, 0.0)
        page.update_hantek_capture(Capture({1: Trace(1, sq, 1e6, 2.0, 0.0)}, triggered=True),
                                   {":TIMebase:SCALe": "500e-6"})
        assert page.deck.notice_label.text() == ""     # the scope answers again

        tile = page.deck.tile_widgets()[0]
        assert "LAST VALUE" not in tile.badge_label.text()
        page.on_hantek_poll_failed(NO_TRIGGER)
        assert said in page.deck.notice_label.text()
        assert tile.badge_label.text() == "LAST VALUE"
        page.stop_live_all()                             # leaving the tab, or Pause
        assert page.deck.notice_label.text() == ""
    finally:
        page.shutdown()


def test_hantek_tiles_say_why_a_deep_memory_gives_no_new_reading(qtbot, tmp_path, monkeypatch):
    """The worker reads nothing for the tiles at more than 40 k memory depth: they are marked as old with the
    depth, the deck's notice says what to do (once in the status bar), and the next frame ends both."""
    from PySide6.QtCore import Slot
    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.desk.window import MainWindow
    from .test_fluke_panel import StubFlukeWorker
    from .test_window import StubOpenLcrWorker, StubWorker

    class PollingWorker(StubWorker):
        meter_skipped = Signal(int)

        @Slot(bool)
        def set_meter_live(self, on):
            self.calls.append(("set_meter_live", on))

    reg_path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg_path))
    reg_path.write_text(json.dumps({"format": 1, "instruments": []}), encoding="utf-8")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    worker = PollingWorker()
    win = MainWindow(cfg, worker, make_fluke_worker=StubFlukeWorker, make_openlcr_worker=StubOpenLcrWorker)
    qtbot.addWidget(win)
    try:
        mp = win.meters_page
        mp.deck.set_preset("custom")
        mp.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.vrms"))
        win.tabs.setCurrentWidget(mp)
        tile = mp.deck.tile_widgets()[0]
        messages: list[str] = []
        mp.message.connect(messages.append)

        worker.meter_skipped.emit(400_000)               # nothing read yet: the reason alone
        assert tile.badge_label.text() == "400 k MEMORY"

        capture = Capture({1: Trace(1, np.ones(4000), 1e6, 2.0, 0.0)}, triggered=True)
        mp.update_hantek_capture(capture, {})
        assert mp.deck.notice_label.text() == "" and "MEMORY" not in tile.badge_label.text()

        worker.meter_skipped.emit(400_000)
        worker.meter_skipped.emit(400_000)
        assert tile.badge_label.text() == "LAST VALUE · 400 k MEMORY"
        assert "memory depth is 400 k points" in mp.deck.notice_label.text()
        assert len(messages) == 2                        # once before the frame, once after it
    finally:
        win.close()


def test_a_failed_hantek_poll_is_said_in_meters_not_taken_as_the_waveforms_read(qtbot, tmp_path, monkeypatch):
    """The window routes the scope worker's `meter_failed` to the Meters deck and the status bar, named as the
    Hantek's. A Waveforms settings read waiting for its answer keeps waiting: the failure is not the read's."""
    from PySide6.QtCore import Slot
    from metrideck.desk.capture_tab import READING
    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.desk.window import MainWindow
    from .test_fluke_panel import StubFlukeWorker
    from .test_window import StubOpenLcrWorker, StubWorker

    class PollingWorker(StubWorker):
        meter_failed = Signal(str)

        @Slot(bool)
        def set_meter_live(self, on):
            self.calls.append(("set_meter_live", on))

    reg_path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg_path))
    reg_path.write_text(json.dumps({"format": 1, "instruments": []}), encoding="utf-8")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    worker = PollingWorker()
    win = MainWindow(cfg, worker, make_fluke_worker=StubFlukeWorker, make_openlcr_worker=StubOpenLcrWorker)
    qtbot.addWidget(win)
    try:
        mp = win.meters_page
        mp.deck.set_preset("custom")
        mp.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.vrms"))
        win.tabs.setCurrentWidget(mp)                    # Live All starts, and with it the Hantek tiles' polling
        assert ("set_meter_live", True) in worker.calls
        win.capture_tab.begin_read()                     # e.g. the first settings read, still waiting

        worker.meter_failed.emit(NO_TRIGGER)
        said = f"Hantek DSO2D15: {NO_TRIGGER}"
        assert said in mp.deck.notice_label.text()
        assert win.statusBar().currentMessage() == said
        assert win.capture_tab.settings_state.text() == READING
    finally:
        win.close()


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


def test_meters_tab_auto_starts_live_polling_and_supports_pause_resume(qtbot, tmp_path, monkeypatch):
    """Entering Meters auto-starts Live All (green 'Live · Pause'); manual Pause ('Paused · Resume') persists
    across tab switches; leaving while live suspends polling and returning auto-resumes."""
    from metrideck.desk.window import MainWindow
    from .test_fluke_panel import StubFlukeWorker
    from .test_window import StubOpenLcrWorker, StubWorker

    reg_path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg_path))
    reg_path.write_text(json.dumps({
        "format": 1,
        "instruments": [
            {"id": "fluke123", "model": "fluke123", "port": "COM8"},
            {"id": "openlcr", "model": "openlcr", "port": "COM7"},
        ],
    }), encoding="utf-8")

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=StubFlukeWorker, make_openlcr_worker=StubOpenLcrWorker)
    qtbot.addWidget(win)
    try:
        mp = win.meters_page
        w123 = mp.panels["fluke123"].worker
        wlcr = mp.panels["openlcr"].worker

        # Starts on Waveforms: not polling yet
        assert win.tabs.currentWidget() is win.instruments_page
        assert not mp.is_live_all()
        assert mp.deck.live_state() == "idle"
        assert mp.deck.live_all_button.text() == "Live All"

        # Switching to Meters automatically starts Live All (green active style + 'Live · Pause')
        win.tabs.setCurrentWidget(mp)
        assert mp.is_live_all() is True
        assert mp.is_user_paused() is False
        assert mp.deck.live_state() == "live"
        assert mp.deck.live_all_button.text() == "Live · Pause"
        assert mp.deck.live_all_button.styleSheet() != ""
        assert any(c.startswith("poll_readings") for c in w123.calls)
        assert any(c.startswith("poll_readings") for c in wlcr.calls)

        # Leaving Meters while actively live suspends polling cleanly (frees bench for Waveforms/Log)
        win.tabs.setCurrentWidget(win.instruments_page)
        assert mp.is_live_all() is False
        assert mp.is_user_paused() is False
        assert "stop_polling" in w123.calls

        # Returning to Meters auto-resumes live polling
        win.tabs.setCurrentWidget(mp)
        assert mp.is_live_all() is True
        assert mp.deck.live_all_button.text() == "Live · Pause"

        # Clicking Pause stops polling, changes button to amber 'Paused · Resume', and stays paused across tab switch
        mp.deck.live_all_button.click()
        assert mp.is_live_all() is False
        assert mp.is_user_paused() is True
        assert mp.deck.live_state() == "paused"
        assert mp.deck.live_all_button.text() == "Paused · Resume"
        assert mp.deck.live_all_button.styleSheet() != ""

        win.tabs.setCurrentWidget(win.instruments_page)
        win.tabs.setCurrentWidget(mp)
        assert mp.is_live_all() is False
        assert mp.is_user_paused() is True
        assert mp.deck.live_all_button.text() == "Paused · Resume"

        # Clicking Resume restarts live polling immediately
        mp.deck.live_all_button.click()
        assert mp.is_live_all() is True
        assert mp.is_user_paused() is False
        assert mp.deck.live_all_button.text() == "Live · Pause"
    finally:
        win.close()


def test_sparkline_relative_vs_absolute_trend_mode_and_persistence(qtbot, tmp_path):
    """Deck-wide and per-tile Relative vs. Absolute trend modes scale properly and persist in DeskConfig/layouts."""
    from metrideck.desk.meter_deck import MeterTileConfig, MeterWatchDeck, SparklineWidget

    spark = SparklineWidget()
    qtbot.addWidget(spark)
    spark.resize(160, 40)
    spark.show()
    spark.set_unit("V")
    spark.push(4.98)
    spark.push(5.02)
    assert spark.scale_bounds() == pytest.approx((4.98, 5.02))

    spark.set_trend_mode("absolute")
    assert spark.scale_bounds() == pytest.approx((0.0, 5.02))
    spark.repaint()

    spark.push(-1.25)
    assert spark.scale_bounds() == pytest.approx((-1.25, 5.02))
    spark.repaint()

    # Percentage readings anchor at 0..100% in Absolute mode
    spark_pct = SparklineWidget(trend_mode="absolute")
    qtbot.addWidget(spark_pct)
    spark_pct.set_unit("%")
    spark_pct.push(24.0)
    spark_pct.push(26.0)
    assert spark_pct.scale_bounds() == pytest.approx((0.0, 100.0))

    # Deck-wide toggle + per-tile override + DeskConfig & saved layout persistence
    cfg_path = tmp_path / "metrideck.json"
    cfg = DeskConfig(path=cfg_path)
    meters = [InstrumentConfig("fluke123", "fluke123", "COM8"), InstrumentConfig("openlcr", "openlcr", "COM7")]
    deck = MeterWatchDeck(meters)
    qtbot.addWidget(deck)

    assert deck.trend_mode() == "relative"
    assert deck.trend_mode_button.text() == "Trend: Fit"
    assert all(w.trend_mode() == "relative" and w.trend_mode_button.text() == "Fit" for w in deck.tile_widgets())

    # Toggle whole deck to Absolute
    deck.trend_mode_button.click()
    assert deck.trend_mode() == "absolute"
    assert deck.trend_mode_button.text() == "Trend: Zero"
    assert all(w.trend_mode() == "absolute" and w.trend_mode_button.text() == "Zero" for w in deck.tile_widgets())

    # Override tile 0 back to Relative while preserving its sparkline samples
    t0 = deck.tile_widgets()[0]
    t0.update_reading(5.0, unit="V")
    t0.update_reading(5.1, unit="V")
    t0.trend_mode_button.click()
    assert t0.trend_mode() == "relative"
    assert t0.trend_mode_button.text() == "Fit"
    assert t0.sparkline.samples() == [5.0, 5.1]
    assert deck.tile_widgets()[1].trend_mode() == "absolute"

    deck.save_layout("Abs Mix")
    cfg.meter_deck = deck.export_state()
    cfg.save()

    restored = MeterWatchDeck(meters)
    qtbot.addWidget(restored)
    restored.load_state(DeskConfig.load(cfg_path).meter_deck)
    assert restored.trend_mode() == "absolute"
    assert restored.trend_mode_button.text() == "Trend: Zero"
    restored.recall_layout("Abs Mix")
    assert restored.tile_widgets()[0].trend_mode() == "relative"
    assert restored.tile_widgets()[1].trend_mode() == "absolute"


def test_tile_measurement_selector_scopemeter_auto_config_and_conflict_communication(qtbot, tmp_path):
    """Per-tile measurement selector works across Hantek/OpenLCR/Fluke, auto-configures Fluke 123 & 199C (taking
    the 199C out of AUTO by its manual setup register), says how to give it one when there is none, and clearly
    communicates impossible simultaneous reading combinations."""
    from metrideck.desk.meter_deck import MeterTileConfig, validate_deck_tiles
    from metrideck.desk.meters_page import MetersPage
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.setup_map_123 import decode_settings as decode_123
    from metrideck.instruments.fluke.setup_map_199c import decode_reading_slots_199c
    from metrideck.instruments.fluke.setup_map_199c import decode_settings as decode_199c
    from metrideck.instruments.fluke.sim123 import fake_link as fake_link_123

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    lib = Library(cfg.captures_dir)
    f123_cfg = InstrumentConfig("fluke123", "fluke123", "COM8")
    f199_cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")
    lcr_cfg = InstrumentConfig("openlcr", "openlcr", "COM7")

    link123 = fake_link_123()
    meter123 = FlukeScopeMeter(link123)
    link199 = sim199c.fake_link(mode="scope", auto_refuses_writes=True)   # AUTO on, refusing edits, as the meter
    meter199 = FlukeScopeMeter(link199)

    def make_fluke(inst_cfg: InstrumentConfig) -> FlukeWorker:
        m = meter123 if inst_cfg.id == "fluke123" else meter199
        return FlukeWorker(inst_cfg, captures_dir=cfg.captures_dir, connect=lambda *a, **kw: m).start()

    page = MetersPage(
        lib,
        cfg,
        make_fluke,
        lambda c: OpenLcrWorker(c, connect_fn=lambda: OpenLCR(FakeLCRLink())).start(),
        logs_dir=cfg.logs_dir,
    )
    qtbot.addWidget(page)
    try:
        page.set_instruments([f123_cfg, f199_cfg, lcr_cfg])
        page.show()

        # 1. Hantek & OpenLCR in-place tile measurement switch immediately replays cached values
        page.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.vrms"))
        t = np.arange(4000) / 1e6
        sq = np.where((t * 1000.0) % 1.0 < 0.25, 4.0, 0.0)
        cap = Capture({1: Trace(1, sq, 1e6, 2.0, 0.0)}, triggered=True)
        page.update_hantek_capture(cap, {":TIMebase:SCALe": "500e-6"})
        h_tile = next(w for w in page.deck.tile_widgets() if w.config.instrument == HANTEK.id)
        assert "2 V" in h_tile.value_label.text()

        # Switch Hantek tile from ch1.vrms -> ch1.duty in place
        page.deck.update_tile(h_tile.config, reading="ch1.duty", measurement=None)
        h_tile_after = next(w for w in page.deck.tile_widgets() if w.config.instrument == HANTEK.id)
        assert h_tile_after.config.reading == "ch1.duty"
        assert "25 %" in h_tile_after.value_label.text()

        # 2. Fluke 123: selecting 'Hz' on tile auto-configures the real FlukeWorker & simulated Fluke 123
        f123_tile = next(w for w in page.deck.tile_widgets() if w.config.instrument == "fluke123")
        page.deck.update_tile(f123_tile.config, reading="A.main", measurement="Hz")
        # The meters' state is read from the simulators' stored setups, never by a query from this thread:
        # each link belongs to its worker's thread, and a second caller on it collides with the worker's job.
        until(qtbot, lambda: decode_123(link123._port.setup).get("A reading") == "Hz", timeout=10000)
        f123_after = next(w for w in page.deck.tile_widgets() if w.config.instrument == "fluke123")
        assert "Hz" in f123_after.reading_button.text()

        # 3. Fluke 123 conflict: adding a second tile on CH A asking for 'V DC' flags conflict clearly
        page.deck.add_tile(MeterTileConfig("fluke123", "A.main", measurement="V DC"))
        assert page.deck.has_conflict_for("fluke123") is True
        assert not page.deck.notice_frame.isHidden()
        assert "Channel A can only measure one function at a time" in page.deck.notice_label.text()
        assert "Channel B" in page.deck.notice_label.text()

        # Resolving by moving second tile to CH B clears the conflict AND configures B reading = V DC
        second_123 = [t for t in page.deck.tiles() if t.instrument == "fluke123"][1]
        page.deck.update_tile(second_123, reading="B.main", measurement="V DC")
        assert page.deck.has_conflict_for("fluke123") is False
        until(qtbot, lambda: decode_123(link123._port.setup).get("B reading") == "V DC"
              and decode_123(link123._port.setup).get("B") == "on", timeout=10000)

        # 4. Fluke 199C in AUTO with no setup stored to leave it by: the deck banner says how to store one
        link199._port.setup = edit_setup(link199._port.setup, {20: b"\x00\x00"})     # input B off, AUTO still on
        before = link199._port.setup
        f199_tile = next(w for w in page.deck.tile_widgets() if w.config.instrument == "fluke199c")
        page.deck.update_tile(f199_tile.config, reading="R2", measurement="B · Hz")
        until(qtbot, lambda: "would not recall setup register 15" in page.deck.notice_label.text(), timeout=10000)
        assert "store that setup in register 15" in page.deck.notice_label.text()
        assert not page.deck.notice_frame.isHidden()
        assert link199._port.setup == before

        # 5. With a MANUAL setup in register 15, the desk leaves AUTO by itself: it recalls the register, then
        # sets node 52 and turns input B on in the setup AUTO had, with AUTO off
        link199._port.stored[15] = edit_setup(before, {115: b"\x00"})
        mark = len(link199._port.log)
        f199_cur = next(t for t in page.deck.tiles() if t.instrument == "fluke199c")
        page.deck.update_tile(f199_cur, reading="R2", measurement="B · V AC")
        until(qtbot, lambda: decode_reading_slots_199c(link199._port.setup)["R2"] == ("B", "V AC"), timeout=10000)
        assert decode_199c(link199._port.setup).get("B") == "on"
        assert "RS 15" in link199._port.log[mark:]
        until(qtbot, lambda: page.deck.notice_frame.isHidden(), timeout=5000)

        # 6. Fluke 199C >2 simultaneous measurements conflict is validated clearly, as that alone: moving a
        # tile between R1 and R2 cannot fix it, so the slot clash it also causes is not reported
        msgs, bad = validate_deck_tiles(
            [
                MeterTileConfig("fluke199c", "R1", measurement="A · V rms"),
                MeterTileConfig("fluke199c", "R2", measurement="A · Hz"),
                MeterTileConfig("fluke199c", "R2", measurement="B · V AC"),
            ],
            {"fluke199c": f199_cfg},
        )
        assert bad == {0, 1, 2}
        assert len(msgs) == 1
        assert "at most 2 different readings at once (Display R1 and R2)" in msgs[0]
        assert "ask for 3: A · V rms, A · Hz, B · V AC" in msgs[0]
        # Two readings sharing one slot is a slot clash, and says which slot to move one to
        msgs, bad = validate_deck_tiles(
            [
                MeterTileConfig("fluke199c", "R2", measurement="A · Hz"),
                MeterTileConfig("fluke199c", "R2", measurement="B · V AC"),
            ],
            {"fluke199c": f199_cfg},
        )
        assert bad == {0, 1}
        assert msgs and "Display R2 can only show one measurement" in msgs[0]
        assert "Display R1" in msgs[0]
    finally:
        page.shutdown()


# ---- Meters tab follow-ups: 123 units, Hantek view, OpenLCR squash, Hide Tiles --------------------------

def _meters_page_with(qtbot, tmp_path, make_fluke):
    from metrideck.desk.meters_page import MetersPage

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    page = MetersPage(
        Library(cfg.captures_dir),
        cfg,
        make_fluke,
        lambda c: OpenLcrWorker(c, connect_fn=lambda: OpenLCR(FakeLCRLink())).start(),
        logs_dir=cfg.logs_dir,
    )
    qtbot.addWidget(page)
    return page, cfg


def test_fluke123_live_poll_reads_its_setup_so_tiles_and_cards_show_units(qtbot, tmp_path, monkeypatch):
    """A 123's `QM` readings are bare numbers; their unit is the function its setup names. Live polling (the
    Meters tab starts it on entry, with no Refresh ever pressed) reads that setup on its first tick, so every
    tile and channel card shows its unit and active function from the first value - and re-reads it while
    polling, so a function changed on the meter's own keys changes the unit too."""
    from metrideck.desk import fluke_worker as fluke_worker_mod
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.sim123 import fake_link as fake_link_123

    monkeypatch.setattr(fluke_worker_mod, "POLL_SETTINGS_REFRESH_S", 0.3)
    link = fake_link_123()                 # sim: A and B on, both reading "V AC" (0.361 V and 2.452 V)
    meter = FlukeScopeMeter(link)
    page, cfg = _meters_page_with(
        qtbot, tmp_path,
        lambda c: FlukeWorker(c, captures_dir=tmp_path / "caps", connect=lambda *a, **kw: meter).start(),
    )
    try:
        page.set_instruments([InstrumentConfig("fluke123", "fluke123", "COM8")])
        page.deck.set_preset("all_channels")
        page.show()
        page.on_tab_entered()

        def tile(reading: str):
            return next(w for w in page.deck.tile_widgets() if w.config.reading == reading)

        until(qtbot, lambda: tile("A.main").value_label.text() == "361 mV"
              and tile("B.main").value_label.text() == "2.452 V", timeout=10000)
        assert "V AC" in tile("A.main").reading_button.text()
        assert "361 mV" in tile("A.main").stats_label.text()
        card = page.panels["fluke123"]._meter_cards["A"]
        assert card["value"].text() == "0.361 V"
        assert "not read yet" not in page.panels["fluke123"].identity_label.text()
        assert card["header"].text() == "Channel A · V AC"

        # The function changes on the meter itself (node 12: V AC -> Hz): the next setup read moves the unit
        link._port.setup = edit_setup(link._port.setup, {12: bytes.fromhex("0b0a01020101")})
        until(qtbot, lambda: tile("A.main").value_label.text() == "361 mHz", timeout=10000)
        assert "Hz" in tile("A.main").reading_button.text()
        assert tile("B.main").value_label.text() == "2.452 V"
    finally:
        page.shutdown()


def test_a_fluke_workers_results_reach_the_page_on_the_gui_thread(qtbot, tmp_path):
    """The page's Fluke handlers touch the deck's widgets (a refused reading change rebuilds tiles), so they
    must run on the GUI thread. A lambda connected to the worker's signals ran them on the worker's own
    thread, and rebuilding tiles there crashed the desk."""
    import threading

    from metrideck.instruments.fluke.sim123 import fake_link as fake_link_123

    gui = threading.get_ident()
    meter = FlukeScopeMeter(fake_link_123())
    page, _cfg = _meters_page_with(
        qtbot, tmp_path,
        lambda c: FlukeWorker(c, captures_dir=tmp_path / "caps", connect=lambda *a, **kw: meter).start(),
    )
    ran_on: dict[str, set[bool]] = {}
    for name in ("_on_fluke_readings", "_on_fluke_settings", "_on_fluke_reading_config_failed"):
        real = getattr(page, name)

        def spy(*args, _real=real, _name=name):
            ran_on.setdefault(_name, set()).add(threading.get_ident() == gui)
            return _real(*args)

        setattr(page, name, spy)
    try:
        page.set_instruments([InstrumentConfig("fluke123", "fluke123", "COM8")])
        page.show()
        page.on_tab_entered()
        until(qtbot, lambda: "_on_fluke_readings" in ran_on and "_on_fluke_settings" in ran_on, timeout=10000)
        page._invoke_configure_reading(page.panels["fluke123"], "A", "no such reading", "A")  # refused
        until(qtbot, lambda: "_on_fluke_reading_config_failed" in ran_on, timeout=10000)
        assert ran_on == {name: {True} for name in ran_on}, ran_on
    finally:
        page.shutdown()


def test_hantek_tile_shows_its_meter_and_waveform_view_in_the_meters_workbench(qtbot, tmp_path):
    """Selecting a Hantek tile opens the Hantek's own Meter view below the deck (every measurement of each
    channel, the clicked one large), with a Waveform view / Meter view toggle like a ScopeMeter's; it does not
    jump to Waveforms. "Open in Waveforms" still does, and the view follows the Hantek tiles."""
    from metrideck.desk.meter_deck import MeterTileConfig
    from .test_fluke_panel import StubFlukeWorker

    page, _cfg = _meters_page_with(qtbot, tmp_path, lambda c: StubFlukeWorker(c.id))
    try:
        page.set_instruments([InstrumentConfig("fluke123", "fluke123", "COM8")])
        page.deck.set_preset("custom")
        page.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.vrms"))
        page.deck.add_tile(MeterTileConfig(HANTEK.id, "ch1.duty"))
        page.show()
        assert HANTEK.id in page._meter_buttons            # the Hantek gets a pill beside the meters
        assert page.current() == "fluke123"

        t = np.arange(4000) / 1e6
        sq = np.where((t * 1000.0) % 1.0 < 0.25, 4.0, 0.0)
        page.update_hantek_capture(Capture({1: Trace(1, sq, 1e6, 2.0, 0.0)}, triggered=True),
                                   {":TIMebase:SCALe": "500e-6"})

        jumps: list[bool] = []
        page.scope_selected.connect(lambda: jumps.append(True))
        duty_tile = next(w for w in page.deck.tile_widgets() if w.config.reading == "ch1.duty")
        qtbot.mouseClick(duty_tile, Qt.LeftButton)
        assert jumps == []
        assert page.current() == HANTEK.id
        panel = page.hantek_panel
        assert page.stack.currentWidget() is panel
        assert page._meter_buttons[HANTEK.id].isChecked()

        ch1, ch2 = panel.cards[1], panel.cards[2]
        assert ch1.header.text() == "CH1 · Duty"
        assert ch1.value.text() == "25 %"
        assert ch1.cells["vrms"].text() == "2 V"
        assert ch1.cells["vpp"].text() == "4 V"
        assert ch1.cells["freq"].text() == "1 kHz"
        assert ch1.badge.text() == "2 V/div"
        assert ch2.badge.text() == "OFF" and ch2.value.text() == "–"
        assert "500 µs/div" in panel.info_label.text()

        # Meter view <-> Waveform view, the button naming the view it switches to
        assert panel.waveform_view_button.text() == "Waveform view"
        assert page.visible_plot() is None
        panel.waveform_view_button.click()
        assert panel.waveform_view_button.text() == "Meter view"
        assert panel.view.isVisible() and not panel.meter_view.isVisible()
        assert page.visible_plot() is panel.view
        assert 1 in panel.view._traces
        panel.waveform_view_button.click()
        assert panel.waveform_view_button.text() == "Waveform view"
        assert panel.meter_view.isVisible() and not panel.view.isVisible()

        # The scope's own controls stay in Waveforms: one button goes there
        panel.open_button.click()
        assert jumps == [True]

        # No Hantek tiles left: its pill goes and the workbench returns to the first meter
        for tile_cfg in [t for t in page.deck.tiles() if t.instrument == HANTEK.id]:
            page.deck.remove_tile(tile_cfg)
        assert HANTEK.id not in page._meter_buttons
        assert page.current() == "fluke123"
    finally:
        page.shutdown()


def test_openlcr_columns_scroll_instead_of_squashing_when_the_workbench_is_short(qtbot, tmp_path):
    """The Meters workbench can be dragged short; the OpenLCR panel's Live Readout and Meter Settings keep
    their full height inside a scrolling column rather than being compressed into overlapping rows."""
    from PySide6.QtWidgets import QGroupBox, QWidget

    cfg = InstrumentConfig("openlcr", "openlcr", "COM7")
    worker = OpenLcrWorker(cfg, connect_fn=lambda: OpenLCR(FakeLCRLink())).start()
    host = QWidget()
    qtbot.addWidget(host)
    panel = OpenLcrPanel(cfg, Library(tmp_path / "caps"), worker, parent=host)
    try:
        host.resize(1200, 200)
        panel.setGeometry(0, 0, 1200, 200)     # shorter than the controls column needs (as the splitter allows)
        host.show()
        qtbot.waitExposed(host)
        groups = {g.title(): g for g in panel.findChildren(QGroupBox)}
        for title in ("Live Readout", "Meter Settings"):
            group = groups[title]
            assert group.height() >= group.minimumSizeHint().height(), title
        assert panel.controls_scroll.verticalScrollBar().maximum() > 0
        for combo in (panel.freq_combo, panel.bias_combo):
            assert combo.height() >= combo.minimumSizeHint().height()
    finally:
        worker.shutdown(5.0)
        panel.shutdown()


def test_deck_collapse_button_says_hide_and_show_tiles(qtbot):
    from metrideck.desk.meter_deck import MeterWatchDeck

    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    assert deck.collapse_button.text() == "Hide Tiles"
    deck.collapse_button.click()
    assert deck.collapse_button.text() == "Show Tiles"
    deck.collapse_button.click()
    assert deck.collapse_button.text() == "Hide Tiles"


# ---- Light theme, short Fluke readout, 199C readings the meter is not showing ----------------------------

def test_light_theme_is_light_even_when_the_os_is_dark(qtbot, monkeypatch):
    """Fusion's standard palette follows the OS colour scheme, so on a dark Windows desktop "light" used to
    come out dark. Switching themes sets the scheme itself and an explicit palette, both ways."""
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication

    from PySide6.QtGui import QColor

    from metrideck.service.theme import apply_dark, apply_light

    app = QApplication.instance()
    before = app.palette()

    class DarkDesktopStyle:
        """What Fusion reports as its standard palette on a dark Windows desktop (offscreen Qt has no OS
        colour scheme to follow): #323232 windows, #242424 fields, #f0f0f0 text."""
        @staticmethod
        def standardPalette() -> QPalette:
            p = QPalette(QColor("#323232"))
            for role, colour in ((QPalette.Base, "#242424"), (QPalette.Text, "#f0f0f0"),
                                 (QPalette.WindowText, "#f0f0f0"), (QPalette.ButtonText, "#f0f0f0")):
                p.setColor(role, QColor(colour))
            return p

    monkeypatch.setattr(QApplication, "style", staticmethod(lambda: DarkDesktopStyle()))
    try:
        apply_dark(app)
        dark = app.palette()
        assert dark.color(QPalette.Window).lightness() < 80
        assert dark.color(QPalette.WindowText).lightness() > 200

        apply_light(app)
        light = app.palette()
        assert light.color(QPalette.Window).name() == "#efefef"
        assert light.color(QPalette.Base).name() == "#ffffff"
        assert light.color(QPalette.Text).name() == "#000000"
        assert light.color(QPalette.Mid).lightness() > 150      # bevels and frames too, not just the window
        assert light.color(QPalette.Disabled, QPalette.Text).lightness() > light.color(QPalette.Text).lightness()

        apply_dark(app)
        assert app.palette().color(QPalette.Window).name() == dark.color(QPalette.Window).name()
        assert app.palette().color(QPalette.Base).lightness() < 60
    finally:
        app.setPalette(before)


def test_fluke123_meter_readout_scrolls_instead_of_squashing_when_the_workbench_is_short(qtbot, tmp_path):
    """The Meters workbench can be dragged short; the 123's channel cards keep their full height (the large
    value is never clipped) inside a scrolling readout rather than being compressed."""
    from PySide6.QtWidgets import QWidget

    from metrideck.instruments.fluke.sim123 import fake_link as fake_link_123

    meter = FlukeScopeMeter(fake_link_123())
    cfg = InstrumentConfig("fluke123", "fluke123", "COM8")
    worker = FlukeWorker(cfg, captures_dir=tmp_path, connect=lambda *a, **kw: meter).start()
    host = QWidget()
    qtbot.addWidget(host)
    panel = FlukePanel(cfg, Library(tmp_path / "caps"), worker, parent=host, show_waveform=False)
    try:
        host.resize(1280, 300)
        panel.setGeometry(0, 0, 1280, 300)      # shorter than the readout needs (as the splitter allows)
        host.show()
        qtbot.waitExposed(host)
        assert panel.meter_view.isVisible()
        assert panel.meter_view.verticalScrollBar().maximum() > 0
        for key, parts in panel._meter_cards.items():
            for part in ("frame", "value"):
                widget = parts[part]
                assert widget.height() >= widget.minimumSizeHint().height(), (key, part)
        # Hidden while the waveform view is up, as before
        panel.set_waveform_visible(True)
        assert panel.meter_view.isHidden()
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_plan_slots_199c_shares_readings_keeps_what_the_meter_shows_and_refuses_a_third():
    from metrideck.desk.meter_deck import MeterTileConfig as Tile, plan_slots_199c

    one = {"R1": ("A", "V rms"), "R2": None}
    both = {"R1": ("A", "V rms"), "R2": ("B", "Hz")}
    # A new reading goes to the display no "as configured" tile is watching
    assert plan_slots_199c([Tile("f", "R1"), Tile("f", "R1", measurement="B · Hz")], "f", one) == {"B · Hz": "R2"}
    # A tile that asks for a reading takes over the display it was showing
    assert plan_slots_199c([Tile("f", "R1", measurement="A · V AC")], "f", one) == {"A · V AC": "R1"}
    # A reading the meter already shows is used where it is: no write, and tiles asking for it share it
    assert plan_slots_199c(
        [Tile("f", "R1", measurement="A · V rms"), Tile("f", "R2", measurement="A · V rms")], "f", both
    ) == {"A · V rms": "R1"}
    assert plan_slots_199c([Tile("f", "R1", measurement="B · Hz")], "f", both) == {"B · Hz": "R2"}
    # Changing one of two readings rewrites only that reading's display
    assert plan_slots_199c(
        [Tile("f", "R1", measurement="A · V AC"), Tile("f", "R2", measurement="B · Hz")], "f", both
    ) == {"A · V AC": "R1", "B · Hz": "R2"}
    # Other meters' tiles do not count; a third reading is more than the meter can show at once
    assert plan_slots_199c([Tile("g", "R1", measurement="A · V AC")], "f", both) == {}
    assert plan_slots_199c(
        [
            Tile("f", "R1", measurement="A · V rms"),
            Tile("f", "R2", measurement="B · Hz"),
            Tile("f", "R1", measurement="A · V AC"),
        ],
        "f",
        both,
    ) is None


def test_fluke199c_tiles_pick_readings_the_meter_is_not_showing_and_too_many_is_explained(qtbot, tmp_path):
    """A 199C tile names the reading it wants (either input, any kind), not a display slot: picking one the
    meter is not showing sets the meter up, with R1/R2 chosen for it. A third different reading is more than
    the meter shows at once, so the deck says so and leaves the meter alone until a tile goes."""
    from PySide6.QtWidgets import QMenu

    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.setup_map_199c import decode_reading_slots_199c

    link199 = sim199c.fake_link(mode="scope", auto_refuses_writes=True)   # AUTO on, and no register to leave it by
    meter199 = FlukeScopeMeter(link199)
    f199_cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")

    def slots() -> dict:
        return decode_reading_slots_199c(link199._port.setup)

    def make_fluke(inst_cfg: InstrumentConfig) -> FlukeWorker:
        return FlukeWorker(inst_cfg, captures_dir=tmp_path / "caps", connect=lambda *a, **kw: meter199).start()

    def actions(menu: QMenu) -> dict:
        return {a.text(): a for a in menu.actions()}

    def submenu(menu: QMenu, title: str) -> QMenu:
        # Found through Qt's children, never through a QAction: PySide can hand the wrapper it returns for
        # an action's submenu ownership of a menu Qt also frees, and the second free corrupts the heap.
        live = menu.actions()
        return next(
            m for m in menu.findChildren(QMenu, options=Qt.FindDirectChildrenOnly)
            if m.menuAction() in live and m.title().startswith(title)
        )

    page, _cfg = _meters_page_with(qtbot, tmp_path, make_fluke)
    try:
        page.set_instruments([f199_cfg])
        page.show()
        assert slots() == {"R1": ("A", "V rms"), "R2": ("A", "Hz")}
        deck = page.deck
        tile = next(t for t in deck.tiles() if t.instrument == "fluke199c")

        # The tile menu lists every reading on both inputs, not "Display R1 — Input A" slot menus
        menu = QMenu()
        deck._build_tile_reading_menu(tile, menu)
        top = actions(menu)
        assert {"Input A", "Input B", "Display R1 (as configured on meter)"} <= set(top)
        assert not any("—" in text for text in top)
        kinds_b = [a.text() for a in submenu(menu, "Input B").actions()]
        assert kinds_b == ["V rms", "V AC", "V AC PWM", "V peak-to-peak", "Hz"]

        # Picking B · Hz, which neither display shows, cannot leave AUTO while register 15 is empty (the meter
        # refuses to recall it, which changes nothing), and says so
        next(a for a in submenu(menu, "Input B").actions() if a.text() == "Hz").trigger()
        until(qtbot, lambda: "would not recall setup register 15" in deck.notice_label.text(), timeout=10000)
        assert slots() == {"R1": ("A", "V rms"), "R2": ("A", "Hz")}
        # the refused tile is not left labelled with B · Hz: it goes back to what its display shows, or to
        # following the display when the meter has not said yet (review finding 9)
        tile = next(t for t in deck.tiles() if t.instrument == "fluke199c")
        assert tile.measurement in (None, "{} · {}".format(*slots()[tile.reading]))

        # With a MANUAL setup stored in register 15 (AUTO stays on), picking the reading again leaves AUTO
        # by that register and sets the meter up to show it; the status bar says AUTO was left
        link199._port.setup = edit_setup(link199._port.setup, {20: b"\x00\x00"})
        link199._port.stored[15] = edit_setup(link199._port.setup, {115: b"\x00"})
        said: list[str] = []
        page.message.connect(said.append)
        tile = next(t for t in deck.tiles() if t.instrument == "fluke199c")
        menu = QMenu()
        deck._build_tile_reading_menu(tile, menu)
        again = next(a for a in submenu(menu, "Input B").actions() if a.text() == "Hz")
        assert not again.isChecked()
        mark = len(link199._port.log)
        again.trigger()
        until(qtbot, lambda: ("B", "Hz") in slots().values(), timeout=10000)
        until(qtbot, lambda: "register 15" not in deck.notice_label.text(), timeout=5000)
        assert deck.notice_frame.isHidden()
        assert link199._port.log[mark:].count("RS 15") == 1
        until(qtbot, lambda: any("recalled setup register 15 to turn AUTO off" in m for m in said), timeout=5000)
        tile = next(t for t in deck.tiles() if t.instrument == "fluke199c")
        assert tile.measurement == "B · Hz"
        assert slots()[tile.reading] == ("B", "Hz")
        assert not deck.has_conflict_for("fluke199c")

        # "+ Add tile" offers readings too; the new one gets the other display
        deck._rebuild_add_tile_menu()
        input_a = submenu(submenu(deck._add_tile_menu, "Fluke 199C"), "Input A")
        next(a for a in input_a.actions() if a.text().startswith("V peak-to-peak")).trigger()
        until(qtbot, lambda: sorted(slots().values()) == [("A", "V peak-to-peak"), ("B", "Hz")], timeout=10000)
        readings = {t.measurement: t.reading for t in deck.tiles() if t.instrument == "fluke199c"}
        assert readings == {"B · Hz": tile.reading, "A · V peak-to-peak": "R2" if tile.reading == "R1" else "R1"}

        # With both displays in use, the menus say so
        deck.add_tile(MeterTileConfig("fluke199c", "R1"))
        menu = QMenu()
        deck._build_tile_reading_menu(deck.tiles()[-1], menu)
        warning = next(text for text in actions(menu) if text.startswith("Both displays are in use"))
        assert "B · Hz" in warning and "A · V peak-to-peak" in warning
        deck.remove_tile(deck.tiles()[-1])

        # A third different reading is refused clearly; the meter is not touched
        before = slots()
        third = deck.add_reading_tile_199c("fluke199c", "A · V AC")
        assert deck.has_conflict_for("fluke199c")
        assert not deck.notice_frame.isHidden()
        notice = deck.notice_label.text()
        assert "at most 2 different readings at once" in notice
        assert "B · Hz" in notice and "A · V peak-to-peak" in notice and "A · V AC" in notice
        assert "Remove a tile" in notice
        qtbot.wait(500)
        assert slots() == before

        # Removing the B · Hz tile clears it: the remaining two readings are put on the meter
        deck.remove_tile(next(t for t in deck.tiles() if t.measurement == "B · Hz"))
        assert not deck.has_conflict_for("fluke199c")
        assert deck.notice_frame.isHidden()
        until(qtbot, lambda: sorted(slots().values()) == [("A", "V AC"), ("A", "V peak-to-peak")], timeout=10000)
        placed = {t.measurement: t.reading for t in deck.tiles() if t.instrument == "fluke199c"}
        assert slots()[placed["A · V AC"]] == ("A", "V AC")
        assert slots()[placed["A · V peak-to-peak"]] == ("A", "V peak-to-peak")
        assert third.measurement == "A · V AC"
    finally:
        page.shutdown()


def test_recall_and_capture_of_a_setup_with_b_off_saves_a_and_clears_the_stale_refusal(qtbot, tmp_path):
    """The bench, 2026-12-14. A reading the 199C could not be set to (AUTO on, register 15 empty) left a refusal
    on the deck; a Recall & capture then gave the meter register 15's setup, so that refusal was about a setup
    it no longer had - it goes. The recalled setup had B off and the meter refused `QW 20`, which saved
    nothing: input A is captured, and the panel says B was left out."""
    from metrideck.instruments.fluke.setup_map_199c import decode_settings

    link199 = sim199c.fake_link(mode="scope", auto_refuses_writes=True)   # AUTO on, register 15 empty
    meter199 = FlukeScopeMeter(link199)
    f199_cfg = InstrumentConfig("fluke199c", "fluke199c", "COM6")

    def make_fluke(inst_cfg: InstrumentConfig) -> FlukeWorker:
        return FlukeWorker(inst_cfg, captures_dir=tmp_path / "caps", connect=lambda *a, **kw: meter199).start()

    page, _cfg = _meters_page_with(qtbot, tmp_path, make_fluke)
    try:
        page.set_instruments([f199_cfg])
        page.show()
        deck = page.deck
        tile = next(t for t in deck.tiles() if t.instrument == "fluke199c")
        deck.choose_reading_199c(tile, "B · Hz")
        until(qtbot, lambda: "would not recall setup register 15" in deck.notice_label.text(), timeout=10000)
        assert not deck.notice_frame.isHidden()

        port = link199._port
        port.stored[15] = edit_setup(port.setup, {20: b"\x00\x00", 115: b"\x00"})   # MANUAL, input B off
        panel = page.panels["fluke199c"]
        said: list[str] = []
        saved: list = []
        page.message.connect(said.append)
        panel.capture_saved.connect(saved.append)
        panel._confirm = lambda title, text: True
        until(qtbot, lambda: panel._can_recall_capture, timeout=10000)
        panel.recall_and_capture(15, "A+B")
        assert deck.notice_frame.isHidden()                     # the setup the refusal was about is gone
        until(qtbot, lambda: len(saved) == 1 and not panel.capture_in_progress(), timeout=15000)
        assert decode_settings(port.setup)["B"] == "off"
        assert "QW 20" not in port.log
        assert saved[0].settings["Fluke inputs not captured"] == "B (off in setup register 15)"
        assert any("input B (off in setup register 15), so it was not captured" in m for m in said)
    finally:
        page.shutdown()


def test_a_scopemeter_picked_in_waveforms_opens_there_in_its_waveform_view(qtbot, tmp_path, monkeypatch):
    """Waveforms: a 123 or 199C row opens that meter's own panel there, in its Waveform view, rather than
    jumping to Meters. The panel is the Meters tab's (one panel, one worker): Meters gets it back, in the view
    it had there, whenever Waveforms stops showing, and Waveforms borrows it again on coming back. An OpenLCR
    (no waveform) still jumps to Meters."""
    from metrideck.desk.instruments_page import BENCH
    from metrideck.desk.window import MainWindow
    from metrideck.instruments.registry import HANTEK
    from .test_fluke_panel import StubFlukeWorker
    from .test_window import StubOpenLcrWorker, StubWorker

    reg_path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg_path))
    reg_path.write_text(json.dumps({
        "format": 1,
        "instruments": [
            {"id": "fluke123", "model": "fluke123", "port": "COM8"},
            {"id": "fluke199c", "model": "fluke199c", "port": "COM6"},
            {"id": "openlcr", "model": "openlcr", "port": "COM7"},
        ],
    }), encoding="utf-8")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=StubFlukeWorker, make_openlcr_worker=StubOpenLcrWorker)
    qtbot.addWidget(win)
    try:
        wp, mp = win.instruments_page, win.meters_page
        rows = wp.instrument_list
        p123, p199 = mp.panels["fluke123"], mp.panels["fluke199c"]
        assert not p123.is_waveform_visible() and not p199.is_waveform_visible()   # Meters shows readings
        assert "(Meters tab)" not in rows.item(rows.ids().index("fluke199c")).toolTip()
        assert "(Meters tab)" in rows.item(rows.ids().index("openlcr")).toolTip()

        rows.setCurrentRow(rows.ids().index("fluke199c"))
        assert win.tabs.currentWidget() is wp                       # stayed in Waveforms
        assert wp.current() == "fluke199c" and wp.shown_meter() == "fluke199c"
        assert wp.stack.currentWidget() is p199
        assert p199.is_waveform_visible()
        assert wp.visible_plot() is p199.view
        assert win._meter_panel() is p199                           # Space and Ctrl+Shift+R reach its buttons
        assert mp.stack.indexOf(p199) < 0

        rows.setCurrentRow(rows.ids().index("fluke123"))           # another meter: the first goes back
        assert wp.stack.currentWidget() is p123 and p123.is_waveform_visible()
        assert mp.stack.indexOf(p199) >= 0 and not p199.is_waveform_visible()

        win.tabs.setCurrentWidget(mp)                               # Meters has it back, as it was there
        assert wp.shown_meter() is None
        assert mp.stack.indexOf(p123) >= 0 and not p123.is_waveform_visible()
        mp.select("fluke123")
        assert mp.stack.currentWidget() is p123

        win.tabs.setCurrentWidget(wp)                               # and Waveforms opens it again
        assert wp.stack.currentWidget() is p123 and p123.is_waveform_visible()

        jumped: list[str] = []
        wp.meter_selected.connect(jumped.append)
        rows.setCurrentRow(rows.ids().index("openlcr"))             # an OpenLCR still jumps to Meters
        assert jumped == ["openlcr"]
        assert win.tabs.currentWidget() is mp

        win.tabs.setCurrentWidget(wp)
        wp.select(BENCH)
        assert wp.shown_meter() is None and mp.stack.indexOf(p123) >= 0
        wp.bench_page.selected.emit("fluke199c")                    # its lane in All instruments opens it too
        assert wp.stack.currentWidget() is p199 and win.tabs.currentWidget() is wp
        wp.select(HANTEK.id)
        assert wp.stack.currentWidget() is win.capture_tab and mp.stack.indexOf(p199) >= 0
    finally:
        win.close()


def test_a_reading_change_already_on_its_way_is_not_asked_again_and_an_unneeded_one_sends_nothing(qtbot, tmp_path):
    """Review finding 6: a tile pick, a layout recall and a cleared conflict can each ask for the same 199C reading
    before the first answer lands (the deck only learns the meter's slots then): it is asked once. And a reading
    the meter already shows is not written at all: no backup pushed into the 50 kept, no ten-second PS."""
    from metrideck.desk.meter_deck import MeterTileConfig
    from metrideck.desk.meters_page import MetersPage
    from .test_fluke_panel import StubFlukeWorker

    class Worker(StubFlukeWorker):
        reading_configured = Signal(str, str, dict, str)
        reading_config_failed = Signal(str, str)
        asked: list[tuple[str, str, str]] = []

        def configure_reading(self, slot, measurement, source=""):
            self.asked.append((slot, measurement, source))

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                     reports_dir=tmp_path / "reports", logs_dir=tmp_path / "logs")
    page = MetersPage(Library(cfg.captures_dir), cfg, Worker, logs_dir=cfg.logs_dir)
    qtbot.addWidget(page)
    f199 = InstrumentConfig("fluke199c", "fluke199c", "COM6")
    page.set_instruments([f199])
    worker = page.panels["fluke199c"].worker
    page.deck.add_tile(MeterTileConfig("fluke199c", "R2", measurement="A · Hz"))
    page._configure_scope_meter_tiles_for("fluke199c")
    page._configure_scope_meter_tiles_for("fluke199c")              # asked again before the first answer
    assert [a for a in worker.asked if a[0] == "R2"] == [("R2", "Hz", "A")]
    worker.reading_config_failed.emit("R2", "the meter refused it")  # answered: the tile goes back (finding 9)
    (tile,) = [t for t in page.deck.tiles() if t.instrument == "fluke199c" and t.reading == "R2"]
    assert tile.measurement is None                                  # the meter has said nothing of R2 yet
    page.deck.update_tile(tile, reading="R2", measurement="A · Hz")  # picked again: asked again
    assert [a for a in worker.asked if a[0] == "R2"] == [("R2", "Hz", "A")] * 2

    # the driver: a reading the meter already shows writes nothing (no backup, no PS)
    link = sim199c.fake_link(mode="scope")
    link._port.setup = edit_setup(link._port.setup, {115: b"\x00"})
    meter = FlukeScopeMeter(link)
    mark = len(link._port.log)
    result = meter.configure_reading("R1", "V rms", tmp_path / "backups", source="A")   # R1 is A · V rms already
    assert result.backup is None and not (tmp_path / "backups").exists()
    assert not any(line.startswith("PS") for line in link._port.log[mark:])
