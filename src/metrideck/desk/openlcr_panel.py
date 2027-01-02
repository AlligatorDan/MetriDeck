"""OpenLcrPanel: 3-column workbench panel for the FNIRSI LC1020E (OpenLCR)."""
from __future__ import annotations

import math
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..instruments.openlcr.protocol import (
    SUPPORTED_CIRCUITS,
    SUPPORTED_FREQUENCIES,
    SUPPORTED_FUNCS,
    SUPPORTED_RANGES,
    SUPPORTED_SECS,
    SUPPORTED_SPEEDS,
    LcrConfig,
    LcrIdentity,
    LcrReading,
)
from ..instruments.openlcr.workflows import BatchResult, BatchRow, SweepPoint, SweepResult, main_quantity, meter_unit
from ..instruments.registry import InstrumentConfig
from ..units import format_eng
from .. import colours
from .capture_bar import StatusRow
from .capture_tab import capture_style, live_style
from ..records.library import LcrBatchRecord, LcrSweepRecord, Library
from .openlcr_worker import OpenLcrWorker, batch_params
from ..records.report import export_report
from .status import StatusView, instrument_view

_PLOT_THEMES = {True: ("#1e1e1e", "#c8c8c8"), False: ("#ffffff", "#202020")}
_SI_UNITS = frozenset({"F", "H", "Ohm", "V", "A", "Hz", "s"})
_FREQ_CHOICES = ("AUTO", "100", "120", "1K", "10K", "100K")
_FREQ_HZ_TO_TOKEN = {100: "100", 120: "120", 1000: "1K", 10000: "10K", 100000: "100K"}
_FREQ_CHECK_LABELS = {100: "100 Hz", 120: "120 Hz", 1000: "1 kHz", 10000: "10 kHz", 100000: "100 kHz"}
_LEVEL_CHOICES = ("AUTO", "0.1", "0.3", "0.6")
_BIAS_CHOICES = ("OFF", "ON", "AUTO")
_BIAS_TO_ARG = {"OFF": "0", "ON": "1", "AUTO": "AUTO"}
_UNIT_CHOICES = ("Ohm", "kOhm", "MOhm", "pF", "nF", "µF", "F", "µH", "mH", "H")
_BATCH_PARAM_CHOICES = ("AUTO", "C", "L", "R", "Z")
_CONTROLS_MIN_W = 290
_CONTROLS_MAX_W = 350
_SWEEP_PLOT_MIN_H = 150


def _fmt_value(value: float | None, unit: str = "") -> str:
    if value is None or not math.isfinite(value):
        return "–"
    if unit in _SI_UNITS:
        return format_eng(value, unit, digits=4)
    return f"{value:.4g} {unit}".strip() if unit else f"{value:.4g}"


def _fmt_num(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "–"
    return f"{value:.5g}"


def _column_scroll(widget: QWidget, *, horizontal: bool = True) -> QScrollArea:
    """One workbench column that scrolls instead of being squashed. The Meters tab's workbench can be dragged
    short (its stack ignores its panels' minimum heights so the watch deck above can grow), and a plain layout
    then compresses group boxes below their contents - overlapping labels and flattened combo boxes. Inside a
    scroll area each column keeps its natural minimum height and scrolls; when there is room it still fills
    the column (the widget is resizable), so plots and tables grow as before."""
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded if horizontal else Qt.ScrollBarAlwaysOff)
    scroll.setWidget(widget)
    return scroll


def _verdict_colours(verdict: str, dark: bool) -> tuple[str, str]:
    key = {"PASS": "green", "FAIL": "red", "OPEN": "amber"}.get(verdict, "muted")
    fg = colours.text(key, dark) if key != "muted" else colours.muted(dark)
    base_bg = "#252528" if dark else "#ffffff"
    tint = colours.blend(colours.trace(key, dark), base_bg, 0.18 if dark else 0.14) if key != "muted" else base_bg
    return fg, tint


