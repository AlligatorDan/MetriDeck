"""Tests for OpenLcrWorker and OpenLcrPanel using FakeLCRLink (zero serial ports)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Slot  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from metrideck.records.library import LcrBatchRecord, LcrSweepRecord, Library  # noqa: E402
from metrideck.desk.openlcr_panel import OpenLcrPanel  # noqa: E402
from metrideck.desk.openlcr_worker import POLL_MIN_MS, OpenLcrWorker  # noqa: E402
from metrideck.instruments.openlcr import OpenLCR  # noqa: E402
from metrideck.instruments.openlcr.fake import CapacitorDut, FakeLCRLink, OpenFixtureDut  # noqa: E402
from metrideck.instruments.openlcr.protocol import LcrConfig, LcrIdentity, LcrReading  # noqa: E402
from metrideck.instruments.openlcr.workflows import BatchResult, BatchRow, SweepPoint, SweepResult  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

OPENLCR_CONFIG = InstrumentConfig("openlcr", "openlcr", "COM12")


class _WorkerRecorder(QObject):
    def __init__(self, worker: OpenLcrWorker) -> None:
        super().__init__()
        self.events: list[tuple[str, object]] = []
        worker.reading_ready.connect(self._on_reading)
        worker.config_ready.connect(self._on_config)
        worker.identity_ready.connect(self._on_identity)
        worker.sweep_point.connect(self._on_sweep_point)
        worker.sweep_finished.connect(self._on_sweep_finished)
        worker.batch_row.connect(self._on_batch_row)
        worker.batch_finished.connect(self._on_batch_finished)
        worker.screen_ready.connect(self._on_screen)
        worker.busy.connect(self._on_busy)
        worker.failed.connect(self._on_failed)
        worker.message.connect(self._on_message)

    def args(self, name: str) -> list[object]:
        return [val for sig, val in self.events if sig == name]

    @Slot(object)
    def _on_reading(self, v: object) -> None: self.events.append(("reading_ready", v))
    @Slot(object)
    def _on_config(self, v: object) -> None: self.events.append(("config_ready", v))
    @Slot(object)
    def _on_identity(self, v: object) -> None: self.events.append(("identity_ready", v))
    @Slot(object)
    def _on_sweep_point(self, v: object) -> None: self.events.append(("sweep_point", v))
    @Slot(object)
    def _on_sweep_finished(self, v: object) -> None: self.events.append(("sweep_finished", v))
    @Slot(object)
    def _on_batch_row(self, v: object) -> None: self.events.append(("batch_row", v))
    @Slot(object)
    def _on_batch_finished(self, v: object) -> None: self.events.append(("batch_finished", v))
    @Slot(bytes)
    def _on_screen(self, v: bytes) -> None: self.events.append(("screen_ready", v))
    @Slot(bool)
    def _on_busy(self, v: bool) -> None: self.events.append(("busy", v))
    @Slot(str)
    def _on_failed(self, v: str) -> None: self.events.append(("failed", v))
    @Slot(str)
    def _on_message(self, v: str) -> None: self.events.append(("message", v))


def _make_worker(link: FakeLCRLink | None = None) -> tuple[OpenLcrWorker, FakeLCRLink]:
    fake_link = link if link is not None else FakeLCRLink()
    worker = OpenLcrWorker(OPENLCR_CONFIG, connect_fn=lambda: OpenLCR(fake_link))
    worker.start()
    return worker, fake_link


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path / "library")


# ---- OpenLcrWorker tests ------------------------------------------------------------------


def test_worker_read_once_config_and_settings(qtbot) -> None:
    worker, link = _make_worker()
    rec = _WorkerRecorder(worker)
    try:
        worker.read_once()
        qtbot.waitUntil(lambda: len(rec.args("reading_ready")) == 1, timeout=3000)
        assert isinstance(rec.args("identity_ready")[0], LcrIdentity)
        reading = rec.args("reading_ready")[0]
        assert isinstance(reading, LcrReading)
        assert reading.param == "C"

        worker.read_config()
        qtbot.waitUntil(lambda: len(rec.args("config_ready")) == 1, timeout=3000)
        assert isinstance(rec.args("config_ready")[0], LcrConfig)

        updates = [
            ("freq", "10K"),
            ("level", 0.6),
            ("speed", "PRECISE"),
            ("func", "R"),
            ("sec", "Q"),
            ("circuit", "PAR"),
            ("range", "1K"),
            ("bias_from", "1e-4"),
            ("bias", True),
        ]
        for idx, (kind, val) in enumerate(updates, start=2):
            worker.apply_setting(kind, val)
            qtbot.waitUntil(lambda n=idx: len(rec.args("config_ready")) >= n, timeout=3000)

        cfg = rec.args("config_ready")[-1]
        assert isinstance(cfg, LcrConfig)
        assert cfg.freq_hz == 10000
        assert cfg.speed == "PRECISE"
        assert cfg.func == "R"
        assert cfg.sec == "Q"
        assert cfg.circuit == "PAR"
        assert cfg.range_mode == "1K"
        assert cfg.bias is True
        assert cfg.bias_from == "1e-4"
        assert link.level_v == pytest.approx(0.3)

        # 0.6 V AC while DC bias is enabled raises OpenLcrError(-221) and reports failed
        worker.apply_setting("level", 0.6)
        qtbot.waitUntil(lambda: len(rec.args("failed")) >= 1, timeout=3000)
        assert "0.6 V" in str(rec.args("failed")[-1])

        worker.auto_all()
        qtbot.waitUntil(lambda: rec.args("config_ready")[-1].func == "AUTO", timeout=3000)
        last_cfg = rec.args("config_ready")[-1]
        assert last_cfg.freq_auto is True
        assert last_cfg.level_auto is True
        assert last_cfg.speed == "AUTO"
    finally:
        assert worker.shutdown() is True
        assert link._closed is True


def test_worker_sweep_streams_points_and_preserves_settings(qtbot) -> None:
    worker, link = _make_worker()
    link.freq_hz = 120
    link.freq_auto = False
    link.func = "R"
    rec = _WorkerRecorder(worker)
    try:
        worker.start_sweep({
            "freqs": [100, 1000, 100000],
            "func": "C",
            "sec": "ESR",
            "circuit": "SER",
            "level": 0.3,
            "speed": "FAST",
            "bias": False,
            "preserve": True,
            "name": "Cap sweep",
        })
        qtbot.waitUntil(lambda: len(rec.args("sweep_finished")) == 1, timeout=4000)
        pts = rec.args("sweep_point")
        assert len(pts) == 3
        assert all(isinstance(p, SweepPoint) for p in pts)
        assert [p.freq_hz for p in pts] == [100, 1000, 100000]

        res = rec.args("sweep_finished")[0]
        assert isinstance(res, SweepResult)
        assert res.name == "Cap sweep"
        assert len(res.points) == 3
        # Preserved original settings
        assert link.freq_hz == 120
        assert link.func == "R"
    finally:
        assert worker.shutdown() is True


def test_worker_manual_and_auto_batch_with_queued_duts(qtbot) -> None:
    link = FakeLCRLink(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45))
    worker, _ = _make_worker(link)
    rec = _WorkerRecorder(worker)
    try:
        params = {
            "nominal": 100e-6,
            "unit": "F",
            "param": "C",
            "tol_pct": 10.0,
            "sec_max": 1.0,
            "name": "100uF batch",
        }
        # Manual part 1: PASS
        worker.record_batch_manual(params)
        qtbot.waitUntil(lambda: len(rec.args("batch_row")) == 1, timeout=3000)
        row1 = rec.args("batch_row")[0]
        assert isinstance(row1, BatchRow)
        assert row1.verdict == "PASS"

        # Manual part 2 (same session): FAIL
        link.set_dut(CapacitorDut(capacitance_f=60e-6, esr_ohm=0.45))
        worker.record_batch_manual(params)
        qtbot.waitUntil(lambda: len(rec.args("batch_row")) == 2, timeout=3000)
        row2 = rec.args("batch_row")[1]
        assert row2.verdict == "FAIL"
        res = rec.args("batch_finished")[-1]
        assert isinstance(res, BatchResult)
        assert (res.pass_count, res.fail_count, res.open_count) == (1, 1, 0)

        # Reset batch and run auto-batch across queued DUTs:
        # Open -> Passing Cap -> Open -> Failing Cap (stays open/waiting after until stopped)
        worker.reset_batch()
        link.queue_duts([
            OpenFixtureDut(),
            CapacitorDut(capacitance_f=102e-6, esr_ohm=0.4),
            OpenFixtureDut(),
            CapacitorDut(capacitance_f=55e-6, esr_ohm=0.4),
        ])
        worker.start_auto_batch(params)
        qtbot.waitUntil(lambda: len(rec.args("batch_row")) >= 4, timeout=5000)
        worker.stop_auto_batch()
        qtbot.waitUntil(lambda: rec.args("busy")[-1] is False, timeout=3000)

        auto_res = rec.args("batch_finished")[-1]
        assert isinstance(auto_res, BatchResult)
        assert [r.verdict for r in auto_res.rows] == ["PASS", "FAIL"]
    finally:
        assert worker.shutdown() is True


def test_worker_capture_screen_polling_and_clean_shutdown(qtbot) -> None:
    worker, link = _make_worker()
    rec = _WorkerRecorder(worker)
    try:
        worker.capture_screen()
        qtbot.waitUntil(lambda: len(rec.args("screen_ready")) == 1, timeout=3000)
        bmp = rec.args("screen_ready")[0]
        assert isinstance(bmp, bytes)
        assert bmp.startswith(b"BM")
        assert len(bmp) == 153_666

        # Poll readings should clamp to >= 250 ms and must not emit busy(True)
        rec.events.clear()
        worker.poll_readings(0.05)
        qtbot.waitUntil(lambda: len(rec.args("reading_ready")) >= 2, timeout=3000)
        assert worker._poll_timer is not None
        assert worker._poll_timer.interval() >= POLL_MIN_MS
        assert True not in rec.args("busy")

        worker.stop_polling()
        count_after_stop = len(rec.args("reading_ready"))
        qtbot.wait(350)
        assert len(rec.args("reading_ready")) == count_after_stop
    finally:
        assert worker.shutdown() is True
        assert link._closed is True


# ---- OpenLcrPanel tests -------------------------------------------------------------------


def test_panel_live_readout_settings_and_theme(qtbot, library: Library, tmp_path: Path) -> None:
    link = FakeLCRLink(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45))
    worker, _ = _make_worker(link)
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    try:
        readings: list[LcrReading] = []
        panel.reading_updated.connect(readings.append)

        panel.refresh_button.click()
        qtbot.waitUntil(lambda: len(readings) >= 1, timeout=3000)
        assert "100" in panel.primary_readout_label.text()
        assert panel.state_badge.text() == "STABLE"
        assert "OpenLCR" in panel.identity_label.text()

        # Setting changes dispatch cleanly to FakeLCRLink
        panel.freq_combo.setCurrentText("10K")
        qtbot.waitUntil(lambda: link.freq_hz == 10000, timeout=3000)
        panel.func_combo.setCurrentText("Z")
        qtbot.waitUntil(lambda: link.func == "Z", timeout=3000)
        panel.bias_combo.setCurrentText("ON")
        qtbot.waitUntil(lambda: link.bias is True, timeout=3000)

        panel.auto_all_button.click()
        qtbot.waitUntil(
            lambda: panel.func_combo.currentText() == "AUTO" and panel.bias_combo.currentText() == "AUTO",
            timeout=3000,
        )

        # Polling lifecycle via panel API
        assert panel.is_polling() is False
        panel.start_polling(0.25)
        assert panel.is_polling() is True
        qtbot.waitUntil(lambda: len(readings) >= 2, timeout=3000)
        panel.stop_polling()
        assert panel.is_polling() is False

        # Status & theme switching
        panel.set_status({"id": "openlcr", "state": "error", "error": "port busy"}, os.getpid())
        assert panel.status_label.isVisibleTo(panel) or panel.status_label.text() == "port busy"
        assert not panel.run_sweep_button.isEnabled()
        assert panel.refresh_button.isEnabled()

        panel.set_status({"id": "openlcr", "state": "open", "holder": None}, os.getpid())
        assert panel.run_sweep_button.isEnabled()

        panel.apply_theme(False)
        panel.apply_theme(True)
    finally:
        assert panel.shutdown() is True
        assert link._closed is True


def test_panel_sweep_table_plot_save_and_export(qtbot, library: Library, tmp_path: Path) -> None:
    link = FakeLCRLink(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45))
    worker, _ = _make_worker(link)
    reports_dir = tmp_path / "reports"
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=reports_dir)
    qtbot.addWidget(panel)
    try:
        saved_sweeps: list[LcrSweepRecord] = []
        messages: list[str] = []
        panel.sweep_saved.connect(saved_sweeps.append)
        panel.message.connect(messages.append)

        panel.sweep_name_edit.setText("Electrolytic sweep")
        panel.freq_checks[120].setChecked(False)
        panel.run_sweep_button.click()

        qtbot.waitUntil(lambda: panel.save_sweep_button.isEnabled(), timeout=4000)
        assert panel.sweep_table.rowCount() == 4
        assert [panel.sweep_table.item(r, 0).text() for r in range(4)] == ["100", "1000", "10000", "100000"]

        # Two curves over log-X, each with its own axis: the two quantities may be many decades apart
        px, py = panel._primary_curve.getData()
        sx, sy = panel._secondary_curve.getData()
        assert list(px) == list(sx) == pytest.approx([2, 3, 4, 5])
        assert len(py) == len(sy) == 4
        assert panel._primary_curve.getViewBox() is panel.sweep_plot.getPlotItem().vb
        assert panel._secondary_curve.getViewBox() is panel._secondary_view
        assert panel.sweep_plot.getAxis("right").linkedView() is panel._secondary_view
        for view, values in ((panel.sweep_plot.getPlotItem().vb, py), (panel._secondary_view, sy)):
            view.updateAutoRange()
            lo, hi = view.viewRange()[1]
            assert lo <= min(values) and max(values) <= hi
            assert hi - lo <= 2 * max(max(values) - min(values), abs(max(values)) * 1e-3)      # it fills its axis
        assert panel.sweep_plot.getAxis("right").labelText not in ("", panel.sweep_plot.getAxis("left").labelText)

        panel.save_sweep_button.click()
        assert len(saved_sweeps) == 1
        rec = saved_sweeps[0]
        assert isinstance(rec, LcrSweepRecord)
        assert rec.path.is_file()
        assert rec.csv_path.is_file()

        panel.export_sweep_button.click()
        report_folders = list(reports_dir.iterdir())
        assert len(report_folders) == 1
        assert list(report_folders[0].glob("*.xlsx"))
        assert list(report_folders[0].glob("lcr_sweep_*.csv"))
        assert any("Exported sweep report" in m for m in messages)
    finally:
        assert panel.shutdown() is True


def test_panel_batch_screen_bmp_and_export(qtbot, library: Library, tmp_path: Path) -> None:
    link = FakeLCRLink(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45))
    worker, _ = _make_worker(link)
    reports_dir = tmp_path / "reports"
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=reports_dir)
    qtbot.addWidget(panel)
    try:
        saved_batches: list[LcrBatchRecord] = []
        messages: list[str] = []
        panel.batch_saved.connect(saved_batches.append)
        panel.message.connect(messages.append)

        panel.nominal_spin.setValue(100e-6)
        panel.unit_combo.setCurrentText("F")
        panel.param_combo.setCurrentText("C")
        panel.tol_spin.setValue(10.0)
        panel.batch_name_edit.setText("C100 batch")

        # Passing part
        panel.record_part_button.click()
        qtbot.waitUntil(lambda: panel.batch_table.rowCount() == 1, timeout=3000)
        assert panel.batch_table.item(0, 3).text() == "PASS"

        # Failing part
        link.set_dut(CapacitorDut(capacitance_f=70e-6, esr_ohm=0.45))
        panel.record_part_button.click()
        qtbot.waitUntil(lambda: panel.batch_table.rowCount() == 2, timeout=3000)
        assert panel.batch_table.item(1, 3).text() == "FAIL"
        assert panel.batch_badge.text() == "1 PASS · 1 FAIL · 0 OPEN"

        # Theme switch re-styles verdict cells cleanly
        panel.apply_theme(False)
        panel.apply_theme(True)

        panel.save_batch_button.click()
        assert len(saved_batches) == 1
        rec = saved_batches[0]
        assert isinstance(rec, LcrBatchRecord)
        assert (rec.pass_count, rec.fail_count, rec.open_count) == (1, 1, 0)
        assert rec.path.is_file()
        assert rec.csv_path.is_file()

        panel.export_batch_button.click()
        report_folders = list(reports_dir.iterdir())
        assert len(report_folders) == 1
        assert list(report_folders[0].glob("*.xlsx"))
        assert list(report_folders[0].glob("lcr_batch_*.csv"))

        # Screen BMP saved into library.screenshots_dir()
        panel.screen_button.click()
        qtbot.waitUntil(
            lambda: any(library.screenshots_dir().glob("*.bmp"))
            if library.screenshots_dir().is_dir()
            else False,
            timeout=3000,
        )
        bmps = list(library.screenshots_dir().glob("*.bmp"))
        assert len(bmps) == 1
        assert bmps[0].read_bytes().startswith(b"BM")

        # Clear batch
        panel.clear_batch_button.click()
        assert panel.batch_table.rowCount() == 0
        assert panel.batch_badge.text() == "0 PASS · 0 FAIL · 0 OPEN"
        assert not panel.save_batch_button.isEnabled()

        # Auto-batch button toggle & capture_in_progress
        link.queue_duts([
            OpenFixtureDut(),
            CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45),
        ])
        panel.auto_batch_button.click()
        assert panel.capture_in_progress() is True
        qtbot.waitUntil(lambda: panel.batch_table.rowCount() == 1, timeout=4000)
        panel.auto_batch_button.click()
        qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=3000)
        assert panel.batch_table.item(0, 3).text() == "PASS"

        # Release/override dispatch without error
        panel.ask_release()
        panel.override()
        qtbot.waitUntil(lambda: any("release" in m.lower() for m in messages), timeout=3000)
        qtbot.waitUntil(lambda: any("override" in m.lower() for m in messages), timeout=3000)
    finally:
        assert panel.shutdown() is True


def test_auto_stab_stays_on_through_another_jobs_late_busy_and_drops_when_its_own_run_stops(
    qtbot, library: Library, tmp_path: Path
) -> None:
    """Review finding 10: a job queued ahead of the auto batch reports busy(False) after Auto-Stab is pressed;
    that must not take Auto-Stab down while the batch runs. Only the batch run's own end does."""
    worker, link = _make_worker(FakeLCRLink(OpenFixtureDut()))     # no part on the fixture: the batch waits
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    ended: list[int] = []
    worker.auto_batch_ended.connect(ended.append)
    try:
        panel.auto_batch_button.click()
        gen = panel._auto_batch_gen
        assert isinstance(gen, int)

        worker.busy.emit(False)                  # the earlier job finishing late
        assert panel.auto_batch_button.isChecked()
        assert panel.auto_batch_button.text() == "Stop Auto-Stab"
        assert panel.capture_in_progress()
        worker.auto_batch_ended.emit(gen - 1)    # an older run's end says nothing about this one
        assert panel.auto_batch_button.isChecked()

        link.close()                             # the meter goes away: the run stops by itself
        qtbot.waitUntil(lambda: gen in ended, timeout=5000)
        qtbot.waitUntil(lambda: not panel.auto_batch_button.isChecked(), timeout=3000)
        assert panel.auto_batch_button.text() == "Auto-Stab"
        assert not panel.capture_in_progress() or panel._busy
    finally:
        assert panel.shutdown() is True


