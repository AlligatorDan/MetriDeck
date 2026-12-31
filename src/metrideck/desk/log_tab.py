"""The Log tab: what to log, how often, when to stop, and what the log has said so far.

The tab owns no thread and talks to no instrument: it builds a `LogDefinition` and hands it to
`LogWorker`, then shows what the worker's `snapshot()` holds. That split is what keeps it honest under
pressure - the worker keeps one row and a hundred notices however long this window is busy, so a stalled
GUI costs the log nothing and the view never has to catch up on anything it cannot show.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit,
                               QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from ..auxio.profile import CAPABILITY, IoProfile
from ..datalog.definition import LogDefinition, ReadingRef, TriggerRule, validate
from ..datalog.parquet import export_log_parquet, parquet_available
from ..instruments.models import get_model
from .. import colours
from ..config import DeskConfig
from ..records.library import Library
from .capture_tab import capture_style
from .io_rows import unit_shown
from .log_worker import LogWorker
from ..quantities import reading_label

log = logging.getLogger("metrideck.desk")

MIN_INTERVAL_S = 0.2
MAX_INTERVAL_S = 86_400.0             # the widest the desk goes: a row a day
INTERVAL_PLACES = 2                   # what its field can enter, and so what a preset may ask for
MIN_DURATION_S = 0.1
MAX_DURATION_S = 30 * 86_400.0        # a month: the CLI takes any duration, the desk says where it stops
DURATION_PLACES = 1
MAX_ROWS = 10_000_000
MAX_WAVEFORM_ROWS = 1_000_000
MAX_VIEW_ROWS = 200                   # the rows the tab keeps: the log's own CSV has every one of them
MAX_VIEW_NOTICES = 500                # the notices the tab keeps: the log's journal has the rest
DRAIN_MS = 100                        # at most ten looks at the log a second, however fast its rows are
STOP_MANUAL, STOP_DURATION, STOP_ROWS, STOP_BOTH = range(4)
STOP_CHOICES = ("Manual (until Stop)", "For a duration", "For a number of rows",
                "Duration or rows, whichever comes first")
PICKER_AT_LEAST = 140                 # pixels: the instruments' names, and four readings of each
NO_WAVEFORM = "no waveforms"
COMPARE = ((">", "gt"), ("<", "lt"), ("outside", "outside"))     # what a trigger can ask of a number
IS = (("is", "is"),)                                              # ... and of a value that has a name


def _number(value: float) -> str:
    """A cadence in the words it was written in: 7776000.0 as 7776000, a third as 0.333333. `%g` would turn
    the first into an exponent, which is not how anybody writes a duration."""
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.6f}".rstrip("0")


def _field_refusal(what: str, value: float | int, low: float, high: float, places: int | None) -> str | None:
    """Why the Log tab cannot show `value` in its `<what>` field, or None when it can. Outside the field's
    range a spin box moves the number in silence; with more decimals than the field shows it rounds it. Either
    way the desk would log something other than the preset that was loaded, and say nothing about it."""
    if not low <= value <= high:
        return (f"its {what} of {_number(value)} is outside what the desk can set "
                f"({_number(low)} to {_number(high)})")
    if places is not None and round(float(value), places) != float(value):
        return (f"its {what} of {_number(value)} has more decimals than the desk can enter "
                f"({places})")
    return None


def preset_refusals(definition: LogDefinition, connected: set[str],
                    models: dict[str, str] | None = None,
                    places: Mapping[str, Mapping[str, int]] | None = None) -> list[str]:
    """Why the desk cannot log this preset as it stands, in words: every value its fields cannot hold, and
    every reading that names an instrument the service does not know. Empty means the desk can show all of it.
    `places`: of every reading whose values have names, these (`IoProfile.places`).

    A preset is a thing the CLI, another person or last week's desk wrote, and `LogDefinition` allows more
    than these spin boxes do: any duration, any interval from 0.2 s. Loading one that does not fit and letting
    the widgets squeeze it - a 48-hour log becoming a 24-hour one, a two-hour cadence becoming an hourly one -
    writes a log that is not the one the file asked for, and the person pressing Start has no idea. The same
    goes for a reading whose instrument is not connected: ticking the ones that are there would start a log
    with a column missing. So the whole preset is refused, with every reason named."""
    out = [_r for _r in (
        _field_refusal("interval", definition.interval_s, MIN_INTERVAL_S, MAX_INTERVAL_S, INTERVAL_PLACES),
        None if definition.duration_s is None else
        _field_refusal("duration", definition.duration_s, MIN_DURATION_S, MAX_DURATION_S, DURATION_PLACES),
        None if definition.max_rows is None else
        _field_refusal("row count", definition.max_rows, 1, MAX_ROWS, None),
        None if definition.waveform_every is None else
        _field_refusal("waveform row count", definition.waveform_every, 1, MAX_WAVEFORM_ROWS, None),
    ) if _r is not None]
    missing = sorted(str(ref) for ref in definition.readings if str(ref) not in connected)
    if missing:
        out.append("these readings name an instrument that is not connected: " + ", ".join(missing)
                   + " - connect it, or take it out of the preset")
    if models is not None:
        for rule in definition.triggers:
            target = rule.capture_instrument
            if target is not None and rule.action in ("capture", "both"):
                model = models.get(target)
                desc = get_model(model) if model is not None else None
                if desc is not None and not desc.captures:
                    out.append(f"trigger capture target {target!r} ({desc.display_name}) does not support waveform captures")
    for rule in definition.triggers:
        if str(rule.reading) in connected:
            try:
                rule.with_places((places or {}).get(str(rule.reading)) or {})
            except ValueError as e:
                out.append(str(e))
    return out


class LogTab(QWidget):
    """The log's controls, its rows and its notices."""

    message = Signal(str)
    log_finished = Signal(str)            # this tab's log ended: the Library and the listing should look again

    def __init__(self, library: Library, config: DeskConfig, worker: LogWorker,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.library, self.config = library, config
        self.worker = None                            # set by use_worker, below
        self.reading_checks: dict[str, QCheckBox] = {}
        # the order the readings are logged in, which the picker does not decide: a preset's first reading
        # is the instrument a mixed log takes its waveforms from, and it survives the picker being rebuilt
        self._reading_order: list[str] = []
        self._instruments: list[tuple[str, str]] = []
        self._boards: dict[str, IoProfile] = {}
        self._places: dict[str, dict[str, int]] = {}    # of the readings whose values have names
        self._triggers: list[TriggerRule] = []
        self._last_csv_path: Path | None = None
        self._rows = 0
        self._latest_row: int | None = None
        self._notices: list[str] = []
        self._notices_total = 0                    # notices this log has published, shown or not
        self._last_drain_ms: float | None = None
        self._drain_timer = QTimer(self)           # the next look, when this one was too soon
        self._drain_timer.setSingleShot(True)
        self._drain_timer.timeout.connect(self.drain)

        # ---- what to log ------------------------------------------------------------------------------
        self.name_edit = QLineEdit("Bench log")
        self.name_edit.setPlaceholderText("The log's name, as it appears in the log folder")
        self.picker = QWidget()
        self._picker_layout = QGridLayout(self.picker)
        self._picker_layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.picker)
        scroll.setMinimumHeight(PICKER_AT_LEAST)
        scroll.setMaximumHeight(220)
        self.picker_box = QGroupBox("Readings (from the instruments the service knows)")
        picker_row = QHBoxLayout(self.picker_box)
        picker_row.addWidget(scroll)

        self.interval_spin = QDoubleSpinBox()
        self.interval_spin.setRange(MIN_INTERVAL_S, MAX_INTERVAL_S)
        self.interval_spin.setDecimals(INTERVAL_PLACES)
        self.interval_spin.setSingleStep(0.5)
        self.interval_spin.setValue(1.0)
        self.interval_spin.setSuffix(" s")
        self.interval_spin.setToolTip(f"Every row, at least {MIN_INTERVAL_S} s apart")
        self.stop_combo = QComboBox()
        self.stop_combo.addItems(STOP_CHOICES)
        self.duration_spin = QDoubleSpinBox()
        self.duration_spin.setRange(MIN_DURATION_S, MAX_DURATION_S)
        self.duration_spin.setDecimals(DURATION_PLACES)
        self.duration_spin.setValue(60.0)
        self.duration_spin.setSuffix(" s")
        self.rows_spin = QSpinBox()
        self.rows_spin.setRange(1, MAX_ROWS)
        self.rows_spin.setValue(100)
        self.rows_spin.setSuffix(" rows")
        self.waveform_spin = QSpinBox()
        self.waveform_spin.setRange(0, MAX_WAVEFORM_ROWS)
        self.waveform_spin.setValue(0)
        self.waveform_spin.setSpecialValueText(NO_WAVEFORM)
        self.waveform_spin.setToolTip("Capture a waveform every N rows, into the Library")

        self.start_button = QPushButton("Start")
        self.start_button.setMinimumWidth(84)
        self.start_button.setStyleSheet(capture_style(True))
        self.start_button.clicked.connect(self._on_start)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self._on_stop)
        self.stop_button.setEnabled(False)
        self.save_preset_button = QPushButton("Save preset…")
        self.save_preset_button.clicked.connect(self._save_preset)
        self.load_preset_button = QPushButton("Load preset…")
        self.load_preset_button.clicked.connect(self._load_preset)
        self.stop_combo.currentIndexChanged.connect(self._paint_stop_fields)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)
        top_bar.addWidget(QLabel("Name"))
        top_bar.addWidget(self.name_edit, 1)
        top_bar.addWidget(self.save_preset_button)
        top_bar.addWidget(self.load_preset_button)
        top_bar.addWidget(self.start_button)
        top_bar.addWidget(self.stop_button)

        schedule_row = QHBoxLayout()
        schedule_row.setSpacing(8)
        schedule_row.addWidget(QLabel("Every"))
        schedule_row.addWidget(self.interval_spin)
        schedule_row.addWidget(QLabel("Stop"))
        schedule_row.addWidget(self.stop_combo)
        schedule_row.addWidget(QLabel("for"))
        schedule_row.addWidget(self.duration_spin)
        schedule_row.addWidget(QLabel("or after"))
        schedule_row.addWidget(self.rows_spin)
        schedule_row.addWidget(QLabel("Waveforms"))
        schedule_row.addWidget(self.waveform_spin)
        schedule_row.addStretch(1)

        self.age_label = QLabel()
        self.age_label.setTextFormat(Qt.PlainText)
        self.age_label.setWordWrap(True)
        self.age_label.setStyleSheet(colours.style("muted", True))
        self.age_label.hide()
        self.interval_spin.valueChanged.connect(self._paint_age)

        controls = QVBoxLayout()
        controls.setSpacing(6)
        controls.addLayout(top_bar)
        controls.addLayout(schedule_row)
        controls.addWidget(self.age_label)

        # ---- cross-instrument correlation triggers (P2.4) ----------------------------------------------
        self.triggers_box = QGroupBox("Correlation triggers (optional)")
        self.trigger_reading_combo = QComboBox()
        self.trigger_reading_combo.setToolTip("Reading to watch for threshold crossings")
        self.trigger_reading_combo.currentIndexChanged.connect(self._offer_what_can_be_asked)
        self.trigger_op_combo = QComboBox()
        for label, op in COMPARE:
            self.trigger_op_combo.addItem(label, op)
        self.trigger_op_combo.currentIndexChanged.connect(self._paint_trigger_fields)
        self.trigger_value_combo = QComboBox()
        self.trigger_value_combo.setToolTip("The names in the board's description file")
        self.trigger_threshold_edit = QLineEdit()
        self.trigger_threshold_edit.setPlaceholderText("Threshold (e.g. 5.0)")
        self.trigger_threshold_edit.setMaximumWidth(130)
        self.trigger_high_edit = QLineEdit()
        self.trigger_high_edit.setPlaceholderText("High bound")
        self.trigger_high_edit.setMaximumWidth(110)
        self.trigger_action_combo = QComboBox()
        for label, act in (("Bookmark & capture", "both"), ("Bookmark only", "bookmark"),
                           ("Capture only", "capture")):
            self.trigger_action_combo.addItem(label, act)
        self.trigger_action_combo.currentIndexChanged.connect(self._paint_trigger_fields)
        self.trigger_target_combo = QComboBox()
        self.trigger_target_combo.setToolTip("Waveform instrument to trigger when action includes capture")
        self.add_trigger_button = QPushButton("Add trigger")
        self.add_trigger_button.clicked.connect(self._on_add_trigger)
        self.remove_trigger_button = QPushButton("Remove")
        self.remove_trigger_button.clicked.connect(self._on_remove_trigger)
        self.triggers_list = QListWidget()
        self.triggers_list.setMaximumHeight(72)
        self.triggers_list.currentRowChanged.connect(self._paint_trigger_fields)

        trig_row = QHBoxLayout()
        trig_row.addWidget(self.trigger_reading_combo, 2)
        trig_row.addWidget(self.trigger_op_combo)
        trig_row.addWidget(self.trigger_value_combo)
        trig_row.addWidget(self.trigger_threshold_edit)
        trig_row.addWidget(self.trigger_high_edit)
        trig_row.addWidget(self.trigger_action_combo)
        trig_row.addWidget(self.trigger_target_combo)
        trig_row.addWidget(self.add_trigger_button)
        trig_row.addWidget(self.remove_trigger_button)
        trig_lay = QVBoxLayout(self.triggers_box)
        trig_lay.setContentsMargins(6, 6, 6, 6)
        trig_lay.setSpacing(4)
        trig_lay.addLayout(trig_row)
        trig_lay.addWidget(self.triggers_list)

        # ---- what the log says -------------------------------------------------------------------------
        self.rows_label = QLabel("0 rows")
        self.elapsed_label = QLabel("0.0 s")
        self.export_parquet_button = QPushButton("Export Parquet…")
        self.export_parquet_button.setToolTip(
            "Export the finished log CSV and metadata sidecar to Apache Parquet (requires metrideck[parquet])"
        )
        self.export_parquet_button.clicked.connect(self._on_export_parquet)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(("Time", "Readings"))
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.notice_view = QPlainTextEdit()
        self.notice_view.setReadOnly(True)
        self.notice_view.setLineWrapMode(QPlainTextEdit.NoWrap)

        status = QHBoxLayout()
        status.addWidget(self.rows_label)
        status.addWidget(self.elapsed_label)
        status.addStretch(1)
        status.addWidget(self.export_parquet_button)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lay.addLayout(controls)
        lay.addWidget(self.picker_box)
        lay.addWidget(self.triggers_box)
        lay.addLayout(status)
        lay.addWidget(self.table, 3)
        lay.addWidget(QLabel("Notices"))
        lay.addWidget(self.notice_view, 2)
        self.use_worker(worker)                       # before any painting: that asks if a log is running
        self._paint_stop_fields()
        self._paint_running()

    def apply_theme(self, dark: bool) -> None:
        self.start_button.setStyleSheet(capture_style(dark))
        self.age_label.setStyleSheet(colours.style("muted", dark))

    def use_worker(self, worker) -> None:
        """Listen to a log worker - this one, or another one in its place. Connections are made here and
        nowhere else, so anything that swaps a worker out (a test, or a window rebuilding its log) rewires
        the tab's whole view in one call rather than leaving the old worker half-heard."""
        if getattr(self, "worker", None) is not None:
            self.worker.pending.disconnect(self._on_pending)
            self.worker.finished.disconnect(self._on_finished)
        self.worker = worker
        self.worker.pending.connect(self._on_pending)
        self.worker.finished.connect(self._on_finished)

    # ---- what can be logged ------------------------------------------------------------------------------

    def set_instruments(self, instruments: list[tuple[str, str]],
                        boards: Mapping[str, IoProfile] | None = None) -> None:
        """The instruments to offer readings for, as (id, model): what the service says it has. Every
        reading comes from `MODELS[model].readings`, so the tab can only ask for what a model has.
        `boards`: the descriptions of the I/O boards among them. One without is not offered."""
        boards = dict(boards or {})
        if (instruments, boards) == (self._instruments, self._boards):
            return
        self._instruments, self._boards = list(instruments), boards
        checked = {key: box.isChecked() for key, box in self.reading_checks.items()}
        while self._picker_layout.count():
            item = self._picker_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.reading_checks, self._places = {}, {}
        described = [(ident, boards[ident] if ident in boards else self._with_readings(model))
                     for ident, model in self._instruments]
        names = [description.display_name for _ident, description in described if description is not None]
        for column, (ident, description) in enumerate(described):
            if description is None:
                continue
            # the model's name, and the id only where two offered instruments would otherwise share a name
            header = description.display_name
            if names.count(header) > 1:
                header = f"{header} ({ident})"
            self._picker_layout.addWidget(QLabel(header), 0, column)
            board = description if isinstance(description, IoProfile) else None
            readings = description.readings if board is None else (*board.outputs, *board.inputs)
            multimeter = "primary" if board is None and description.has_multimeter else None
            for row, reading in enumerate(readings, start=1):
                key = f"{ident}:{reading}"        # the key is the reading's own name: presets and CSVs use it
                box = QCheckBox("Multimeter" if reading == multimeter else reading_label(reading))
                if reading == multimeter:
                    box.setToolTip("Only while the instrument is a multimeter. Its other readings are only there "
                                   "while it is an oscilloscope.")
                if board is not None:
                    self._describe(box, key, board, reading)
                box.setChecked(checked.get(key, False))
                box.toggled.connect(self._paint_age)
                self._picker_layout.addWidget(box, row, column)
                self.reading_checks[key] = box
        self._reading_order = [key for key in self._reading_order if key in self.reading_checks] + [
            key for key in self.reading_checks if key not in self._reading_order]
        self._refresh_trigger_combos()
        self._paint_picker()
        self._paint_age()

    @staticmethod
    def _with_readings(model: str):
        """The model's description; None for an I/O board, whose readings are in its file."""
        description = get_model(model)
        return None if description is None or CAPABILITY in description.capabilities else description

    def _describe(self, box: QCheckBox, key: str, board: IoProfile, channel: str) -> None:
        places, unit = board.places(channel), board.channel(channel).unit
        if places:
            self._places[key] = places
            box.setToolTip("In the log: " + ", ".join(f"{name} = {place}" for name, place in places.items()))
        elif unit:
            box.setToolTip(f"In {unit_shown(unit)}")

    def _paint_age(self, *_a) -> None:
        """Which of the ticked boards are asked for their values less often than there is a row."""
        ticked = {key.partition(":")[0] for key, box in self.reading_checks.items() if box.isChecked()}
        old = [f"{ident}: its values can be {board.settings.poll_s:g} s old (poll_s in its file), so faster rows may repeat "
               "the last one." for ident, board in self._boards.items()
               if ident in ticked and board.is_asked and board.settings.poll_s > self.interval_spin.value()]
        self.age_label.setText("\n".join(old))
        self.age_label.setVisible(bool(old))

    def _refresh_trigger_combos(self) -> None:
        """Keep the trigger reading and capture-target dropdowns aligned with offered instruments."""
        prev_reading = self.trigger_reading_combo.currentData()
        self.trigger_reading_combo.blockSignals(True)           # (one look at the end, not one for every item)
        self.trigger_reading_combo.clear()
        for key in self._reading_order:
            self.trigger_reading_combo.addItem(key, key)
        if prev_reading is not None:
            idx = self.trigger_reading_combo.findData(prev_reading)
            if idx >= 0:
                self.trigger_reading_combo.setCurrentIndex(idx)
        self.trigger_reading_combo.blockSignals(False)

        prev_target = self.trigger_target_combo.currentData()
        self.trigger_target_combo.clear()
        self.trigger_target_combo.addItem("Auto (scope)", None)
        for ident, model in self._instruments:
            desc = get_model(model)
            if desc is not None and desc.captures:
                self.trigger_target_combo.addItem(f"{desc.display_name} ({ident})", ident)
        if prev_target is not None:
            idx = self.trigger_target_combo.findData(prev_target)
            if idx >= 0:
                self.trigger_target_combo.setCurrentIndex(idx)
        self._offer_what_can_be_asked()

    def _offer_what_can_be_asked(self, *_a) -> None:
        """Of the chosen reading: "is" with its names, or the comparisons. What was chosen stays, if it can."""
        names = list(self._places.get(self.trigger_reading_combo.currentData(), ()))
        for combo, items in ((self.trigger_op_combo, IS if names else COMPARE),
                             (self.trigger_value_combo, [(name, name) for name in names])):
            before = combo.currentData()
            combo.clear()
            for label, data in items:
                combo.addItem(label, data)
            combo.setCurrentIndex(max(0, combo.findData(before)))
        self._paint_trigger_fields()

    def trigger_rules(self) -> tuple[TriggerRule, ...]:
        """Configured cross-instrument correlation trigger rules."""
        return tuple(self._triggers)

    def _paint_trigger_fields(self, *_a) -> None:
        running = self.worker is not None and self.worker.is_logging()
        op = self.trigger_op_combo.currentData()
        action = self.trigger_action_combo.currentData()
        self.trigger_value_combo.setVisible(op == "is")
        self.trigger_threshold_edit.setVisible(op != "is")
        self.trigger_high_edit.setVisible(op == "outside")
        self.trigger_high_edit.setEnabled(not running and op == "outside")
        self.trigger_target_combo.setEnabled(not running and action in ("capture", "both"))
        self.add_trigger_button.setEnabled(not running and self.trigger_reading_combo.count() > 0)
        self.remove_trigger_button.setEnabled(not running and self.triggers_list.currentRow() >= 0)

    def _paint_triggers_list(self) -> None:
        self.triggers_list.clear()
        for rule in self._triggers:
            item = QListWidgetItem(rule.describe())
            item.setData(Qt.UserRole, rule)
            self.triggers_list.addItem(item)
        self._paint_trigger_fields()

    def _on_add_trigger(self) -> None:
        key = self.trigger_reading_combo.currentData()
        if not key:
            self._say("Trigger: no reading available")
            return
        op = str(self.trigger_op_combo.currentData() or "gt")
        value = self.trigger_value_combo.currentData() if op == "is" else None
        try:
            threshold = None if op == "is" else float(self.trigger_threshold_edit.text().strip())
        except ValueError:
            self._say("Trigger: enter a numeric threshold (e.g. 5.0 or 1e-4)")
            return
        threshold_high = None
        if op == "outside":
            try:
                threshold_high = float(self.trigger_high_edit.text().strip())
            except ValueError:
                self._say("Trigger: enter a numeric high bound for 'outside'")
                return
        action = str(self.trigger_action_combo.currentData() or "both")
        target = self.trigger_target_combo.currentData() if action in ("capture", "both") else None
        try:
            rule = TriggerRule(
                reading=ReadingRef.parse(str(key)),
                op=op,
                threshold=threshold,
                threshold_high=threshold_high,
                value=value,
                action=action,
                capture_instrument=target,
            )
        except ValueError as e:
            self._say(f"Trigger: {e}")
            return
        self._triggers.append(rule)
        box = self.reading_checks.get(str(key))
        if box is not None and not box.isChecked():
            box.setChecked(True)
        self._paint_triggers_list()
        self.trigger_threshold_edit.clear()
        self.trigger_high_edit.clear()

    def _on_remove_trigger(self) -> None:
        row = self.triggers_list.currentRow()
        if 0 <= row < len(self._triggers):
            self._triggers.pop(row)
            self._paint_triggers_list()

    def selected_readings(self) -> list[ReadingRef]:
        """What is ticked, in the order the log's columns will be. That order is not cosmetic: a mixed
        log's periodic waveforms come from its first instrument, so it comes from the preset that was
        loaded, not from the order the instruments happened to be found in."""
        refs = []
        for key in self._reading_order:
            box = self.reading_checks.get(key)
            if box is not None and box.isChecked():
                try:
                    refs.append(ReadingRef.parse(key))
                except ValueError:
                    log.warning("log: %r is not a reading", key)
        return refs

    # ---- starting and stopping ---------------------------------------------------------------------------

    def definition(self) -> LogDefinition:
        """What the controls say, as a definition. Raises ValueError in the words the status bar shows."""
        refs = self.selected_readings()
        if not refs:
            raise ValueError("tick at least one reading to log")
        choice = self.stop_combo.currentIndex()
        duration_s = self.duration_spin.value() if choice in (STOP_DURATION, STOP_BOTH) else None
        max_rows = self.rows_spin.value() if choice in (STOP_ROWS, STOP_BOTH) else None
        every = self.waveform_spin.value() or None
        selected_keys = {str(r) for r in refs}
        for rule in self._triggers:
            if str(rule.reading) not in selected_keys:
                raise ValueError(f"trigger reading {rule.reading} must be ticked in Readings")
        defn = LogDefinition(name=self.name_edit.text().strip() or "log", readings=tuple(refs),
                             interval_s=self.interval_spin.value(), duration_s=duration_s,
                             max_rows=max_rows, waveform_every=every, triggers=tuple(self._triggers))
        if self._instruments:
            validate(defn, models=dict(self._instruments))
        defn.with_places({ref: self._places.get(str(ref), {}) for ref in refs})     # (the log looks up the numbers itself)
        return defn

    def _on_start(self) -> None:
        try:
            definition = self.definition()
        except ValueError as e:
            self._say(f"Log: {e}")
            return
        folder = Path(self.config.logs_dir)
        try:
            self.worker.start_log(definition, folder)
        except Exception as e:                        # noqa: BLE001 - the tab says so, it does not stack
            self._say(f"Log could not start: {e}")
            return
        self._notices, self._notices_total = [], 0
        self.notice_view.clear()
        self._rows, self._latest_row = 0, None
        self._last_csv_path = None
        self._fill_rows([])
        self._say(f"Logging to {folder}")
        self._paint_running()

    def _on_stop(self) -> None:
        self.worker.stop_log()

    def _on_finished(self, reason: str) -> None:
        self.drain()
        csv_path = getattr(self.worker, "csv_path", None)
        if csv_path is not None:
            self._last_csv_path = Path(csv_path)
        self._say(f"Log finished: {reason}")
        self._paint_running()
        # The log is on disk now, sidecar and all: whoever lists logs or captures should hear, whoever
        # their worker happens to be (a window that swapped its worker out still gets this).
        self.log_finished.emit(str(reason))

    def _on_export_parquet(self) -> None:
        csv_path = self._last_csv_path
        if csv_path is None or not csv_path.is_file():
            self._say("Parquet export: finish a log run first")
            return
        if not parquet_available():
            self._say('Parquet export requires pyarrow: install with pip install "metrideck[parquet]"')
            return
        path, _f = QFileDialog.getSaveFileName(
            self, "Export log to Parquet", str(csv_path.with_suffix(".parquet")), "Parquet file (*.parquet)"
        )
        if not path:
            return
        try:
            out = export_log_parquet(csv_path, path)
        except (OSError, RuntimeError, ValueError) as e:
            self._say(f"Could not export Parquet: {e}")
            return
        self._say(f"Exported Parquet: {out}")

    def _paint_running(self) -> None:
        running = self.worker.is_logging()
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        for widget in (self.name_edit, self.interval_spin, self.stop_combo, self.duration_spin,
                       self.rows_spin, self.waveform_spin, self.load_preset_button,
                       self.trigger_reading_combo, self.trigger_op_combo,
                       self.trigger_threshold_edit, self.trigger_value_combo, self.trigger_action_combo):
            widget.setEnabled(not running)
        self.export_parquet_button.setEnabled(
            not running and self._last_csv_path is not None and self._last_csv_path.is_file()
        )
        self._paint_picker()
        self._paint_stop_fields()
        self._paint_trigger_fields()

    def _paint_picker(self) -> None:
        for box in self.reading_checks.values():
            box.setEnabled(not self.worker.is_logging())

    def _paint_stop_fields(self) -> None:
        choice = self.stop_combo.currentIndex()
        running = self.worker.is_logging()
        self.duration_spin.setEnabled(not running and choice in (STOP_DURATION, STOP_BOTH))
        self.rows_spin.setEnabled(not running and choice in (STOP_ROWS, STOP_BOTH))

    # ---- what the log says -------------------------------------------------------------------------------

    def _on_pending(self) -> None:
        """The worker has something new. Look at it at most ten times a second: a fast log is not a
        reason to repaint, and a window that is busy is not a reason to queue a look for every row."""
        if self._drain_timer.isActive():
            return                                    # one look is already on its way
        now = time.monotonic()
        if self._last_drain_ms is not None:
            left_ms = DRAIN_MS - (now - self._last_drain_ms) * 1000.0
            if left_ms > 0:
                self._drain_timer.start(int(left_ms) + 1)   # this look waits; the worker keeps nothing more
                return
        self.drain()

    def drain(self) -> None:
        """Take what the worker holds and show it: the newest row, and the notices since the last look.

        One locked `take()` does both halves - the data and the worker's wake-up flag - so a row or notice
        that arrives while this is running wakes the view again instead of being cleared away with the
        flag, and the notices it hands over are only the ones this view has not seen, so no notice is ever
        added to the list twice."""
        self._last_drain_ms = time.monotonic()
        state = self.worker.take()
        if state is None:
            return
        self._rows = state.rows
        self.rows_label.setText(f"{state.rows} rows")
        self.elapsed_label.setText(f"{state.elapsed_s:.1f} s")
        if state.row is not None and state.row["row"] != self._latest_row:
            self._latest_row = state.row["row"]
            self._add_row(state.row)
        if state.notices:
            self._notices.extend(state.notices)
            del self._notices[:-MAX_VIEW_NOTICES]       # the view's own tail: the journal keeps the rest
            self._notices_total = state.notice_events   # everything this log has said, shown or not
            self._paint_notices()
        if state.finished is not None:
            self._paint_running()

    def _columns(self) -> list[str]:
        snap = self.worker.snapshot()
        return list(snap.row["values"]) if snap is not None and snap.row is not None else []

    def _fill_rows(self, _rows: list) -> None:
        self.table.clearContents()
        self.table.setRowCount(0)
        self.table.setColumnCount(2)
        self.table.setHorizontalHeaderLabels(("Row", "Time"))

    def _add_row(self, row: dict) -> None:
        columns = list(row["values"])
        if self.table.columnCount() < 2 + len(columns):
            self.table.setColumnCount(2 + len(columns))
            labels = ["Row", "Time", *columns]
            self.table.setHorizontalHeaderLabels(labels)
        r = self.table.rowCount()
        self.table.insertRow(r)
        words = row.get("words") or {}
        cells = [str(row["row"]), row["time"][11:], *[
            "" if value is None else words.get(column) or f"{value:g}" for column, value in row["values"].items()]]
        events: list[tuple[str, dict]] = []
        for ev in (row.get("events") or ()):
            if isinstance(ev, tuple) and len(ev) == 2 and isinstance(ev[1], dict):
                events.append((str(ev[0]), ev[1]))
            elif isinstance(ev, dict):
                events.append((str(ev.get("kind") or ""), ev))
        bookmarked = any(kind == "bookmark" or ev.get("trigger") for kind, ev in events)
        tip = "; ".join(
            str(ev.get("label") or ev.get("rule") or kind or "") for kind, ev in events if ev or kind
        )
        bg = QBrush(QColor(180, 120, 20, 48)) if bookmarked else None
        for c, text in enumerate(cells):
            item = QTableWidgetItem(text)
            if bg is not None:
                item.setBackground(bg)
                if tip:
                    item.setToolTip(tip)
            self.table.setItem(r, c, item)
            needs = max(self.table.horizontalHeader().sectionSizeHint(c), self.table.sizeHintForIndex(self.table.model().index(r, c)).width())
            if needs > self.table.columnWidth(c):           # (it only grows, also if somebody has made it wider)
                self.table.setColumnWidth(c, needs)
        if self.table.rowCount() > MAX_VIEW_ROWS:       # the CSV keeps every row; the view keeps the last
            self.table.removeRow(0)

    def _displayed_notices(self) -> list[str]:
        """The notices the panel shows, oldest first.

        The "more" line is a line of its own in the same room, so a notice has to give way to it - but only
        when there is something to say: the slot is reserved when this log has published more than the list
        is holding, never when the list is merely full. What is on screen is decided here, once, and the
        count of what is not follows from it."""
        shown = list(self._notices)
        if self._notices_total <= len(shown) or len(shown) + 1 <= MAX_VIEW_NOTICES:
            return shown
        return shown[-(MAX_VIEW_NOTICES - 1):]

    def _paint_notices(self) -> None:
        """The notices this tab is showing, and a line saying how many it is not: the log's journal has
        every one of them, which is why the view is allowed to forget. That number is the gap between what
        the log has published and what this panel actually has room for - so it covers the notices the
        worker's queue dropped before they ever reached the view, the ones this list let go of itself, and
        the one its own summary line pushes out."""
        lines = self._displayed_notices()
        missed = self._notices_total - len(lines)
        if missed:
            lines.insert(0, f"… {missed} more (older notices are in the log's journal)")
        self.notice_view.setPlainText("\n".join(lines))

    def notice_lines(self) -> list[str]:
        return self.notice_view.toPlainText().splitlines()

    def held_notices(self) -> list[str]:
        """The notices this tab is still holding, oldest first (the "more" line is not one of them)."""
        return list(self._notices)

    def notices_missed(self) -> int:
        """How many of this log's notices the panel is not showing: dropped on the way over, let go of by
        the list itself, or pushed out by the line that says so. It is the number the panel prints, and
        `notices_missed() + len(displayed notices)` is everything the log has published."""
        return max(0, self._notices_total - len(self._displayed_notices()))

    def row_count(self) -> int:
        return self._rows

    def latest_row(self) -> int | None:
        return self._latest_row

    # ---- presets -----------------------------------------------------------------------------------------

    def _save_preset(self) -> None:
        path, _f = QFileDialog.getSaveFileName(self, "Save log preset", str(Path.home()),
                                               "Log preset (*.json)")
        if not path:
            return
        try:
            self.definition().save_preset(path)
        except (ValueError, OSError) as e:
            self._say(f"Could not save the preset: {e}")
            return
        self._say(f"Log preset saved: {path}")

    def _load_preset(self) -> None:
        path, _f = QFileDialog.getOpenFileName(self, "Load log preset", str(Path.home()),
                                               "Log preset (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_bytes().decode("utf-8"))
            definition = LogDefinition.from_json(data)
        except (OSError, ValueError) as e:
            self._say(f"Could not load the preset: {e}")
            return
        refusals = preset_refusals(definition, set(self.reading_checks), models=dict(self._instruments),
                                   places=self._places)
        if refusals:
            # nothing is touched: a half-loaded preset is a log nobody wrote, and the tab would be showing
            # numbers that are not in the file the person just chose
            self._say(f"Log preset {definition.name} not loaded: " + "; ".join(refusals)
                      + ". Nothing was changed.")
            return
        self.name_edit.setText(definition.name)
        self.interval_spin.setValue(definition.interval_s)
        self.duration_spin.setValue(definition.duration_s or 60.0)
        self.rows_spin.setValue(definition.max_rows or 100)
        self.waveform_spin.setValue(definition.waveform_every or 0)
        wanted = {str(ref) for ref in definition.readings}
        # a preset's reading order is part of what it says: the first instrument of a mixed log is the one
        # its periodic waveforms come from. The picker is built in the order the instruments were found, so
        # the order is taken from the file and kept here, rather than left to the picker.
        self._reading_order = [str(ref) for ref in definition.readings] + [
            key for key in self._reading_order if key not in wanted]
        for key, box in self.reading_checks.items():
            box.setChecked(key in wanted)
        choice = STOP_BOTH if (definition.duration_s is not None and definition.max_rows is not None) else (
            STOP_DURATION if definition.duration_s is not None else
            STOP_ROWS if definition.max_rows is not None else STOP_MANUAL)
        self.stop_combo.setCurrentIndex(choice)
        self._triggers = list(definition.triggers)
        self._paint_triggers_list()
        self._paint_stop_fields()
        self._say(f"Loaded preset {definition.name}")

    def _say(self, text: str) -> None:
        log.info("log tab: %s", text)
        self.message.emit(text)