class OpenLcrPanel(QWidget):
    """3-column desktop workbench for the FNIRSI LC1020E (OpenLCR)."""

    reading_updated = Signal(object)  # LcrReading
    reading_lost = Signal()          # no new reading comes for now: the last one is old
    sweep_saved = Signal(object)      # LcrSweepRecord
    batch_saved = Signal(object)      # LcrBatchRecord
    message = Signal(str)

    def __init__(
        self,
        config: InstrumentConfig,
        library: Library,
        worker: OpenLcrWorker,
        *,
        reports_dir: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.instrument_id = config.id
        self.library = library
        self.worker = worker
        self.reports_dir = Path(reports_dir) if reports_dir is not None else None
        self.last_failure: str | None = None

        self._dark = True
        self._busy = False
        self._polling = False
        self._auto_batch_active = False
        self._auto_batch_gen: int | None = None    # the run start_auto_batch returned, None when unnumbered
        self._busy_text = ""
        self._status: StatusView | None = None
        self._reason: str | None = None
        self._last_reading: LcrReading | None = None
        self._reading_old = False
        self._sweeping = False
        self._sweep_points: list[SweepPoint] = []
        self._last_sweep: SweepResult | None = None
        self._last_batch: BatchResult | None = None
        self._batch_no = 0                      # counts up with every new batch; the worker's results name theirs

        # ---- Left column: Controls & Live Readout -----------------------------------------
        left_box = QWidget()
        left_box.setMinimumWidth(_CONTROLS_MIN_W)     # its maximum is its scroll area's (below)
        left_layout = QVBoxLayout(left_box)
        left_layout.setContentsMargins(4, 4, 4, 4)
        left_layout.setSpacing(8)

        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label.hide()

        port_txt = config.port or "service"
        self.identity_label = QLabel(f"FNIRSI LC1020E (OpenLCR) · {port_txt}: not read yet")
        self.identity_label.setTextFormat(Qt.PlainText)
        self.identity_label.setWordWrap(True)
        self.identity_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        self.status_row = StatusRow()

        actions_row = QHBoxLayout()
        self.refresh_button = QPushButton("Read")
        self.refresh_button.setToolTip("Read the current measurement and meter settings")
        self.refresh_button.clicked.connect(self._on_read_clicked)
        self.live_button = QPushButton("Live")
        self.live_button.setCheckable(True)
        self.live_button.setToolTip("Poll live OpenLCR readings")
        self.live_button.toggled.connect(self._on_live_toggled)
        self.screen_button = QPushButton("Screen BMP")
        self.screen_button.setToolTip("Capture a 320x240 BMP screenshot into the library")
        self.screen_button.clicked.connect(self._on_screen_clicked)
        actions_row.addWidget(self.refresh_button)
        actions_row.addWidget(self.live_button)
        actions_row.addWidget(self.screen_button)

        # Compact live readout card
        readout_group = QGroupBox("Live Readout")
        readout_layout = QVBoxLayout(readout_group)
        readout_top = QHBoxLayout()
        self.primary_readout_label = QLabel("–")
        primary_font = QFont(self.primary_readout_label.font())
        primary_font.setPointSize(16)
        primary_font.setBold(True)
        self.primary_readout_label.setFont(primary_font)
        self.primary_readout_label.setTextFormat(Qt.PlainText)

        self.state_badge = QLabel("IDLE")
        self.state_badge.setTextFormat(Qt.PlainText)
        self.state_badge.setAlignment(Qt.AlignCenter)
        self.state_badge.setMargin(4)
        badge_font = QFont(self.state_badge.font())
        badge_font.setBold(True)
        self.state_badge.setFont(badge_font)

        readout_top.addWidget(self.primary_readout_label, 1)
        readout_top.addWidget(self.state_badge)
        readout_layout.addLayout(readout_top)

        self.secondary_readout_label = QLabel("Secondary: –")
        self.secondary_readout_label.setTextFormat(Qt.PlainText)
        self.impedance_readout_label = QLabel("|Z|: –   θ: –")
        self.impedance_readout_label.setTextFormat(Qt.PlainText)
        self.freq_readout_label = QLabel("Freq: –")
        self.freq_readout_label.setTextFormat(Qt.PlainText)
        readout_layout.addWidget(self.secondary_readout_label)
        readout_layout.addWidget(self.impedance_readout_label)
        readout_layout.addWidget(self.freq_readout_label)

        # Settings controls
        settings_group = QGroupBox("Meter Settings")
        settings_form = QFormLayout(settings_group)
        settings_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        self.freq_combo = self._make_combo(_FREQ_CHOICES, "freq")
        self.level_combo = self._make_combo(_LEVEL_CHOICES, "level")
        self.func_combo = self._make_combo(SUPPORTED_FUNCS, "func")
        self.sec_combo = self._make_combo(SUPPORTED_SECS, "sec")
        self.circuit_combo = self._make_combo(SUPPORTED_CIRCUITS, "circuit")
        self.speed_combo = self._make_combo(SUPPORTED_SPEEDS, "speed")
        self.range_combo = self._make_combo(SUPPORTED_RANGES, "range")
        self.bias_combo = QComboBox()
        self.bias_combo.addItems(_BIAS_CHOICES)
        self.bias_combo.currentTextChanged.connect(
            lambda txt: self._on_setting_changed("bias", _BIAS_TO_ARG.get(txt, txt))
        )
        self.auto_all_button = QPushButton("Auto All")
        self.auto_all_button.setToolTip("Reset all OpenLCR measurement parameters to AUTO")
        self.auto_all_button.clicked.connect(self._on_auto_all_clicked)

        settings_form.addRow("Freq", self.freq_combo)
        settings_form.addRow("AC Level", self.level_combo)
        settings_form.addRow("Function", self.func_combo)
        settings_form.addRow("Secondary", self.sec_combo)
        settings_form.addRow("Circuit", self.circuit_combo)
        settings_form.addRow("Speed", self.speed_combo)
        settings_form.addRow("Range", self.range_combo)
        settings_form.addRow("DC Bias", self.bias_combo)
        settings_form.addRow(self.auto_all_button)

        left_layout.addWidget(self.status_label)
        left_layout.addWidget(self.identity_label)
        left_layout.addLayout(actions_row)
        left_layout.addWidget(readout_group)
        left_layout.addWidget(settings_group)
        left_layout.addWidget(self.status_row)
        left_layout.addStretch(1)

        # ---- Center column: Automated Frequency Sweep -------------------------------------
        center_group = QGroupBox("Automated Frequency Sweep (100 Hz – 100 kHz)")
        center_layout = QVBoxLayout(center_group)

        freq_row = QHBoxLayout()
        self.freq_checks: dict[int, QCheckBox] = {}
        for hz in SUPPORTED_FREQUENCIES:
            cb = QCheckBox(_FREQ_CHECK_LABELS.get(hz, f"{hz} Hz"))
            cb.setChecked(True)
            self.freq_checks[hz] = cb
            freq_row.addWidget(cb)
        freq_row.addStretch(1)
        center_layout.addLayout(freq_row)

        sweep_opts_row = QHBoxLayout()
        self.preserve_check = QCheckBox("Preserve settings")
        self.preserve_check.setChecked(True)
        self.sweep_name_edit = QLineEdit("LCR sweep")
        self.sweep_name_edit.setPlaceholderText("Sweep name")
        sweep_opts_row.addWidget(self.preserve_check)
        sweep_opts_row.addWidget(QLabel("Name"))
        sweep_opts_row.addWidget(self.sweep_name_edit, 1)
        center_layout.addLayout(sweep_opts_row)

        sweep_btn_row = QHBoxLayout()
        self.run_sweep_button = QPushButton("Run Sweep")
        self.run_sweep_button.clicked.connect(self._on_run_sweep_clicked)
        self.save_sweep_button = QPushButton("Save to Library")
        self.save_sweep_button.setEnabled(False)
        self.save_sweep_button.clicked.connect(self._on_save_sweep_clicked)
        self.export_sweep_button = QPushButton("Export .xlsx")
        self.export_sweep_button.setEnabled(False)
        self.export_sweep_button.clicked.connect(self._on_export_sweep_clicked)
        sweep_btn_row.addWidget(self.run_sweep_button)
        sweep_btn_row.addWidget(self.save_sweep_button)
        sweep_btn_row.addWidget(self.export_sweep_button)
        sweep_btn_row.addStretch(1)
        center_layout.addLayout(sweep_btn_row)

        self.sweep_plot = pg.PlotWidget()
        self.sweep_plot.setLogMode(x=True, y=False)
        self.sweep_plot.showGrid(x=True, y=True, alpha=0.25)
        self.sweep_plot.setLabel("bottom", "Frequency", units="Hz")
        self.sweep_plot.setLabel("left", "Primary")
        self.sweep_plot.setMinimumHeight(_SWEEP_PLOT_MIN_H)
        self._sweep_legend = self.sweep_plot.addLegend()
        self._primary_curve = self.sweep_plot.plot(
            [], [], name="Primary", pen=pg.mkPen("#f2c744", width=2), symbol="o", symbolSize=7
        )
        # the second quantity on an axis of its own: farads and ohms, say, are many decades apart
        item = self.sweep_plot.getPlotItem()
        item.showAxis("right")
        self._secondary_view = pg.ViewBox()
        self._secondary_view.setZValue(item.vb.zValue() - 1)        # the mouse goes on moving the first one
        item.scene().addItem(self._secondary_view)
        item.getAxis("right").linkToView(self._secondary_view)
        self._secondary_view.setXLink(item)
        item.vb.sigResized.connect(self._sync_secondary_view)
        self._secondary_curve = pg.PlotDataItem(
            [], [], name="Secondary", pen=pg.mkPen("#3fc1f5", width=2), symbol="s", symbolSize=6
        )
        self._secondary_curve.setLogMode(True, False)
        self._secondary_view.addItem(self._secondary_curve)
        self._sweep_legend.addItem(self._secondary_curve, "Secondary")
        self._sweep_zoomed = False                  # somebody looks at a part of it
        item.vb.sigRangeChangedManually.connect(lambda *_a: setattr(self, "_sweep_zoomed", True))
        center_layout.addWidget(self.sweep_plot, 2)

        self.sweep_table = QTableWidget(0, 6)
        self.sweep_table.setHorizontalHeaderLabels(
            ["Freq (Hz)", "State", "Primary", "Secondary", "|Z| (Ohm)", "Phase (deg)"]
        )
        self.sweep_table.verticalHeader().setVisible(False)
        self.sweep_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.sweep_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        center_layout.addWidget(self.sweep_table, 1)

        # ---- Right column: Component Batch Logger -----------------------------------------
        right_group = QGroupBox("Component Batch Logger")
        right_layout = QVBoxLayout(right_group)

        spec_form = QFormLayout()
        spec_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        nom_unit_row = QHBoxLayout()
        self.nominal_spin = QDoubleSpinBox()
        self.nominal_spin.setDecimals(6)
        self.nominal_spin.setRange(0.0, 1e9)
        self.nominal_spin.setValue(10.0)
        self.unit_combo = QComboBox()
        self.unit_combo.setEditable(True)
        self.unit_combo.addItems(_UNIT_CHOICES)
        nom_unit_row.addWidget(self.nominal_spin, 1)
        nom_unit_row.addWidget(self.unit_combo)

        param_tol_row = QHBoxLayout()
        self.param_combo = QComboBox()
        self.param_combo.addItems(_BATCH_PARAM_CHOICES)
        self.tol_spin = QDoubleSpinBox()
        self.tol_spin.setDecimals(2)
        self.tol_spin.setRange(0.0, 1000.0)
        self.tol_spin.setValue(10.0)
        param_tol_row.addWidget(self.param_combo)
        param_tol_row.addWidget(QLabel("Tol %"))
        param_tol_row.addWidget(self.tol_spin, 1)

        self.sec_max_edit = QLineEdit()
        self.sec_max_edit.setPlaceholderText("blank = none")
        self.batch_name_edit = QLineEdit("LCR batch")
        self.batch_name_edit.setPlaceholderText("Batch name")

        spec_form.addRow("Nominal", nom_unit_row)
        spec_form.addRow("Param", param_tol_row)
        self.sec_max_unit = QLabel()
        sec_max_row = QHBoxLayout()
        sec_max_row.addWidget(self.sec_max_edit, 1)
        sec_max_row.addWidget(self.sec_max_unit)
        spec_form.addRow("Sec Max", sec_max_row)
        self.sec_combo.currentTextChanged.connect(self._paint_sec_max)
        self._paint_sec_max()
        spec_form.addRow("Name", self.batch_name_edit)
        right_layout.addLayout(spec_form)

        batch_btn_row = QHBoxLayout()
        self.record_part_button = QPushButton("Record Part")
        self.record_part_button.clicked.connect(self._on_record_part_clicked)
        self.auto_batch_button = QPushButton("Auto-Stab")
        self.auto_batch_button.setCheckable(True)
        self.auto_batch_button.clicked.connect(self._on_auto_batch_clicked)
        self.clear_batch_button = QPushButton("Clear")
        self.clear_batch_button.clicked.connect(self._on_clear_batch_clicked)
        batch_btn_row.addWidget(self.record_part_button)
        batch_btn_row.addWidget(self.auto_batch_button)
        batch_btn_row.addWidget(self.clear_batch_button)
        right_layout.addLayout(batch_btn_row)

        batch_save_row = QHBoxLayout()
        self.save_batch_button = QPushButton("Save to Library")
        self.save_batch_button.setEnabled(False)
        self.save_batch_button.clicked.connect(self._on_save_batch_clicked)
        self.export_batch_button = QPushButton("Export .xlsx")
        self.export_batch_button.setEnabled(False)
        self.export_batch_button.clicked.connect(self._on_export_batch_clicked)
        batch_save_row.addWidget(self.save_batch_button)
        batch_save_row.addWidget(self.export_batch_button)
        batch_save_row.addStretch(1)
        right_layout.addLayout(batch_save_row)

        self.batch_badge = QLabel("0 PASS · 0 FAIL · 0 OPEN")
        self.batch_badge.setTextFormat(Qt.PlainText)
        badge_b_font = QFont(self.batch_badge.font())
        badge_b_font.setBold(True)
        self.batch_badge.setFont(badge_b_font)
        right_layout.addWidget(self.batch_badge)

        self.batch_table = QTableWidget(0, 5)
        self.batch_table.setHorizontalHeaderLabels(["Part", "Value", "Secondary", "Verdict", "Reason"])
        self.batch_table.verticalHeader().setVisible(False)
        self.batch_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.batch_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        right_layout.addWidget(self.batch_table, 1)

        # ---- Assemble 3-column workbench --------------------------------------------------
        # Each column scrolls on its own rather than being squashed when the workbench is short (see
        # `_column_scroll`). The controls column keeps its fixed width band, plus room for its scrollbar.
        self.controls_scroll = _column_scroll(left_box, horizontal=False)
        sb_w = self.controls_scroll.verticalScrollBar().sizeHint().width()
        self.controls_scroll.setMinimumWidth(_CONTROLS_MIN_W + sb_w)
        self.controls_scroll.setMaximumWidth(_CONTROLS_MAX_W + sb_w)
        self.sweep_scroll = _column_scroll(center_group)
        self.batch_scroll = _column_scroll(right_group)

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)
        root.addWidget(self.controls_scroll, 0)
        root.addWidget(self.sweep_scroll, 1)
        root.addWidget(self.batch_scroll, 1)

        # ---- Connect worker signals -------------------------------------------------------
        worker.reading_ready.connect(self._on_reading_ready)
        worker.config_ready.connect(self._on_config_ready)
        worker.identity_ready.connect(self._on_identity_ready)
        worker.sweep_point.connect(self._on_sweep_point)
        worker.sweep_finished.connect(self._on_sweep_finished)
        worker.batch_finished.connect(self._on_batch_finished)
        ended = getattr(worker, "auto_batch_ended", None)
        if ended is not None:
            ended.connect(self._on_auto_batch_ended)
        lost = getattr(worker, "contact_lost", None)
        if lost is not None:
            lost.connect(self._on_contact_lost)
        worker.screen_ready.connect(self._on_screen_ready)
        worker.busy.connect(self._on_busy_changed)
        worker.failed.connect(self._on_worker_failed)
        worker.message.connect(self.message)

        self.apply_theme(True)
        self._paint_controls()

    def _make_combo(self, choices: tuple[str, ...], kind: str) -> QComboBox:
        combo = QComboBox()
        combo.addItems(choices)
        combo.currentTextChanged.connect(lambda text, k=kind: self._on_setting_changed(k, text))
        return combo

    # ---- Public interface expected by MetersPage & MainWindow -----------------------------

    def set_status(self, slot: dict | None, me_pid: int) -> None:
        self._status = instrument_view(slot, me_pid) if slot is not None else None
        self._reason = None
        if slot is not None:
            if slot.get("state") == "error":
                self._reason = slot.get("error") or "not connected"
                self._on_contact_lost()
            elif slot.get("retiring"):
                self._reason = "this instrument is being removed"
            elif self._status is not None and not self._status.can_use_scope:
                self._reason = self._status.reason or self._status.text
        self._paint_status()
        self._paint_controls()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        bg, fg = _PLOT_THEMES[self._dark]
        self.sweep_plot.setBackground(bg)
        for axis_name, colour in (("bottom", fg), ("left", colours.text("ch1", self._dark)),
                                  ("right", colours.text("ch2", self._dark))):
            ax = self.sweep_plot.getAxis(axis_name)
            ax.setPen(fg)
            ax.setTextPen(colour)
        self._primary_curve.setPen(pg.mkPen(colours.trace("ch1", self._dark), width=2))
        self._primary_curve.setSymbolBrush(colours.trace("ch1", self._dark))
        self._secondary_curve.setPen(pg.mkPen(colours.trace("ch2", self._dark), width=2))
        self._secondary_curve.setSymbolBrush(colours.trace("ch2", self._dark))

        self.run_sweep_button.setStyleSheet(capture_style(self._dark))
        self.live_button.setStyleSheet(live_style(self._dark) if self._polling else "")
        self.status_row.apply_theme(self._dark)
        self._paint_status()
        self._paint_readout_badge()
        self._restyle_batch_verdicts()

    def capture_in_progress(self) -> bool:
        return bool(self._busy or self._auto_batch_active)

    def shutdown(self) -> bool:
        self.stop_polling()
        if self._auto_batch_active:
            self._auto_batch_active = False
            self.worker.stop_auto_batch()
        if hasattr(self.worker, "shutdown"):
            return bool(self.worker.shutdown())
        return True

    def ask_release(self) -> None:
        self.worker.ask_release()

    def override(self) -> None:
        self.worker.override()

    def start_polling(self, interval_s: float = 0.5) -> None:
        self._polling = True
        with QSignalBlocker(self.live_button):
            self.live_button.setChecked(True)
        self.live_button.setStyleSheet(live_style(self._dark))
        self.worker.poll_readings(interval_s)

    def stop_polling(self) -> None:
        self._polling = False
        with QSignalBlocker(self.live_button):
            self.live_button.setChecked(False)
        self.live_button.setStyleSheet("")
        self.worker.stop_polling()

    def is_polling(self) -> bool:
        return self._polling

    # ---- UI actions -----------------------------------------------------------------------

    def _clear_error(self) -> None:
        self.last_failure = None
        if not self._busy:
            self.status_row.clear()

    @Slot()
    def _on_read_clicked(self) -> None:
        self._clear_error()
        self._busy_text = "Reading OpenLCR…"
        self.worker.read_once()
        self.worker.read_config()

    @Slot(bool)
    def _on_live_toggled(self, checked: bool) -> None:
        if checked:
            self._clear_error()
            self.start_polling()
        else:
            self.stop_polling()

    @Slot()
    def _on_screen_clicked(self) -> None:
        self._clear_error()
        self._busy_text = "Capturing OpenLCR screen…"
        self.worker.capture_screen()

    def _on_setting_changed(self, kind: str, value: object) -> None:
        self._clear_error()
        self._busy_text = f"Setting {kind}…"
        self.worker.apply_setting(kind, value)

    @Slot()
    def _on_auto_all_clicked(self) -> None:
        self._clear_error()
        self._busy_text = "Setting all parameters to AUTO…"
        self.worker.auto_all()

    @Slot()
    def _on_run_sweep_clicked(self) -> None:
        freqs = [hz for hz, cb in self.freq_checks.items() if cb.isChecked()]
        if not freqs:
            msg = "Select at least one frequency for the sweep"
            self.last_failure = msg
            self.status_row.show_error(msg)
            self.message.emit(msg)
            return
        level = self.level_combo.currentText()
        bias = _BIAS_TO_ARG.get(self.bias_combo.currentText(), self.bias_combo.currentText())
        if str(bias) in ("1", "ON") and str(level).strip().startswith("0.6"):
            msg = "DC bias cannot be combined with 0.6 V AC level (choose 0.3 V or 0.1 V, or turn DC Bias OFF)"
            self.last_failure = msg
            self.status_row.show_error(msg)
            self.message.emit(msg)
            return
        self._clear_error()
        self._sweep_points.clear()
        self._sweep_zoomed = False
        self._last_sweep = None
        self.sweep_table.setRowCount(0)
        self._primary_curve.setData([], [])
        self._secondary_curve.setData([], [])
        self.save_sweep_button.setEnabled(False)
        self.export_sweep_button.setEnabled(False)
        self._busy_text = "Running frequency sweep…"
        self._sweeping = True
        params = {
            "freqs": freqs,
            "func": self.func_combo.currentText(),
            "sec": self.sec_combo.currentText(),
            "circuit": self.circuit_combo.currentText(),
            "level": level,
            "speed": self.speed_combo.currentText(),
            "bias": bias,
            "preserve": self.preserve_check.isChecked(),
            "name": self.sweep_name_edit.text().strip() or "LCR sweep",
        }
        self.worker.start_sweep(params)

    @Slot()
    def _on_save_sweep_clicked(self) -> None:
        if self._last_sweep is None:
            return
        name = self.sweep_name_edit.text().strip() or self._last_sweep.name or "LCR sweep"
        try:
            rec = self.library.save_lcr_sweep(
                self._last_sweep,
                name=name,
                instrument=self.instrument_id,
            )
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self.sweep_saved.emit(rec)
        self.message.emit(f"Saved LCR sweep '{rec.name}' to library")

    @Slot()
    def _on_export_sweep_clicked(self) -> None:
        if self._last_sweep is None:
            return
        name = self.sweep_name_edit.text().strip() or self._last_sweep.name or "LCR sweep"
        target_dir = self._resolved_reports_dir()
        try:
            folder = export_report(
                [],
                name=name,
                sections={},
                reports_dir=target_dir,
                lcr_sweeps=[self._last_sweep],
            )
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self.message.emit(f"Exported sweep report to {folder}")

    def _build_batch_params(self) -> dict | None:
        sec_max_raw = self.sec_max_edit.text().strip()
        sec_max: float | None = None
        secondary = self.sec_combo.currentText().strip().upper()
        if sec_max_raw:
            try:
                sec_max = float(sec_max_raw)
                if not math.isfinite(sec_max):
                    raise ValueError
            except ValueError:
                self._show_error(f"Invalid Sec Max value: {sec_max_raw!r}")
                return None
            if secondary == "AUTO":
                self._show_error("Sec Max needs one quantity: choose ESR, D, Q, THETA or X at Secondary")
                return None
        try:
            unit, scale = meter_unit(self.unit_combo.currentText().strip() or "Ohm")
        except ValueError as exc:
            self._show_error(str(exc))
            return None
        if not self.nominal_spin.value():
            self._show_error("Nominal is 0: enter the value of the part, with a unit that suits it")
            return None
        return {
            "nominal": self.nominal_spin.value() * scale,
            "unit": unit,
            "param": self.param_combo.currentText(),
            "tol_pct": self.tol_spin.value(),
            "sec_max": sec_max,
            "sec_param": None if sec_max is None else secondary,
            "name": self.batch_name_edit.text().strip() or "LCR batch",
            "batch_no": self._batch_no,
        }

    def _paint_sec_max(self, *_a) -> None:
        """What Sec Max is a limit of: the secondary value the meter is set to."""
        secondary = self.sec_combo.currentText().strip().upper()
        unit = {"ESR": "Ohm", "X": "Ohm", "THETA": "deg"}.get(secondary, "")
        self.sec_max_unit.setText("" if secondary == "AUTO" else f"{unit} {secondary}".strip())

    def _params_to_go_on(self) -> dict | None:
        """The parameters for the next part, or None: with an error on screen, or because the parts so far belong to
        other limits and are not to be given up."""
        params = self._build_batch_params()
        if params is None or self._last_batch is None or not self._last_batch.rows:
            return params
        if batch_params(params)[0] == self._last_batch.spec:
            return params
        n = len(self._last_batch.rows)
        parts = "The part measured so far belongs" if n == 1 else f"The {n} parts measured so far belong"
        answer = QMessageBox.question(
            self, "New batch?",
            f"The limits have changed. {parts} to the old ones, and the next part starts a new batch.\n\n"
            "Save puts the old batch into the Library first. Discard drops it. Cancel measures nothing.",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if answer not in (QMessageBox.StandardButton.Save, QMessageBox.StandardButton.Discard):
            return None
        if answer == QMessageBox.StandardButton.Save and not self._save_batch(self._last_batch.name):
            return None
        self._start_over()
        return {**params, "batch_no": self._batch_no}

    @Slot()
    def _on_record_part_clicked(self) -> None:
        params = self._params_to_go_on()
        if params is None:
            return
        self._clear_error()
        self._busy_text = "Recording part…"
        self.worker.record_batch_manual(params)

    @Slot(bool)
    def _on_auto_batch_clicked(self, checked: bool) -> None:
        if checked:
            params = self._params_to_go_on()
            if params is None:
                with QSignalBlocker(self.auto_batch_button):
                    self.auto_batch_button.setChecked(False)
                return
            self._clear_error()
            self._auto_batch_active = True
            self.auto_batch_button.setText("Stop Auto-Stab")
            self._paint_controls()
            self._busy_text = "Auto-batch waiting for parts…"
            gen = self.worker.start_auto_batch(params)
            self._auto_batch_gen = gen if isinstance(gen, int) else None
        else:
            self._auto_batch_active = False
            self.auto_batch_button.setText("Auto-Stab")
            self.worker.stop_auto_batch()
            self._paint_controls()

    @Slot(int)
    def _on_auto_batch_ended(self, gen: int) -> None:
        """The worker's auto-batch run stopped on its own (no meter, a failure): Auto-Stab goes back up. A run
        that ended because Stop was pressed, or that a newer run replaced, changes nothing here."""
        if not self._auto_batch_active or (self._auto_batch_gen is not None and gen != self._auto_batch_gen):
            return
        self._auto_batch_active = False
        with QSignalBlocker(self.auto_batch_button):
            self.auto_batch_button.setChecked(False)
        self.auto_batch_button.setText("Auto-Stab")
        if not self._busy:
            self._busy_text = ""
        self._paint_controls()

    @Slot()
    def _on_clear_batch_clicked(self) -> None:
        if self._auto_batch_active:
            self._auto_batch_active = False
            with QSignalBlocker(self.auto_batch_button):
                self.auto_batch_button.setChecked(False)
            self.auto_batch_button.setText("Auto-Stab")
            self._paint_controls()
        self.worker.reset_batch()
        self._start_over()

    def _start_over(self) -> None:
        self._batch_no += 1                     # a part of the old batch that is still being measured is not shown
        self._last_batch = None
        self.batch_table.setRowCount(0)
        self.batch_badge.setText("0 PASS · 0 FAIL · 0 OPEN")
        self.save_batch_button.setEnabled(False)
        self.export_batch_button.setEnabled(False)

    @Slot()
    def _on_save_batch_clicked(self) -> None:
        if self._last_batch is not None and self._last_batch.rows:
            self._save_batch(self.batch_name_edit.text().strip() or self._last_batch.name)

    def _save_batch(self, name: str) -> bool:
        name = name or "LCR batch"
        try:
            rec = self.library.save_lcr_batch(
                self._last_batch,
                name=name,
                instrument=self.instrument_id,
            )
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return False
        self.batch_saved.emit(rec)
        self.message.emit(f"Saved LCR batch '{rec.name}' to library")
        return True

    @Slot()
    def _on_export_batch_clicked(self) -> None:
        if self._last_batch is None or not self._last_batch.rows:
            return
        name = self.batch_name_edit.text().strip() or self._last_batch.name or "LCR batch"
        target_dir = self._resolved_reports_dir()
        try:
            folder = export_report(
                [],
                name=name,
                sections={},
                reports_dir=target_dir,
                lcr_batches=[self._last_batch],
            )
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self.message.emit(f"Exported batch report to {folder}")

    def _resolved_reports_dir(self) -> Path:
        if self.reports_dir is not None:
            return self.reports_dir
        return self.library.dir.parent / "reports"

    # ---- Worker signal handlers -----------------------------------------------------------

    @Slot(object)
    def _on_identity_ready(self, ident: LcrIdentity) -> None:
        serial = f" · S/N {ident.serial}" if ident.serial and ident.serial != "0" else ""
        self.identity_label.setText(f"{ident.vendor} {ident.model} · {ident.firmware}{serial}")

    @Slot(object)
    def _on_reading_ready(self, reading: LcrReading) -> None:
        self.last_failure = None
        if not self._busy:
            self.status_row.clear()
        self._last_reading, self._reading_old = reading, False
        if reading.is_open or reading.value is None:
            self.primary_readout_label.setText(f"{reading.param}: OPEN")
        else:
            self.primary_readout_label.setText(f"{reading.param} = {_fmt_value(reading.value, reading.unit)}")

        if reading.sec_value is None:
            self.secondary_readout_label.setText(f"{reading.sec_param}: –")
        else:
            self.secondary_readout_label.setText(
                f"{reading.sec_param}: {_fmt_value(reading.sec_value, reading.sec_unit)}"
            )

        z_txt = _fmt_value(reading.z_ohm, "Ohm")
        theta_txt = "–" if reading.theta_deg is None else f"{reading.theta_deg:.2f}°"
        self.impedance_readout_label.setText(f"|Z|: {z_txt}   θ: {theta_txt}")
        self.freq_readout_label.setText(f"Freq: {_fmt_value(float(reading.freq_hz), 'Hz')}")
        self._paint_readout_badge()
        self.reading_updated.emit(reading)

    @Slot()
    def _on_contact_lost(self) -> None:
        """The values on screen are the last ones, not present ones: say so."""
        self.reading_lost.emit()
        if self._last_reading is None or self._reading_old:
            return
        self._reading_old = True
        self.primary_readout_label.setText(f"Last: {self.primary_readout_label.text()}")
        self._paint_readout_badge()

    @Slot(object)
    def _on_config_ready(self, cfg: LcrConfig) -> None:
        freq_tok = "AUTO" if cfg.freq_auto else _FREQ_HZ_TO_TOKEN.get(cfg.freq_hz, str(cfg.freq_hz))
        level_tok = "AUTO" if cfg.level_auto else f"{cfg.level_v:g}"
        bias_tok = "AUTO" if cfg.bias_auto else ("ON" if cfg.bias else "OFF")

        pairs = (
            (self.freq_combo, freq_tok),
            (self.level_combo, level_tok),
            (self.func_combo, cfg.func.upper()),
            (self.sec_combo, cfg.sec.upper()),
            (self.circuit_combo, cfg.circuit.upper()),
            (self.speed_combo, cfg.speed.upper()),
            (self.range_combo, cfg.range_mode.upper()),
            (self.bias_combo, bias_tok),
        )
        for combo, target in pairs:
            with QSignalBlocker(combo):
                if combo.findText(target) < 0:
                    combo.addItem(target)
                combo.setCurrentText(target)
        self._paint_sec_max()

    @Slot(object)
    def _on_sweep_point(self, pt: SweepPoint) -> None:
        self._sweep_points.append(pt)
        self._append_sweep_row(pt)
        self._refresh_sweep_plot(self._sweep_points)

    @Slot(object)
    def _on_sweep_finished(self, res: SweepResult) -> None:
        self._last_sweep = res
        self._sweep_points = list(res.points)
        self.sweep_table.setRowCount(0)
        for pt in self._sweep_points:
            self._append_sweep_row(pt)
        self._refresh_sweep_plot(self._sweep_points)
        has_points = bool(res.points)
        self.save_sweep_button.setEnabled(has_points)
        self.export_sweep_button.setEnabled(has_points)

    @Slot(object, int)
    def _on_batch_finished(self, res: BatchResult, batch_no: int) -> None:
        if batch_no != self._batch_no:
            return                              # of a batch that was cleared meanwhile
        shown = self._last_batch.rows if self._last_batch is not None else ()
        self._last_batch = res
        if res.rows[:len(shown)] != shown or self.batch_table.rowCount() != len(shown):
            shown = ()
            self.batch_table.setRowCount(0)
        for row in res.rows[len(shown):]:
            self._append_batch_row(row)
        self.batch_badge.setText(f"{res.pass_count} PASS · {res.fail_count} FAIL · {res.open_count} OPEN")
        has_rows = bool(res.rows)
        self.save_batch_button.setEnabled(has_rows)
        self.export_batch_button.setEnabled(has_rows)

    @Slot(bytes)
    def _on_screen_ready(self, bmp: bytes) -> None:
        try:
            saved_path = self.library.save_screenshot(
                bmp,
                name=f"{self.instrument_id}-screen",
                ext=".bmp",
            )
        except Exception as exc:  # noqa: BLE001
            self._show_error(str(exc))
            return
        self.message.emit(f"Saved OpenLCR screen BMP to {saved_path}")

    @Slot(bool)
    def _on_busy_changed(self, busy: bool) -> None:
        self._busy = bool(busy)
        if self._busy:
            self.status_row.show_busy(self._busy_text or "Working…")
            if self._auto_batch_active or self._sweeping:     # the worker reads no live values during these
                self.reading_lost.emit()
        else:
            self._sweeping = False
            # Another job finishing - one queued ahead of the auto batch, say - says nothing about the auto
            # batch; only auto_batch_ended takes Auto-Stab down (review finding 10)
            if not self._auto_batch_active:
                self._busy_text = ""
            if self.last_failure:
                self.status_row.show_error(self.last_failure)
            else:
                self.status_row.clear()
        self._paint_controls()

    @Slot(str)
    def _on_worker_failed(self, text: str) -> None:
        self.reading_lost.emit()            # a reading that failed (a working one takes the mark off again)
        self._show_error(text)

    # ---- Rendering helpers ----------------------------------------------------------------

    def _show_error(self, text: str) -> None:
        self.last_failure = text
        self.status_row.show_error(text)
        self.message.emit(text)

    def _append_sweep_row(self, pt: SweepPoint) -> None:
        r = self.sweep_table.rowCount()
        self.sweep_table.insertRow(r)
        vals = (
            str(pt.freq_hz),
            pt.state,
            _fmt_value(pt.value, pt.unit),
            _fmt_value(pt.sec_value, pt.sec_unit),
            _fmt_num(pt.z_ohm),
            _fmt_num(pt.theta_deg),
        )
        for col, txt in enumerate(vals):
            self.sweep_table.setItem(r, col, QTableWidgetItem(txt))

    def _refresh_sweep_plot(self, points: list[SweepPoint]) -> None:
        main, second = main_quantity(points), main_quantity(points, secondary=True)
        of_main = [p for p in points if (p.param, p.unit) == main]          # the table has them all, with their units
        of_second = [p for p in points if (p.sec_param, p.sec_unit) == second]
        px = [float(p.freq_hz) for p in of_main if p.freq_hz > 0 and p.value is not None and math.isfinite(p.value)]
        py = [float(p.value) for p in of_main if p.freq_hz > 0 and p.value is not None and math.isfinite(p.value)]
        sx = [
            float(p.freq_hz)
            for p in of_second
            if p.freq_hz > 0 and p.sec_value is not None and math.isfinite(p.sec_value)
        ]
        sy = [
            float(p.sec_value)
            for p in of_second
            if p.freq_hz > 0 and p.sec_value is not None and math.isfinite(p.sec_value)
        ]
        self._primary_curve.setData(px, py)
        self._secondary_curve.setData(sx, sy)
        if points:
            p_param, p_unit = main[0] or "Primary", main[1]
            self.sweep_plot.setLabel("left", f"{p_param} ({p_unit})" if p_unit else p_param)
        s_param, s_unit = second
        right = self.sweep_plot.getAxis("right")
        right.setStyle(showValues=bool(sx))
        right.setLabel((f"{s_param} ({s_unit})" if s_unit else s_param or "Secondary") if sx else "")
        if (px or sx) and not self._sweep_zoomed:       # (both: with AUTO the two need not have the same frequencies)
            self.sweep_plot.setXRange(math.log10(min(px + sx)), math.log10(max(px + sx)), padding=0.03)

    def _sync_secondary_view(self) -> None:
        main = self.sweep_plot.getPlotItem().vb
        self._secondary_view.setGeometry(main.sceneBoundingRect())
        self._secondary_view.linkedViewChanged(main, self._secondary_view.XAxis)

    def _append_batch_row(self, row: BatchRow) -> None:
        r = self.batch_table.rowCount()
        self.batch_table.insertRow(r)
        sec_txt = (
            "–"
            if row.sec_value is None
            else f"{row.sec_param}={_fmt_value(row.sec_value, row.sec_unit)}"
        )
        cells = (
            row.label,
            _fmt_value(row.value, row.unit),
            sec_txt,
            row.verdict,
            row.reason,
        )
        for col, txt in enumerate(cells):
            item = QTableWidgetItem(txt)
            if col == 3:
                self._style_verdict_item(item, row.verdict)
            self.batch_table.setItem(r, col, item)

    def _style_verdict_item(self, item: QTableWidgetItem, verdict: str) -> None:
        fg, bg = _verdict_colours(verdict, self._dark)
        item.setForeground(QBrush(QColor(fg)))
        item.setBackground(QBrush(QColor(bg)))
        font = item.font()
        font.setBold(True)
        item.setFont(font)

    def _restyle_batch_verdicts(self) -> None:
        for r in range(self.batch_table.rowCount()):
            item = self.batch_table.item(r, 3)
            if item is not None:
                self._style_verdict_item(item, item.text())

    def _paint_readout_badge(self) -> None:
        if self._last_reading is None:
            self.state_badge.setText("IDLE")
            self.state_badge.setStyleSheet(f"color: {colours.muted(self._dark)};")
            return
        if self._reading_old:
            self.state_badge.setText("NO CONTACT")
            self.state_badge.setStyleSheet(colours.style("amber", self._dark))
        elif self._last_reading.is_open:
            self.state_badge.setText("OPEN")
            self.state_badge.setStyleSheet(colours.style("amber", self._dark))
        elif self._last_reading.is_stable:
            self.state_badge.setText("STABLE")
            self.state_badge.setStyleSheet(colours.style("green", self._dark))
        else:
            self.state_badge.setText(self._last_reading.state.upper())
            self.state_badge.setStyleSheet(f"color: {colours.muted(self._dark)};")

    def _paint_status(self) -> None:
        colour = self._status.color if self._status is not None else "green"
        self.status_label.setText(self._status.text if self._status is not None else "")
        self.status_label.setStyleSheet(colours.style(colour, self._dark))
        self.status_label.setVisible(colour != "green")

    def _paint_controls(self) -> None:
        blocked = self._reason is not None
        if blocked and self._polling:
            self.stop_polling()
        free = (not self._busy) and (not blocked)
        widgets = (
            self.live_button,
            self.screen_button,
            self.freq_combo,
            self.level_combo,
            self.func_combo,
            self.sec_combo,
            self.circuit_combo,
            self.speed_combo,
            self.range_combo,
            self.bias_combo,
            self.auto_all_button,
            self.run_sweep_button,
            self.record_part_button,
        )
        for w in widgets:
            w.setEnabled(free)
            if blocked and self._reason:
                w.setToolTip(self._reason)
        self.refresh_button.setEnabled(not self._busy)
        self.auto_batch_button.setEnabled(free or self._auto_batch_active)
        # Auto-Stab took a copy of the limits: a change would show a limit that no part is judged against
        for w in (self.nominal_spin, self.unit_combo, self.param_combo, self.tol_spin, self.sec_max_edit):
            w.setEnabled(not self._auto_batch_active)

    def bench_summary(self) -> str:
        """Compact summary for the bench lane in Waveforms -> All instruments."""
        reading = self._last_reading
        if reading is None:
            return "Scalar LCR meter — open in Meters tab"
        if reading.is_open:
            return f"OPEN · {reading.freq_hz:g} Hz"
        prim = _fmt_value(reading.value, reading.unit)
        sec = _fmt_value(reading.sec_value, reading.sec_unit)
        return f"{reading.param} {prim} · {reading.sec_param} {sec} · {reading.freq_hz:g} Hz"