@pytest.mark.parametrize("nominal, unit, verdict", [(43.0, "nF", "PASS"), (0.043, "uF", "PASS"), (0.043, "µF", "PASS"),
                                                    (43.0, "pF", "FAIL")])
def test_a_small_part_is_checked_in_the_unit_that_was_chosen(qtbot, library: Library, tmp_path: Path, nominal, unit, verdict):
    worker, _link = _make_worker(FakeLCRLink(CapacitorDut(capacitance_f=43e-9, esr_ohm=0.8)))
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    try:
        panel.param_combo.setCurrentText("C")
        panel.nominal_spin.setValue(nominal)
        panel.unit_combo.setCurrentText(unit)
        panel.record_part_button.click()
        qtbot.waitUntil(lambda: panel.batch_table.rowCount() == 1, timeout=4000)
        assert panel.batch_table.item(0, 3).text() == verdict
    finally:
        assert panel.shutdown() is True


@pytest.mark.parametrize("nominal, unit, says", [(0.0, "nF", "Nominal is 0"), (1.0, "V", "not a unit of this meter")])
def test_a_batch_without_a_value_or_unit_to_check_does_not_start(qtbot, library: Library, tmp_path: Path, nominal, unit, says):
    worker, _link = _make_worker()
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    shown: list[str] = []
    panel._show_error = shown.append
    try:
        panel.nominal_spin.setValue(nominal)
        panel.unit_combo.setCurrentText(unit)
        panel.auto_batch_button.click()
        assert says in shown[0] and not panel.auto_batch_button.isChecked()
    finally:
        assert panel.shutdown() is True


