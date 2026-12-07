"""FreeScope's Capture tab: setup panel, capture with progress/cancel, Live, autosave to the library."""
from __future__ import annotations

import copy
import re
from datetime import datetime

from PySide6.QtCore import QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea,
                               QSplitter, QStackedWidget, QVBoxLayout, QWidget)

from .. import hardware as hw
from ..features import FEATURES
from ..instruments.registry import HANTEK
from ..features import TRIGGER_MODES as SCPI_TRIGGER_MODES
from ..triggers import MODE_ROWS
from ..units import format_eng, parse_eng
from .capture_bar import DEFAULT_NAME, STATUS_HEIGHT, next_name   # re-exported: the Hantek's tab and its tests
from .changes import TRIGGER_MODES
from .library import Library
from .math_keeper import MathKeeper
from .plot import WaveformView
from . import colours
from .quantities import eng, parse_typed, points as points_text

CLIENT = "FreeScope"
BYTES_PER_S = 26_000
CANCEL_TEXT = "Cancel"
CANCEL_TIP = "Stop the capture. The scope first finishes sending the current transfer (about 30 s for 400 k)."
CANCELLING = "Cancelling: finishing the current transfer…"
WAITING = "Waiting for the scope (it is finishing another job, e.g. reading the settings)…"
ONE_CHANNEL = "8 M is one channel only"
READING = "Reading the settings from the scope (about 5 s)…"
SENDING = "Sending the change to the scope…"
FLASH_MS = 1500
_OK_STYLE = "background-color: rgba(60, 180, 75, 90);"
_DIFF_STYLE = "background-color: rgba(245, 166, 35, 110);"
SAVE_WAIT_MS = 60_000                       # a save is compressing a record: the window waits this long
SLOPES = ("rise", "fall", "either")
SWEEPS = ("auto", "normal", "single")
SHAPES = tuple(hw.DDS_SHAPES)
_NUMERIC = {"time", "width", "level", "high", "low"}
_INTS = {"source", "line"}
_MODE_TABLE = {"slope_time": "slope"}       # dialog mode name -> triggers.MODE_ROWS key
_DIALOG_MODE = {v: k for k, v in _MODE_TABLE.items()}   # SCPI / triggers name -> dialog mode name
# field -> (label, unit); enumerations get a list of their values
FIELD_LABELS = {"source": ("Source", ""), "polarity": ("Polarity", ""), "when": ("Condition", ""),
                "width": ("Pulse width", "s"), "time": ("Time", "s"), "level": ("Level", "V"),
                "high": ("High level", "V"), "low": ("Low level", "V"), "edge": ("Edge", ""),
                "standard": ("Standard", ""), "sync": ("Sync", ""), "line": ("Line", "")}
MODE_HELP = {
    "pulse": "Triggers on a pulse whose width is equal to, not equal to, longer or shorter than Pulse width.",
    "slope_time": "Triggers on an edge whose transition time between Low and High level compares to Time.",
    "timeout": "Triggers when the signal stays on one side of Level for longer than Time.",
    "interval": "Triggers when the time between consecutive edges compares to Time.",
    "runt": "Triggers on a pulse that crosses Low level but not High level, with a width condition on Time.",
    "video": "Triggers on an NTSC or PAL video signal: all lines, one line, or a field.",
}
KEEP = "(keep)"


def advise(message: str) -> str:
    """A failed capture's message with what to try next."""
    low = message.lower()
    if low == "cancelled":
        return "Capture cancelled."
    if "trigger" in low and ("no " in low or "notrigger" in low):
        return (f"No trigger ({message}). Check the trigger source and level, or set Sweep to auto so the "
                "scope captures without a trigger.")
    if "not running" in low or "service" in low:
        return f"Could not reach the scope service ({message}). Press Capture again: it starts the service."
    if "not connected" in low or "usb" in low or "not found" in low:
        return f"The scope is not connected ({message}). Check the USB cable and that the scope is on."
    return f"Capture failed: {message}"


def _points_label(n: int) -> str:
    return points_text(n)


def step_values(kind: str, probe: float = 1.0) -> tuple[float, ...]:
    """The 1-2-5 steps offered for V/div (at the probe ratio) or s/div."""
    if kind == "vdiv":
        return tuple(round(v * probe, 12) for v in hw.CH_SCALES_1X)
    return hw.TIMEBASES