# ---- a batch: what is shown is what was measured

@pytest.fixture
def nf43(qtbot, library, tmp_path):
    """A panel set up for parts of 43 nF, and such a part (ESR 0.8 Ohm) in the meter."""
    worker, link = _make_worker(FakeLCRLink(CapacitorDut(capacitance_f=43e-9, esr_ohm=0.8)))
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    panel.param_combo.setCurrentText("C")
    panel.nominal_spin.setValue(43.0)
    panel.unit_combo.setCurrentText("nF")

    def record(rows: int) -> list[str]:
        qtbot.waitUntil(lambda: panel.record_part_button.isEnabled(), timeout=4000)
        panel.record_part_button.click()
        qtbot.waitUntil(lambda: panel.batch_table.rowCount() == rows and not panel._busy, timeout=4000)
        return [panel.batch_table.item(r, 3).text() for r in range(rows)]

    yield panel, link, record
    assert panel.shutdown() is True


@pytest.fixture
def asked(monkeypatch):
    questions, answers = [], []
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **_k: questions.append(a[2]) or answers.pop(0)))
    questions_and_answers = (questions, answers)
    return questions_and_answers


def test_a_part_that_was_being_measured_when_clear_was_pressed_is_not_shown(qtbot, nf43):
    panel, link, record = nf43
    done = []
    panel.worker.batch_finished.connect(lambda *_a: done.append(1))
    panel.record_part_button.click()
    panel.clear_batch_button.click()
    qtbot.waitUntil(lambda: bool(done) and not panel._busy, timeout=4000)
    assert panel.batch_table.rowCount() == 0 and not panel.save_batch_button.isEnabled()
    link.set_dut(CapacitorDut(capacitance_f=100e-9, esr_ohm=0.8))
    assert record(1) == ["FAIL"]                                # not the PASS of the part before
    assert [r.verdict for r in panel._last_batch.rows] == ["FAIL"]


def test_changed_limits_ask_before_they_start_a_new_batch(qtbot, nf43, asked, library):
    panel, _link, record = nf43
    questions, answers = asked
    record(1), record(2)
    panel.tol_spin.setValue(5.0)
    answers.append(QMessageBox.StandardButton.Cancel)
    panel.record_part_button.click()
    assert "2 parts" in questions[0] and panel.batch_table.rowCount() == 2 and not panel._busy
    answers.append(QMessageBox.StandardButton.Save)
    assert record(1) == ["PASS"]
    assert [r.pass_count for r in library.list_lcr_batches()] == [2]
    panel.tol_spin.setValue(4.0)
    answers.append(QMessageBox.StandardButton.Discard)
    assert record(1) == ["PASS"] and "The part measured" in questions[2]
    assert record(2) == ["PASS", "PASS"] and len(questions) == 3       # nothing changed: nothing asked


def test_auto_stab_asks_too(nf43, asked):
    panel, _link, record = nf43
    record(1)
    panel.nominal_spin.setValue(50.0)
    asked[1].append(QMessageBox.StandardButton.Cancel)
    panel.auto_batch_button.click()
    assert not panel.auto_batch_button.isChecked() and not panel._auto_batch_active and panel.batch_table.rowCount() == 1


def test_the_parts_so_far_survive_a_lost_connection(nf43):
    panel, _link, record = nf43
    record(1)
    again = FakeLCRLink(CapacitorDut(capacitance_f=43e-9, esr_ohm=0.8))
    panel.worker._connect_fn = lambda: OpenLCR(again)
    panel.worker._drop()
    assert record(2) == ["PASS", "PASS"]