class NoWheelCombo(QComboBox):
    """The mouse wheel changes the value only when the box has focus: scrolling the panel past a combo box never
    changes a scope setting by accident."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.setFocusPolicy(Qt.StrongFocus)          # the wheel does not give it focus either

    def wheelEvent(self, e) -> None:
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class StepCombo(NoWheelCombo):
    """An editable list of 1-2-5 steps with units ('500 mV'); a typed value is allowed too. The mouse wheel
    steps only when the list has focus (scrolling the panel never changes a setting by accident)."""

    def __init__(self, unit: str, values) -> None:
        super().__init__()
        self.unit = unit
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setFocusPolicy(Qt.StrongFocus)
        self.set_values(values)
        self.setCurrentIndex(-1)
        self.lineEdit().setPlaceholderText("")

    def set_values(self, values) -> None:
        text = self.currentText()
        self.blockSignals(True)
        self.clear()
        for v in values:
            self.addItem(eng(v, self.unit), v)
        self.setEditText(text)
        self.blockSignals(False)

    def value_text(self) -> str:
        """The text with the unit removed, for parse_eng ('500 mV' -> '500m')."""
        t = self.currentText().strip().replace("µ", "u")
        if self.unit and t.endswith(self.unit):
            t = t[: -len(self.unit)]
        return t.strip()

    def text(self) -> str:                          # the same interface as a QLineEdit for populate/tests
        return self.currentText()

    def setText(self, text: str) -> None:
        i = self.findText(text)
        if i >= 0:
            self.setCurrentIndex(i)
        else:
            self.setEditText(text)


def _truthy(v) -> bool:
    return str(v).strip().upper() in ("1", "ON", "TRUE")


def _probe_text(v: str) -> str:
    try:
        return f"{float(v):g}"
    except ValueError:
        return v


def _num(text: str) -> float:
    return parse_eng(text.replace(" ", ""))


_DISABLED = {True: ("#3a3a3d", "#7a7a7a", "#555558"),
             False: ("#d6d6d6", "#8a8a8a", "#b0b0b0")}     # (fill, text, border) of a filled button


def _filled_style(dark: bool, fill: str, hover: str, pressed: str, extra: str = "") -> str:
    """A filled button with white text: darker on hover and press, a focus ring, grey while disabled.
    (A palette Button colour can't do this: Fusion lightens it and keeps it when disabled.)"""
    off_fill, off_text, off_border = _DISABLED[dark]
    return (f"QPushButton {{ background-color: {fill}; color: white; border: 2px solid {fill}; "
            f"border-radius: 3px; {extra}}}"
            f"QPushButton:hover {{ background-color: {hover}; border-color: {hover}; }}"
            f"QPushButton:pressed {{ background-color: {pressed}; border-color: {pressed}; }}"
            f"QPushButton:focus {{ border-color: {colours.RING[dark]}; }}"
            f"QPushButton:disabled {{ background-color: {off_fill}; color: {off_text}; "
            f"border-color: {off_border}; }}")


def capture_style(dark: bool) -> str:
    return _filled_style(dark, colours.CAPTURE_FILL, colours.CAPTURE_HOVER, colours.CAPTURE_PRESSED,
                         "font-weight: 600; padding: 5px 18px; ")


def live_style(dark: bool) -> str:
    """Live while it is actually running (green, as on a scope's Run key)."""
    return _filled_style(dark, colours.LIVE_FILL, colours.LIVE_FILL, colours.LIVE_FILL, "padding: 4px 12px; ")


class _CaptureButton(QPushButton):
    """Stays disabled while `blocked`, even when the window's control registry re-enables it."""
    blocked = False

    def changeEvent(self, e) -> None:
        super().changeEvent(e)
        if e.type() == QEvent.EnabledChange:
            if self.blocked and self.isEnabled():
                self.setEnabled(False)


class _SaveDone(QObject):
    done = Signal(object, object, object, object)      # Capture, CaptureRecord | None, error text | None, token


class _SaveTask(QRunnable):
    """Library.save_capture off the GUI thread (compressing a deep capture takes seconds)."""

    def __init__(self, library, cap, kwargs) -> None:
        super().__init__()
        self.library, self.cap, self.kwargs = library, cap, kwargs
        self.signals = _SaveDone()

    def run(self) -> None:
        record = error = None
        try:
            record = self.library.save_capture(self.cap, **self.kwargs)
        except Exception as e:  # noqa: BLE001
            error = str(e)
        self.signals.done.emit(self.cap, record, error, self)


class TriggerModeDialog(QDialog):
    """One form per trigger mode, built from the mode's settings table: lists for choices, units for numbers.
    Fields left at '(keep)' or empty keep the scope's current value."""

    EDGE = "edge (use the panel)"

    def __init__(self, parent=None, current: str = "edge") -> None:
        super().__init__(parent)
        self.setWindowTitle("Other trigger modes")
        lay = QVBoxLayout(self)
        top = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItems(TRIGGER_MODES)
        self.mode.addItem(self.EDGE)
        top.addRow("Mode", self.mode)
        lay.addLayout(top)
        self.help = QLabel()
        self.help.setWordWrap(True)
        lay.addWidget(self.help)
        self.stack = QStackedWidget()
        self.forms: dict[str, dict[str, QWidget]] = {}
        for mode in TRIGGER_MODES:
            page, form = QWidget(), QFormLayout()
            page.setLayout(form)
            self.forms[mode] = {}
            for name, header in MODE_ROWS[_MODE_TABLE.get(mode, mode)]:
                row = FEATURES[header]
                label, unit = FIELD_LABELS.get(name, (name.capitalize(), ""))
                if row.kind == "enum":
                    w = QComboBox()
                    tokens = list(row.tokens)
                    w.addItem(KEEP, None)
                    for t in tokens:
                        w.addItem(f"CH{t}" if name == "source" else t.replace("_", " "), t)
                else:
                    w = QLineEdit()
                    lo, hi = getattr(row, "lo", None), getattr(row, "hi", None)
                    rng = f"{format_eng(lo, unit)} to {format_eng(hi, unit)}" if lo is not None else ""
                    w.setPlaceholderText(f"keep current ({rng})" if rng else "keep current")
                form.addRow(f"{label} ({unit})" if unit else label, w)
                self.forms[mode][name] = w
            self.stack.addWidget(page)
        edge_page = QLabel("Back to the edge trigger, with the Source, Level and Slope set in the panel.")
        edge_page.setWordWrap(True)
        self.stack.addWidget(edge_page)
        self.forms["edge"] = {}
        lay.addWidget(self.stack)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.mode.currentIndexChanged.connect(self._on_mode)
        current = _DIALOG_MODE.get(current, current)
        self.mode.setCurrentIndex(TRIGGER_MODES.index(current) if current in TRIGGER_MODES
                                  else self.mode.count() - 1)   # edge, or unknown: the panel's edge page
        self._on_mode()

    def _on_mode(self, *_a) -> None:
        self.stack.setCurrentIndex(self.mode.currentIndex())
        self.help.setText(MODE_HELP.get(self.mode_name(), ""))

    def mode_name(self) -> str:
        return "edge" if self.mode.currentText() == self.EDGE else self.mode.currentText()

    def values(self) -> dict[str, str]:
        out = {}
        for name, w in self.forms[self.mode_name()].items():
            if isinstance(w, QComboBox):
                if w.currentData() is not None:
                    out[name] = str(w.currentData())
            elif w.text().strip():
                out[name] = w.text().strip()
        return out


class CaptureTab(QWidget):
    capture_saved = Signal(object)          # CaptureRecord
    record_changed = Signal(object)         # CaptureRecord (math rewritten on the shown capture)
    message = Signal(str)
    bench_capture_done = Signal(object, object, object)   # Capture all: tag, CaptureRecord | None, reason
    controls_changed = Signal()
    read_requested = Signal()               # "Read settings" clicked: the window asks the worker
    cancelling = Signal()                   # Cancel clicked: the capture ends once the transfer is finished
    # queued onto the worker thread when it has one (direct calls when not)
    _apply = Signal(object)
    _live = Signal(bool)
    _live_with_session = Signal(bool, int)

    def __init__(self, worker, library: Library, register_scope, register_settings,
                 device_math=None) -> None:
        super().__init__()
        self.worker, self.library = worker, library
        self._explicit = False              # a Capture click is running: from the click to capture_finished
        self._depth_blocked = False         # 8M with two channels
        self._save_pool = QThreadPool(self)     # one thread: saves finish in capture order
        self._save_pool.setMaxThreadCount(1)
        self._saving: set = set()           # running save tasks (kept alive until they report)
        self._bench_tag: object = None      # Capture all: the request that has not been answered yet
        self._bench_group: dict | None = None       # the run it belongs to, as the Library records it
        self._bench_dir = None              # the run's starting captures folder, pinned for the whole run
        self._bench_saving: object = None   # its save task, while that record is being written
        self._closing = False               # closing: a save may still be on its way after `shutdown`
        self._last_capture = None           # the capture this panel last took, for the bench lane to show
        self._last_capture_name: str | None = None
        self._last_capture_settings: dict | None = None
        self._last_capture_record = None    # its record, once saved: the math the bench lane draws is this one's
        self._apply.connect(worker.apply_settings)
        if hasattr(worker, "set_live_session"):
            self._live_with_session.connect(worker.set_live_session)
        else:
            self._live.connect(worker.set_live)
        worker.settings_read.connect(self.populate)
        worker.progress.connect(self._on_progress)
        if hasattr(worker, "capture_stage"):
            worker.capture_stage.connect(self._on_capture_stage)
        worker.captured.connect(self._on_captured)
        if hasattr(worker, "live_frame"):
            worker.live_frame.connect(self._on_live_frame)
        self._live_session = 0
        self._current_live = None
        self._live_saves = set()
        worker.capture_finished.connect(self._on_capture_finished)
        worker.live_state.connect(self._on_live_state)
        worker.failed.connect(self._on_failed)
        worker.settings_failed.connect(self._on_change_failed)
        self._read_at: datetime | None = None   # when the settings shown were read
        self._dark = True                       # the theme (apply_theme)
        self._tones: dict[QWidget, str | None] = {}         # label -> colour meaning, re-applied on a theme switch
        self._titled: list[tuple[QGroupBox, str]] = []      # group boxes whose title is in a channel colour
        self._trigger_mode = "edge"

        self.view = WaveformView()
        # the scope's math setup: kept for this device, saved with every capture, rewritten onto the shown one
        self.math_keeper = MathKeeper(self, HANTEK.id, self.view, library, device_math,
                                      self._math_failed, on_rewritten=self._on_math_rewritten)
        self.ch_boxes: dict[int, QCheckBox] = {}
        self.vdiv_edits: dict[int, StepCombo] = {}
        self.offset_edits: dict[int, QLineEdit] = {}
        self.coupling_combos: dict[int, QComboBox] = {}
        self.probe_combos: dict[int, QComboBox] = {}
        settings_widgets: list[QWidget] = []

        # top of the setup panel: where the settings shown come from (never greyed out)
        self.settings_state = QLabel(READING)
        self.settings_state.setWordWrap(True)
        self.read_button = QPushButton("Read settings")
        self.read_button.setToolTip("Read every setting from the scope again (takes about 5 s)")
        self.read_button.clicked.connect(self._on_read_clicked)
        self.lock_label = QLabel()
        self.lock_label.setWordWrap(True)
        self._tone(self.lock_label, "amber")
        self.lock_label.hide()
        self._pending: dict = {}            # field -> the value sent, checked against the read-back
        self._pending_combos: set[QComboBox] = set()   # combos activated by the user, awaiting read-back
        self._pending_change = False        # a change is in flight (not a label: a capture may fail too)
        self._reading = False               # a settings read is waiting for its answer
        self._waiting = False               # a Capture click has had no progress yet
        self.settings_box = QWidget()                   # greyed out until the first read fills it
        self.settings_box.setEnabled(False)
        pl = QVBoxLayout(self.settings_box)
        pl.setContentsMargins(0, 0, 0, 0)
        for n in (1, 2):
            box, form = QGroupBox(f"CH{n}"), QFormLayout()
            self._titled.append((box, f"ch{n}"))
            box.setLayout(form)
            cb = self.ch_boxes[n] = QCheckBox("On")
            cb.setChecked(n == 1)
            cb.clicked.connect(lambda on, n=n: self._send(f"ch{n}", enabled=bool(on)))
            cb.toggled.connect(self._update_estimate)
            form.addRow(cb)
            self.vdiv_edits[n] = self._edit(form, "V/div", lambda t, n=n: self._send_num(f"ch{n}", "scale", t, "V"),
                                            "V", step_values("vdiv"))
            self.offset_edits[n] = self._edit(form, "Offset",
                                              lambda t, n=n: self._send_num(f"ch{n}", "offset", t, "V"), "V")
            self.coupling_combos[n] = self._combo(form, "Coupling", hw.COUPLINGS,
                                                  lambda t, n=n: self._send(f"ch{n}", coupling=t))
            self.probe_combos[n] = self._combo(form, "Probe", [f"{p:g}" for p in hw.PROBES],
                                               lambda t, n=n: self._send(f"ch{n}", probe=float(t)))
            settings_widgets += [cb, self.vdiv_edits[n], self.offset_edits[n], self.coupling_combos[n],
                                 self.probe_combos[n]]
            pl.addWidget(box)
        box, form = QGroupBox("Timebase and trigger"), QFormLayout()
        box.setLayout(form)
        self.timebase_edit = self._edit(form, "s/div", lambda t: self._send_num("timebase", "scale", t, "s"), "s",
                                        step_values("sdiv"))
        self.trigger_mode_label = QLabel("–")
        form.addRow("Trigger mode", self.trigger_mode_label)
        self.trigger_warning = QLabel()                 # its own full-width row: never clipped by the form
        self.trigger_warning.setWordWrap(True)
        self._tone(self.trigger_warning, "amber")
        self.trigger_warning.hide()
        form.addRow(self.trigger_warning)
        self.source_combo = self._combo(form, "Source", ("CH1", "CH2"),
                                        lambda t: self._send("trigger", source=int(t[2])))
        self.level_edit = self._edit(form, "Level", lambda t: self._send_num("trigger", "level", t, "V"), "V")
        self.slope_combo = self._combo(form, "Slope", SLOPES, lambda t: self._send("trigger", slope=t))
        self.sweep_combo = self._combo(form, "Sweep", SWEEPS, lambda t: self._send("trigger", sweep=t))
        self.more_button = QPushButton("Other trigger modes…")
        self.more_button.setToolTip("Pulse, slope, timeout, interval, runt and video triggers")
        self.more_button.clicked.connect(self._more)
        form.addRow(self.more_button)
        settings_widgets += [self.timebase_edit, self.source_combo, self.level_edit, self.slope_combo,
                             self.sweep_combo, self.more_button]
        pl.addWidget(box)
        box, form = QGroupBox("Generator"), QFormLayout()
        self._titled.append((box, "gen"))
        box.setLayout(form)
        self.gen_on = QCheckBox("Output on")
        self.gen_on.clicked.connect(lambda on: self._send("gen", enabled=bool(on)))
        form.addRow(self.gen_on)          # first: never scrolled out of view
        self.gen_on.clicked.connect(self._show_gen)
        self.shape_combo = self._combo(form, "Shape", SHAPES, lambda t: self._send("gen", shape=t))
        self.freq_edit = self._edit(form, "Frequency", lambda t: self._send_num("gen", "freq", t, "Hz"), "Hz")
        self.amp_edit = self._edit(form, "Amplitude (pk-pk)", lambda t: self._send_num("gen", "amplitude", t, "V"), "V")
        self.gen_offset_edit = self._edit(form, "Offset", lambda t: self._send_num("gen", "offset", t, "V"), "V")
        settings_widgets += [self.shape_combo, self.freq_edit, self.amp_edit, self.gen_offset_edit, self.gen_on]
        self.shape_combo.activated.connect(self._show_gen)
        self.freq_edit.editingFinished.connect(self._show_gen)
        self.amp_edit.editingFinished.connect(self._show_gen)
        pl.addWidget(box)

        panel = QWidget()
        vl = QVBoxLayout(panel)
        head = QHBoxLayout()
        head.addWidget(self.settings_state, 1)
        head.addWidget(self.read_button)
        vl.addLayout(head)
        vl.addWidget(self.lock_label)
        vl.addWidget(self.settings_box)
        vl.addStretch(1)

        # ---- the capture bar: always on screen, above the plot
        self.points_combo = NoWheelCombo()
        for d in hw.DEPTHS:
            self.points_combo.addItem(_points_label(d), d)
        self.points_combo.setToolTip("Samples per channel. Deeper captures take longer to transfer.")
        self.points_combo.currentIndexChanged.connect(self._update_estimate)
        self.estimate_label = QLabel()
        self.gen_state = QLabel()                   # the generator drives the circuit: say so, the panel may be scrolled
        self.gen_state.setToolTip("The generator output (set it at the bottom of the setup panel)")
        self.name_edit = QLineEdit(DEFAULT_NAME)
        self.name_edit.setToolTip("Name of the next capture in the library. A number at the end counts up "
                                  "after each capture.")
        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("notes (optional)")
        settings_widgets.append(self.points_combo)

        self.capture_button = _CaptureButton("Capture")
        self.capture_button.setToolTip("Take one capture and save it to the library")
        self.capture_button.setMinimumWidth(110)
        self.live_button = QPushButton("Live")
        self.live_button.setToolTip("Show the signal continuously (frames are not saved)")
        self.live_button.setCheckable(True)
        self.live_button.toggled.connect(self._on_live)
        self.save_frame_button = QPushButton("Save current frame")
        self.save_frame_button.setEnabled(False)
        self.save_frame_button.clicked.connect(self._save_live_frame)
        self.live_label = QLabel()
        self.live_label.setWordWrap(True)
        self.live_label.hide()
        self._live_paused = ""
        self._live_running = False             # Live has produced a frame since it was switched on
        self.cancel_button = QPushButton(CANCEL_TEXT)
        self.cancel_button.setToolTip(CANCEL_TIP)
        self.cancel_button.clicked.connect(self._on_cancel)
        self.progress = QProgressBar()
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self._tone(self.error_label, "red")
        self.error_label.hide()
        self.capture_button.clicked.connect(self._on_capture_clicked)
        self.capture_button.setToolTip("Take one capture and save it to the library (Space)")
        self.live_button.setToolTip("Show the signal continuously; frames are not saved (L)")
        bar = QWidget()
        bl = QVBoxLayout(bar)
        bl.setContentsMargins(0, 0, 0, 4)
        row = QHBoxLayout()
        row.addWidget(self.capture_button)
        row.addWidget(self.live_button)
        row.addWidget(self.save_frame_button)
        row.addSpacing(12)
        row.addWidget(QLabel("Points"))
        row.addWidget(self.points_combo)
        row.addWidget(self.estimate_label)
        bl.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("Name"))
        row.addWidget(self.name_edit, 2)
        row.addWidget(self.notes_edit, 3)
        bl.addLayout(row)
        # one status row of fixed height: progress and Cancel, else the error / Live line, else nothing
        self.status_row = QWidget()
        self.status_row.setFixedHeight(STATUS_HEIGHT)
        sr = QHBoxLayout(self.status_row)
        sr.setContentsMargins(0, 0, 0, 0)
        self.saving_label = QLabel("Saving capture…")
        sr.addWidget(self.saving_label)
        sr.addWidget(self.progress, 1)
        sr.addWidget(self.cancel_button)
        msgs = QVBoxLayout()
        msgs.setSpacing(0)
        msgs.addWidget(self.live_label)
        msgs.addWidget(self.error_label)
        sr.addLayout(msgs, 1)
        sr.addWidget(self.gen_state)                # right of the status row: never squeezes the Name field
        bl.addWidget(self.status_row)
        self._set_capturing(False)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(bar)
        rl.addWidget(self.view, 1)
        scroll = QScrollArea()
        scroll.setObjectName("scopeSetupScroll")
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(scroll)
        split.addWidget(right)
        split.setSizes([320, 880])
        QHBoxLayout(self).addWidget(split)

        self._update_estimate()
        for w in settings_widgets:          # tooltips are captured on registering: set them before
            register_settings(w)
        register_scope(self.capture_button)
        register_scope(self.live_button)
        register_scope(self.read_button)
        self.apply_theme(self._dark)

    # ---- widget helpers -------------------------------------------------------------------
    def _edit(self, form: QFormLayout, label: str, send, unit: str = "", steps=None):
        """A field sent to the scope when Enter is pressed, a step is picked, or focus leaves it changed."""
        if steps is not None:
            e = StepCombo(unit, steps)
            e.editingFinished = e.lineEdit().editingFinished        # the QLineEdit interface (tests, callers)
            e.lineEdit().editingFinished.connect(lambda: self._commit(e, send))
            e.activated.connect(lambda _i: self._commit(e, send))
        else:
            e = QLineEdit()
            e.unit = unit
            e.editingFinished.connect(lambda: self._commit(e, send))
            if unit:
                e.setPlaceholderText(unit)
        e.shown = ""                                # the text last shown from the scope (or sent)
        form.addRow(label, e)
        return e

    def _commit(self, e, send) -> None:
        text = e.text().strip()
        if not text or text == e.shown:             # unchanged (focus just moved on): nothing to send
            return
        e.shown = text
        try:
            self._pending[e] = parse_typed(text, e.unit)
        except ValueError:
            self._pending.pop(e, None)
        send(text)

    def _flash(self, w, ok: bool, tip: str = "") -> None:
        """Briefly colour a field after the read-back: green = applied, amber = the scope chose another value."""
        target = w.lineEdit() if isinstance(w, QComboBox) else w
        target.setStyleSheet(_OK_STYLE if ok else _DIFF_STYLE)
        w.setToolTip(tip)
        QTimer.singleShot(FLASH_MS if ok else 4 * FLASH_MS, target, lambda: target.setStyleSheet(""))   # not after it is gone

    def set_lock(self, holder: str | None) -> None:
        """A share client holds the settings: say so above the panel (the window passes the lock holder)."""
        self.lock_label.setText(f"Settings are locked by {holder}: they can't be changed until it lets go."
                                if holder else "")
        self.lock_label.setVisible(bool(holder))

    def _combo(self, form: QFormLayout, label: str, items, send) -> QComboBox:
        c = NoWheelCombo()
        c.addItems([str(i) for i in items])
        c.setCurrentIndex(-1)                   # blank until the scope's value is known
        c.activated.connect(lambda _i: (self._pending_combos.add(c), send(c.currentText())))
        form.addRow(label, c)
        return c

    # ---- colour ----------------------------------------------------------------------------
    def _tone(self, label: QWidget, key: str | None) -> None:
        """Colour `label` by meaning ('amber', 'red', 'gen', 'muted' or None), and keep it for a theme switch."""
        self._tones[label] = key
        label.setStyleSheet(colours.style(key, self._dark))

    def _warn(self, label: QLabel, text: str) -> None:
        """An amber warning, with a ⚠ so it doesn't rely on amber against the yellow CH1 title."""
        label.setText("⚠ " + text)
        self._tone(label, "amber")

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self.view.apply_theme(dark)
        for box, key in self._titled:
            box.setStyleSheet(f"QGroupBox::title {{ color: {colours.text(key, dark)}; }}")
        for label, key in self._tones.items():
            label.setStyleSheet(colours.style(key, dark))
        self.capture_button.setStyleSheet(capture_style(dark))
        self._fix_live_size()
        self._show_live_state()

    def _fix_live_size(self) -> None:
        """Live is plain when off and filled while running: one size for both, so the row doesn't shift."""
        b = self.live_button
        b.setMinimumSize(0, 0)
        b.setMaximumSize(16777215, 16777215)
        sizes = []
        for sheet in (live_style(self._dark), ""):
            b.setStyleSheet(sheet)
            sizes.append(b.sizeHint())
        b.setFixedSize(max(s.width() for s in sizes), max(s.height() for s in sizes))

    # ---- edits -----------------------------------------------------------------------------
    def _send(self, group: str, **values) -> None:
        self._pending_change = True         # a change is in flight: a failure of it is ours to report
        self.settings_state.setText(SENDING)
        self._apply.emit({group: values})

    def _send_num(self, group: str, key: str, text: str, unit: str = "") -> None:
        if not text.strip():
            return
        try:
            value = parse_typed(text, unit)
        except ValueError as e:
            self.message.emit(str(e))
            self._warn(self.settings_state, f"Not sent: {e}")
            return
        self._send(group, **{key: value})

    def _more(self) -> None:
        dlg = TriggerModeDialog(self, current=self._trigger_mode)
        if dlg.exec() == QDialog.Accepted:
            self.send_trigger_mode(dlg.mode_name(), dlg.values())

    def send_trigger_mode(self, mode: str, fields: dict[str, str]) -> None:
        values: dict = {"mode": mode}
        try:
            for k, v in fields.items():
                if k in _NUMERIC:
                    values[k] = parse_typed(v, FIELD_LABELS.get(k, ("", ""))[1])
                elif k in _INTS:
                    values[k] = int(v)
                else:
                    values[k] = v
        except ValueError as e:
            self.message.emit(str(e))
            self._warn(self.settings_state, f"Not sent: {e}")
            return
        self._pending_change = True
        self.settings_state.setText(SENDING)
        self._apply.emit({"trigger_mode": values})

    # ---- populate from a settings snapshot --------------------------------------------------
    def _show_state(self) -> None:
        self._tone(self.settings_state, None)
        if self._read_at is None:
            return
        text = f"Settings read from the scope at {self._read_at:%H:%M:%S}."
        self.settings_state.setText(text)

    def _on_read_clicked(self) -> None:
        self.begin_read()
        self.read_requested.emit()

    def begin_read(self) -> None:
        """A settings read starts (the button's or the window's automatic one): the panel says so and
        waits for the read. A read that fails must not leave the panel stuck on "Reading the settings…"."""
        self._reading = True
        self._tone(self.settings_state, None)
        self.settings_state.setText(READING)
        self.read_button.setEnabled(False)

    def _end_read(self) -> None:
        if self._reading:
            self._reading = False
            self.controls_changed.emit()            # the window's registry owns the button's enabled state

    def set_connection(self, reason: str | None) -> None:
        """Before the first read: say why the settings aren't there yet (the window passes the status reason)."""
        if self._read_at is not None:
            return
        if reason == "scope service not running":
            self.settings_state.setText("The scope service isn't running. It starts automatically when you "
                                        "press Capture or Live; the settings are read then.")
        elif reason == "scope not connected":
            self.settings_state.setText("The scope is not connected. Check the USB cable and that it is on.")
        elif reason:
            self.settings_state.setText(f"Settings not read yet: {reason}.")
        else:
            self.settings_state.setText(READING)

    def _on_failed(self, message: str) -> None:
        """A capture, a Live frame or a settings read failed.

        Only a read is the panel's business here: a rejected change is reported by the worker itself
        (settings_failed), so a failed capture is never shown as a rejected change, and the value the
        user asked for is kept."""
        if not self._reading:
            return
        self._reading = False
        if self._read_at is None:
            self._warn(self.settings_state, f"The settings could not be read: {message}")
            self.settings_box.setEnabled(True)      # the panel is not locked out by a failed read
        else:
            self._show_state()
        self.controls_changed.emit()

    def _on_change_failed(self, message: str) -> None:
        """The scope refused the change: say so where it was made, and drop what was not applied."""
        self._pending_change = False
        self._warn(self.settings_state, f"The change was not applied: {message}")
        for w in list(self._pending):
            self._flash(w, False, f"Not applied: {message}")
            w.shown = ""                            # allow retrying the same text once the problem is fixed
        self._pending.clear()
        self._pending_combos.clear()

    def populate(self, s: dict) -> None:
        self._read_at = datetime.now()
        self.settings_box.setEnabled(True)
        self._show_state()
        self._end_read()
        self._pending_change = False         # the panel is the scope's state again: nothing is in flight

        def text(edit, key: str) -> None:
            if key not in s:
                return
            try:
                value = float(s[key])
            except ValueError:
                return
            shown = eng(value, getattr(edit, "unit", ""))
            sent = self._pending.pop(edit, None)
            if sent is not None:
                same = abs(value - sent) <= 1e-3 * max(abs(sent), 1e-12)
                self._flash(edit, same, "" if same else
                            f"The scope chose {shown} (you asked for {eng(sent, getattr(edit, 'unit', ''))})")
            if sent is not None or not edit.hasFocus():
                edit.setText(shown)
                edit.shown = shown

        def pick(combo: QComboBox, key: str, fn) -> None:
            pending = combo in self._pending_combos
            self._pending_combos.discard(combo)
            if key in s and (pending or not combo.hasFocus()):
                i = combo.findText(fn(str(s[key]).strip()), Qt.MatchFixedString)
                if i >= 0:
                    combo.setCurrentIndex(i)

        for n in (1, 2):
            p = f":CHANnel{n}:"
            if p + "DISPlay" in s:
                self.ch_boxes[n].setChecked(_truthy(s[p + "DISPlay"]))
            pick(self.coupling_combos[n], p + "COUPling", str.upper)
            pick(self.probe_combos[n], p + "PROBe", _probe_text)
            try:                                    # the V/div steps follow the probe ratio
                self.vdiv_edits[n].set_values(step_values("vdiv", float(s.get(p + "PROBe", 1) or 1)))
            except ValueError:
                pass
            text(self.vdiv_edits[n], p + "SCALe")
            text(self.offset_edits[n], p + "OFFSet")
        text(self.timebase_edit, ":TIMebase:SCALe")
        text(self.level_edit, ":TRIGger:EDGe:LEVel")
        pick(self.source_combo, ":TRIGger:EDGe:SOURce", lambda v: "CH" + v[-1:])
        pick(self.slope_combo, ":TRIGger:EDGe:SLOPe", lambda v: {"ris": "rise", "fal": "fall", "eit": "either"}.get(v[:3].lower(), v))
        pick(self.sweep_combo, ":TRIGger:SWEep", str.lower)
        pick(self.shape_combo, ":DDS:TYPE", str.lower)
        text(self.freq_edit, ":DDS:FREQ")
        text(self.amp_edit, ":DDS:AMP")
        text(self.gen_offset_edit, ":DDS:OFFSet")
        self._pending.clear()                       # anything not read back: nothing to compare
        self._pending_combos.clear()
        if ":DDS:SWITch" in s:
            self.gen_on.setChecked(_truthy(s[":DDS:SWITch"]))
            self._show_gen()
        if ":TRIGger:MODE" in s:
            raw = str(s[":TRIGger:MODE"]).strip().upper()
            self._trigger_mode = next((k for k, v in SCPI_TRIGGER_MODES.items() if v.upper() == raw), raw.lower())
        edge = self._trigger_mode == "edge"
        self.trigger_mode_label.setText(self._trigger_mode.replace("_", " "))
        self._tone(self.trigger_mode_label, None if edge else "amber")
        self.trigger_warning.setText("" if edge else "⚠ " +
                                     f"A {self._trigger_mode.replace('_', ' ')} trigger is active (Other trigger "
                                     "modes…). Source, Level and Slope below are the edge trigger's: editing "
                                     "one switches the scope back to edge.")
        self.trigger_warning.setVisible(not edge)

    def _show_gen(self, *_a) -> None:
        """The capture bar's generator line, from the panel (so it follows an edit at once, not the next read)."""
        def shown(text: str, unit: str) -> str:    # '2k' as typed -> '2 kHz'
            try:
                return eng(parse_typed(text, unit), unit) if text.strip() else ""
            except ValueError:
                return text.strip()
        on = self.gen_on.isChecked()
        amp = shown(self.amp_edit.text(), "V")
        detail = " ".join(t for t in (self.shape_combo.currentText(), shown(self.freq_edit.text(), "Hz"),
                                      f"{amp} pk-pk" if amp else "") if t)
        self.gen_state.setText(f"Generator on: {detail}" if on and detail else "Generator on" if on
                               else "Generator off")
        self._tone(self.gen_state, "gen" if on else "muted")

    # ---- points estimate ---------------------------------------------------------------------
    def points(self) -> int:
        return int(self.points_combo.currentData())

    def _update_block(self) -> None:
        """Capture stays disabled for 8M with two channels, and from a click until that capture is over and
        saved (a second click would queue another, possibly deep, capture with no progress shown)."""
        blocked = self._depth_blocked or self._explicit or bool(self._saving)
        self.save_frame_button.setEnabled(bool(self.live_button.isChecked() and self._current_live
                                               and not self._explicit and not self._saving))
        was, self.capture_button.blocked = self.capture_button.blocked, blocked
        if blocked:
            self.capture_button.setEnabled(False)
        elif was:
            self.controls_changed.emit()        # the window's registry owns the enabled state

    def _update_estimate(self, *_a) -> None:
        on = sum(cb.isChecked() for cb in self.ch_boxes.values())
        self._depth_blocked = self.points() == max(hw.DEPTHS) and on > 1
        self._update_block()
        if self._depth_blocked:
            self.estimate_label.setText(ONE_CHANNEL)
            return
        secs = self.points() * max(on, 1) / BYTES_PER_S
        self.estimate_label.setText(f"≈ {secs / 60:.1f} min" if secs > 90 else "< 1 s transfer" if secs < 1 else
                                    f"≈ {secs:.0f} s transfer")

    # ---- capture / live ----------------------------------------------------------------------
    def _set_capturing(self, on: bool, saving: bool = False) -> None:
        self.saving_label.setVisible(saving and not on)
        self.progress.setVisible(on or saving)
        self.cancel_button.setVisible(on)
        if on and not saving:
            self.cancel_button.setEnabled(True)
            self.cancel_button.setText(CANCEL_TEXT)
        if saving:
            self.progress.setRange(0, 0)
            self.progress.setFormat("Saving…")
        elif on:
            self.progress.setRange(0, 100)
            self.progress.setFormat("%p%")
        if not on:
            self.progress.setValue(0)

    def _on_capture_clicked(self) -> None:
        if self.capture_button.blocked:
            return
        self._explicit = True
        self.error_label.hide()
        self._update_block()
        self.progress.setRange(0, 100)
        self._set_capturing(True)
        self._waiting = True                    # until the first progress: the worker may be busy reading
        self.progress.setFormat(WAITING)
        # asked directly (not through a signal): the worker then knows the capture is queued and a
        # Cancel click reaches it, even before it starts
        self.worker.request_capture(self.points())

    def capture_in_progress(self) -> bool:
        """A Capture click is still waiting for its capture (not just saving it)."""
        return self._explicit

    # ---- Capture all: this panel's part of a run across every instrument ------------------------------
    def request_bench_capture(self, tag: object, group: dict | None, captures_dir=None) -> None:
        """Capture all: this panel's own capture, its own name and settings, saved as part of `group`.

        It asks and returns at once: the answer is `bench_capture_done`, exactly once per request, whether
        the scope captured, refused, found itself busy or was told to stop - and whatever else the panel
        reports along the way. Nothing here waits for anything."""
        if self._bench_tag is not None or self.capture_in_progress():
            self.bench_capture_done.emit(tag, None, "this instrument is already capturing")
            return
        self._bench_tag, self._bench_group, self._bench_dir = tag, group, captures_dir
        self._explicit = True                   # the same capturing state a Capture click puts up
        self._waiting = True
        self.error_label.hide()
        self.progress.setRange(0, 100)
        self._set_capturing(True)
        self.progress.setFormat(WAITING)
        self.worker.request_capture(self.points())

    def bench_saving(self) -> object:
        """The tag whose record this panel is still writing; None while it is capturing instead."""
        return self._bench_tag if self._bench_saving is not None else None

    def bench_capture_abandoned(self, tag: object) -> None:
        """The Capture all has answered this request itself - the run is closing, and its note will say this
        instrument was skipped. So stop owing it, and drop the group it was to be saved under: a capture that
        turns up afterwards is an ordinary one, never a Library record of a run that skipped this scope."""
        if tag is not None and tag == self._bench_tag and self._bench_saving is None:
            self._bench_tag, self._bench_group, self._bench_dir = None, None, None

    def _end_bench(self, record, reason: str | None) -> None:
        """The one answer the outstanding Capture all request gets, from capture, save, failure or closing."""
        tag = self._bench_tag
        self._bench_tag, self._bench_group, self._bench_dir, self._bench_saving = None, None, None, None
        if tag is not None:
            out_reason = getattr(record, "warning", None) if record is not None else (reason or "cancelled")
            self.bench_capture_done.emit(tag, record, out_reason)

    @property
    def last_capture(self):
        """The capture this panel took last, still in memory for the bench lane to show."""
        return self._last_capture

    @property
    def last_capture_name(self) -> str | None:
        return self._last_capture_name

    @property
    def last_capture_settings(self) -> dict | None:
        return self._last_capture_settings

    @property
    def last_capture_math(self) -> list[dict]:
        """The math the bench lane draws: the saved record's own, else this page's setup."""
        rec = self._last_capture_record
        return copy.deepcopy(list(rec.math)) if rec is not None else self.view.math()

    def _math_failed(self, text: str) -> None:
        """A math edit that could not be written onto the shown capture: in the page's error line."""
        self.error_label.setText(text)
        self._tone(self.error_label, "red")
        self.error_label.show()

    def _on_math_rewritten(self, fresh) -> None:
        if self._last_capture_record is not None and self._last_capture_record.npz == fresh.npz:
            self._last_capture_record = fresh
        self.record_changed.emit(fresh)

    def bench_summary(self) -> str:
        """The few settings a bench lane shows for this scope, in the panel's own words."""
        parts = []
        for label, edit in (("s/div", self.timebase_edit), ("CH1 V/div", self.vdiv_edits[1]),
                            ("CH2 V/div", self.vdiv_edits[2]), ("Level", self.level_edit)):
            text = edit.text().strip()
            if text:
                parts.append(f"{label} {text}")
        return "  ".join(parts)

    def _on_cancel(self) -> None:
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("Cancelling…")
        self.progress.setFormat("Cancelling…" if self._waiting else CANCELLING)
        self.cancelling.emit()
        self.worker.cancel()                    # direct: never queued

    def _on_capture_finished(self, ok: bool, message: str) -> None:
        """The worker's one signal per capture() call: the only thing that ends the capturing state
        (`failed` also comes from edits and Live, and a repeated outage is not reported again)."""
        if not self._explicit:
            return
        self._explicit = False
        self._waiting = False
        if not ok:                              # shown by the button until the next capture
            cancelled = (message or "cancelled") == "cancelled"
            self.error_label.setText(advise(message or "cancelled"))
            self._tone(self.error_label, None if cancelled else "red")     # a cancel the user asked for
            self.error_label.show()
        self._set_capturing(False, saving=bool(self._saving))
        self._update_block()
        if self._bench_tag is not None and self._bench_saving is None:
            self._end_bench(None, message)      # the capture is over and no record came out of it

    def _on_live(self, on: bool) -> None:
        self._live_running = False
        self._live_session += 1
        self._current_live = None
        self.save_frame_button.setEnabled(False)
        if hasattr(self.worker, "set_live_session"):
            self._live_with_session.emit(bool(on), self._live_session)
        else:
            self._live.emit(bool(on))
        self._show_live_state()
        title = self.view.title()
        if not on and title.startswith("Live (not saved)"):
            self.view.set_title(title.replace("Live (not saved)", "Last Live frame (not saved)", 1))

    def _on_live_state(self, running: bool, reason: str) -> None:
        self._live_paused = "" if running else reason
        self._live_running = running
        self._show_live_state()

    def _show_live_state(self) -> None:
        paused = self.live_button.isChecked() and bool(self._live_paused)
        self.live_label.setText(f"Live paused ({self._live_paused})" if paused else "")
        self.live_label.setVisible(paused)
        running = self.live_button.isChecked() and self._live_running and not self._live_paused
        self.live_button.setStyleSheet(live_style(self._dark) if running else "")

    def _on_capture_stage(self, stage: str) -> None:
        if not self._explicit or not self.cancel_button.isEnabled():
            return
        messages = {
            "connecting": "Connecting to the scope service…",
            "busy": "Acquiring the scope… See the status bar if another program holds it.",
            "settings": "Reading current scope settings…",
            "trigger": "Waiting for trigger or preparing transfer… Check the trigger source and level.",
        }
        if stage in messages:
            self.progress.setFormat(messages[stage])

    def _on_progress(self, done: int, total: int) -> None:
        if self._explicit and total:
            if self._waiting and self.cancel_button.isEnabled():
                self._waiting = False
                self.progress.setFormat("%p%")
            self.progress.setValue(int(100 * done / total))

    def _on_live_frame(self, cap, settings: dict, session: int) -> None:
        if not self.live_button.isChecked() or session != self._live_session:
            return
        self._current_live = (cap, settings)
        self.math_keeper.show(cap)          # a live frame has no file of its own (yet)
        self.view.set_capture_info(None, cap, settings, live=True)
        self.view.show_capture(cap)
        self._update_block()

    def _save_live_frame(self) -> None:
        if not self.save_frame_button.isEnabled():
            return
        cap, settings = self._current_live
        task = _SaveTask(self.library, cap, dict(name=self.name_edit.text().strip() or DEFAULT_NAME,
                         notes=self.notes_edit.text(), settings=settings, client=CLIENT,
                         math=self.view.math()))
        self._saving.add(task)
        self.math_keeper.begin(task, cap)
        self._live_saves.add(task)
        if not self._explicit:
            self._set_capturing(False, saving=True)
        self.save_frame_button.setEnabled(False)
        task.signals.done.connect(self._on_saved)
        self._update_block()
        self._save_pool.start(task)

    def _on_captured(self, cap, settings: dict, live: bool = False) -> None:
        if live and hasattr(self.worker, "live_frame"):
            return
        if live:                                # compatibility with older workers
            self.math_keeper.show(cap)
            self.view.set_capture_info(None, cap, settings, live=True)
            self.view.show_capture(cap)
            return
        self._set_capturing(False, saving=True)        # the transfer is over: no Cancel any more
        self._last_capture = cap
        self._last_capture_record = None
        name = self.name_edit.text().strip() or DEFAULT_NAME
        self._last_capture_name = name
        self._last_capture_settings = dict(settings)
        kwargs = dict(name=name, notes=self.notes_edit.text(), settings=settings, client=CLIENT,
                      math=self.view.math())
        if self._bench_tag is not None:
            kwargs["group"] = self._bench_group       # one record, written once, already knowing its group
            if self._bench_dir is not None:
                kwargs["captures_dir"] = self._bench_dir
        task = _SaveTask(self.library, cap, kwargs)
        self._saving.add(task)
        self.math_keeper.begin(task, cap)
        if self._bench_tag is not None:
            self._bench_saving = task                 # the run waits for the record, not just the capture
        task.signals.done.connect(self._on_saved)
        self._update_block()
        self._save_pool.start(task)

    def shutdown(self) -> bool:
        """Let saves in flight finish (the window calls this when it closes). False: one is still being
        written, and the window must stay open until its result lands - a capture the user asked for is not
        lost by closing, and a Capture all's note waits for that record too."""
        done = self._save_pool.waitForDone(SAVE_WAIT_MS)
        if not done:
            self._closing = True          # the task still reports back here, to the hidden window
        if self._bench_tag is not None and self._bench_saving is None:
            self._end_bench(None, "cancelled")
        return done

    def _on_saved(self, cap, record, error, task) -> None:
        live_save = task in self._live_saves
        self._live_saves.discard(task)
        self._saving.discard(task)
        shown = not live_save and self._current_live is None
        if record is not None and cap is self._last_capture:
            self._last_capture_record = record    # before the bench hears: its lane draws this record's math
        if task is self._bench_saving:
            self._end_bench(record, error)    # the Capture all hears about this instrument now, exactly once
        if not self._saving and not self._explicit:
            self._set_capturing(False)
        self._update_block()
        if error is not None:
            self.message.emit(f"Could not save the capture: {error}")
        elif record is not None and getattr(record, "warning", None):
            self.message.emit(f"Saved {record.npz.name}, but {record.warning}")
        name = record.name if record is not None else "Not saved"
        if record is not None:
            self._next_name(record.name)      # only now: a failed save keeps the name the user typed
        if shown:
            self._last_capture_name = name
            self._last_capture_settings = record.settings if record is not None else None
            self.view.set_capture_info(name, cap, record.settings if record is not None else None)
            self.view.show_capture(cap)
        self.math_keeper.saved(task, record, cap, shown)
        if record is not None:
            self.capture_saved.emit(record)

    def _next_name(self, name: str) -> None:
        """The name after the one just saved ('Capture 1' -> 'Capture 2'), unless the user changed it."""
        if re.search(r"\d+$", name) and self.name_edit.text().strip() == name:
            self.name_edit.setText(next_name(name))