def test_sec_max_is_a_limit_of_the_secondary_value_that_is_chosen(qtbot, nf43, asked):
    panel, _link, record = nf43
    panel.sec_max_edit.setText("0.5")
    panel.sec_combo.setCurrentText("AUTO")
    panel.record_part_button.click()
    assert "choose" in panel.last_failure and not panel._busy
    panel.sec_combo.setCurrentText("ESR")
    assert panel.sec_max_unit.text() == "Ohm ESR"
    assert record(1) == ["FAIL"]                                # 0.8 Ohm
    assert panel._last_batch.spec.sec_param == "ESR"
    panel.sec_combo.setCurrentText("D")                         # 0.5 is now a limit of something else
    asked[1].append(QMessageBox.StandardButton.Cancel)
    qtbot.waitUntil(lambda: panel.record_part_button.isEnabled(), timeout=4000)
    panel.record_part_button.click()
    assert len(asked[0]) == 1


@pytest.mark.parametrize("typed", ["nan", "inf", "-inf", "x"])
def test_sec_max_has_to_be_a_number(nf43, typed):
    panel, _link, _record = nf43
    panel.sec_combo.setCurrentText("ESR")
    panel.sec_max_edit.setText(typed)
    panel.record_part_button.click()
    assert "Invalid Sec Max" in panel.last_failure and panel.batch_table.rowCount() == 0


def test_the_last_reading_does_not_look_current_once_the_meter_is_gone(qtbot, nf43):
    panel, _link, _record = nf43
    panel.refresh_button.click()
    qtbot.waitUntil(lambda: panel.primary_readout_label.text().startswith("C ="), timeout=4000)
    panel.set_status({"state": "error", "error": "COM12: could not open the port", "model": "openlcr", "port": "COM12"}, 1)
    assert panel.primary_readout_label.text().startswith("Last: C =") and panel.state_badge.text() == "NO CONTACT"
    panel.set_status(None, 1)
    qtbot.waitUntil(lambda: panel.refresh_button.isEnabled(), timeout=4000)
    panel.refresh_button.click()
    qtbot.waitUntil(lambda: panel.primary_readout_label.text().startswith("C ="), timeout=4000)
    assert panel.state_badge.text() != "NO CONTACT"


@pytest.mark.parametrize("end", ["stop", "clear", "by itself"])
def test_the_limits_are_locked_while_auto_stab_runs(qtbot, library: Library, tmp_path: Path, end):
    worker, _link = _make_worker(FakeLCRLink(OpenFixtureDut()))     # no part on the fixture: the batch waits
    panel = OpenLcrPanel(OPENLCR_CONFIG, library, worker, reports_dir=tmp_path / "reports")
    qtbot.addWidget(panel)
    limits = (panel.nominal_spin, panel.unit_combo, panel.param_combo, panel.tol_spin, panel.sec_max_edit)
    try:
        panel.auto_batch_button.click()
        assert not any(w.isEnabled() for w in limits)
        if end == "stop":
            panel.auto_batch_button.click()
        elif end == "clear":
            panel.clear_batch_button.click()
        else:
            worker.auto_batch_ended.emit(panel._auto_batch_gen)
        assert all(w.isEnabled() for w in limits)
    finally:
        assert panel.shutdown() is True
