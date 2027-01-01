"""FlukePanel: one configured Fluke 123, on the left of the Capture tab.

The panel owns its meter: everything it shows comes from its own `FlukeWorker`, and everything it asks is
sent through a signal, so the GUI thread never waits for a meter whose screen takes 20 s to transfer. It is
also the only thing that saves its captures, which is how the Library, Analyse and Report tabs hear about
them - exactly as `CaptureTab` does for the scope.
"""
from __future__ import annotations

import copy
from datetime import datetime
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from pathlib import Path

from PySide6.QtCore import QObject, QRectF, QRunnable, QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QFontDatabase, QPainter, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..instruments.fluke.scopemeter import HELD_MESSAGE, level_origin, writable_choices, writable_grid
from ..instruments.fluke.profiles import PROFILES
from ..instruments.fluke.setup_map_123 import READING_UNITS_123, active_channels
from ..instruments.fluke.setup_map_190 import DMM_CURRENT_PROBES_190, DMM_FUNCTIONS_190
from ..instruments.fluke.units import _VOLT_UNITS, _eng
from ..instruments.fluke.writable import format_divs, parse_unit_value
from ..instruments.models import MODELS
from ..instruments.registry import InstrumentConfig
from .. import colours
from . import setup_form
from .bench_view import BENCH_WAIT_S     # how long Capture all waits for an instrument it does not hold
from .capture_bar import CaptureMeta, StatusRow
from .capture_tab import capture_style, live_style
from ..records.library import Library
from .math_keeper import MathKeeper
from .plot import WaveformView
from ..quantities import format_fluke_identity, reading_text
from .status import StatusView, instrument_view

CLIENT = "Fluke 123"
READINGS = (("Main", "main"), ("Sub", "sub"), ("Maximum", "max"), ("Average", "avg"), ("Minimum", "min"))
TIMED = {"max": "max_time", "avg": "avg_time", "min": "min_time"}
CHANNELS = {"A": "A", "B": "B", "A+B": "AB"}
REFRESH_AFTER = ("auto_set", "default_setup", "recall_setup", "load_setup", "reset")
RECALL_CAPTURE_QUESTION = (
    "Recall setup register {register} into the {display} and capture?\n\n"
    "The setup the meter has now is replaced by register {register}'s. MetriDeck saves a backup of it first, "
    "in this meter's setup backups folder.\n\n"
    "The traces are captured live, as the meter acquires under the recalled setup: they are not a waveform "
    "stored with the register.")
CLOCK_OFF_S = 60                    # more than this off the PC's clock: offer to sync the meter
BENCH_KEYS = ("Timebase", "A range", "B range", "C range", "D range", "Trigger source")   # a bench lane's settings
SAVE_WAIT_MS = 60_000               # a save is compressing a record: as long as CaptureTab waits
POWER_ON_TIP = ("A meter that is off cannot be reached through the MetriDeck service: switch it on with "
                "its power button")
NO_METER = "not read yet"
NOT_READ_YET = "Not read yet"     # the header, until the meter has been read
DOWNLOAD_QUESTION = "Downloading stops the meter's TrendPlot recording. Download anyway?"   # a 199C, while it records
MISSING = "–"                       # a value the meter did not give (en dash)
DISPLAY_ONLY_ROLE = Qt.ItemDataRole.UserRole + 1    # marks a combo item that shows the meter's value, not a choice
ACTION_COLUMNS = 2                  # the meter's action buttons to a row in the controls column
CONTROLS_MAX_W = 360                # the controls column starts no wider than this (px)
SENDING_SETUP = "Sending the setup to the meter…"     # the status row while a settings write runs
A_ALWAYS_ON_TIP = "Input A is always on"              # R4-7: A on/off is not offered, but the box is laid out
SLOPE_ITEMS = ("rise", "fall")                        # the Hantek page's words (R7-1)
SWEEP_ITEMS = ("auto", "normal")                      # the fallback for a table that names no Trigger mode
SLOPE_WORDS = {"rise": "rising", "fall": "falling", "dual": "dual"}   # form word -> the driver's canonical text
SWEEP_WORDS = {"auto": "free run", "normal": "on trigger", "single": "single shot"}
DIV_GRID = Decimal("0.04")                            # the meter's division grid, for typed values
SAMPLES_190_ITEMS: tuple[tuple[str, str], ...] = (
    ("300 pts (Glitch detect)", "glitch detect"),
    ("3k / 10k pts (Normal 16-bit)", "normal"),
    ("3k / 10k pts (Smooth 16-bit)", "smooth"),
)
SAMPLES_190_TIP = (
    "Waveform capture sample size (Acquisition mode): Glitch detect = 300 fast min/max pairs/ch (~0.1 s/ch); "
    "Normal / Smooth = 3,000 pts/ch (meter Normal) or 10,000 pts/ch (meter Full, set once in Scope Options).")
# The 199C's depth is node 35 alone (hardware-notes 199C-7): its sample count follows the timebase
SAMPLES_199C_ITEMS: tuple[tuple[str, str], ...] = (
    ("300 pts (Glitch detect)", "glitch detect"),
    ("Up to 3,000 pts (Normal)", "normal"),
    ("Up to 3,000 pts (Smooth)", "smooth"),
)
SAMPLES_199C_TIP = (
    "Waveform capture size (Acquisition mode). Glitch detect: 300 min/max pairs per input. Normal / Smooth: up to "
    "3,000 16-bit samples per input; 2,400 at 10 µs/div and slower, 1,200 at 200 ns/div. From about 100 ms/div a "
    "capture may be part of a sweep. AUTO switches glitch detect back on.")
REPLAY_CAPTURE_TIP = ("Capture this past screen into the library. On a 199C a past screen is 300 min/max pairs, "
                      "whatever the Depth.")
REPLAY_EMPTY_TIP = ("The meter's replay buffer is empty (Back to live empties it); it refills while the meter is "
                    "live: press Refresh")
REPLAY_LIVE_TIP = ("Leave Replay: the meter acquires live again. This empties the meter's replay buffer, which "
                   "refills while live.")


def _number(value: float | None) -> str:
    return MISSING if value is None else f"{value:g}"


def _reading(value: float | None, at: float | None, unit: str | None = None) -> str:
    """A reading, in its unit when known, with the time the meter took it when it keeps one (TrendPlot max, avg
    and min)."""
    text = reading_text(value, unit)
    return text if at is None or value is None else f"{text} (at {_number(at)} s)"


def _clock_off(then: datetime) -> str:
    """How far the meter's clock is from this PC, in words a person can act on."""
    seconds = abs((datetime.now() - then).total_seconds())
    if seconds <= CLOCK_OFF_S:          # off by more than CLOCK_OFF_S is what is worth a word (and the amber mark)
        return ""
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} hours"
    if seconds < 730 * 86400:
        return f"{seconds / 86400:.0f} days"
    return f"{seconds / (365.25 * 86400):.1f} years"


def _dated_filename(instrument_id: str, suffix: str, now: datetime | None = None) -> str:
    ts = datetime.now() if now is None else now
    return f"{instrument_id}{suffix}-{ts:%Y-%m-%d_%H-%M-%S}"


def proposed_screenshot_name(instrument_id: str, now: datetime | None = None) -> str:
    """Proposed PNG filename for a meter screenshot at `now` (default: PC local time)."""
    return f"{_dated_filename(instrument_id, '-screen', now)}.png"


def proposed_setup_name(instrument_id: str, now: datetime | None = None) -> str:
    """Proposed setup filename for a meter setup at `now` (default: PC local time)."""
    return f"{_dated_filename(instrument_id, '', now)}.fluke-setup.json"


def _capture_label(capture, settings: dict, fallback: str, inputs: tuple[str, ...] = ("A", "B")) -> str:
    """Channel label ("A", "B", "A+B" - or "A+B+C+D" on a four-input meter) matching the traces
    actually captured, named by the labels the capture itself carries and the model's own inputs."""
    chs = sorted(getattr(capture, "traces", {}) or {})
    letters: list[str] = []
    for ch in chs:
        label = str(settings.get(f"Channel {ch} label") or "").strip()
        if not label and 1 <= ch <= len(inputs):
            label = inputs[ch - 1]
        if not label:                             # a trace this meter names no input for
            return fallback
        letters.append(label)
    return "+".join(letters) if letters else fallback


class _OptionPillDelegate(QStyledItemDelegate):
    """Paints key-value table rows in the visual style of option selections: muted form label in column 0
    and rounded recessed value pills in columns 1+ (no spreadsheet gridlines or harsh cell borders)."""

    def __init__(self, dark: bool, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._dark = dark

    def set_dark(self, dark: bool) -> None:
        self._dark = dark

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setFont(option.font)
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        fm = option.fontMetrics
        if index.column() == 0:
            color = QColor("#9aa3b2" if self._dark else "#5a6372")
            painter.setPen(color)
            r = option.rect.adjusted(2, 0, -6, 0)
            elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, r.width()))
            painter.drawText(r, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
        else:
            pill = QRectF(option.rect.adjusted(2, 2, -2, -2))
            bg = QColor("#171a21" if self._dark else "#f4f6fa")
            border = QColor("#353b4a" if self._dark else "#cfd5df")
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(pill, 4.0, 4.0)

            fg_role = index.data(Qt.ItemDataRole.ForegroundRole)
            if isinstance(fg_role, QBrush):
                fg = fg_role.color()
            elif isinstance(fg_role, QColor):
                fg = fg_role
            elif not text or text == MISSING:
                fg = QColor("#6b7385" if self._dark else "#8e97a8")
            else:
                fg = QColor("#e6e9ef" if self._dark else "#181c24")
            painter.setPen(fg)
            inner = option.rect.adjusted(9, 0, -9, 0)
            elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, inner.width()))
            painter.drawText(inner, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
        painter.restore()

    def sizeHint(self, option, index) -> QSize:
        base = super().sizeHint(option, index)
        h = max(base.height() + 4, 24)
        w = base.width() + (10 if index.column() == 0 else 18)
        return QSize(w, h)


class FlukePanel(QWidget):
    """One meter: its settings, its numbers, its captures and the meter's own actions."""

    capture_saved = Signal(object)          # CaptureRecord
    message = Signal(str)
    settings_changed = Signal()             # the panel re-read what its meter is set to: a lane re-reads it
    setup_replaced = Signal()               # the person gave the meter another whole setup from here (a recall,
                                            # a file, the default): an earlier refusal is about a setup it left
    bench_capture_done = Signal(object, object, object)   # Capture all: tag, CaptureRecord | None, reason
    saves_finished = Signal()               # no save tasks remain in flight on this panel

    _ask_refresh = Signal()
    record_changed = Signal(object)         # CaptureRecord (math rewritten on the shown capture)
    _ask_read_setup = Signal()
    _ask_capture = Signal(str, bool, object, object)
    _ask_action = Signal(str)
    _ask_store_setup = Signal(int)
    _ask_recall_setup = Signal(int)
    _ask_list_memory = Signal()
    _ask_recall_capture = Signal(int, str, bool, object)
    _ask_save_setup = Signal(str)
    _ask_load_setup = Signal(str)
    _ask_screenshot = Signal(str)
    _ask_save_trend_log = Signal(str, str)    # channels, folder: the meter's TrendPlot as a log
    _ask_save_trend_log_stopping = Signal(str, str)   # the same, agreed to end a 199C's recording
    _ask_download_declined = Signal()          # the person said No to that: let go of anything held for it
    _ask_sync_clock = Signal()
    _ask_keypad = Signal(bool)
    _ask_set_settings = Signal(dict, int)   # one set of setting changes and its write id (R7-8) to the
                                            # worker's `set_settings`
    _ask_live_session = Signal(bool, int)   # continuous Live waveform streaming (on, session id)
    _ask_set_dmm = Signal(str, bool, str)   # Fluke 190-2ch dedicated DMM: function, relative, probe
    _ask_exit_dmm = Signal()                # Fluke 190-2ch: return from DMM to Scope mode
    _ask_replay_capture = Signal(int, object)   # a Replay meter: capture past screen <index> (0 newest), tag
    _to_ask_release = Signal()
    _to_override = Signal()

    def __init__(self, config: InstrumentConfig, library: Library, worker,
                 logs_dir: Path | str | None = None, parent: QWidget | None = None, device_math=None,
                 *, show_waveform: bool = False):
        super().__init__(parent)
        self.config = config
        self.library = library
        self.worker = worker
        # where a TrendPlot recording is downloaded to: the desk's log folder, which is what the Library
        # lists. None (a panel built without one) simply has nowhere to save to, and says so.
        self.logs_dir = Path(logs_dir) if logs_dir is not None else None
        self.instrument_id = config.id
        self.model = MODELS[config.model]
        self.display = self.model.display_name
        # What this meter is decides what this panel is: its inputs get the capture buttons, its
        # readings get the rows, its `captures` decide the Min/Max control, and `decodable_setup`
        # decides whether there is a decoded settings table at all.
        self._inputs = self.model.channels
        # The meter's profile, when this MetriDeck has one: the registers its `SS` and `RS` have, and whether
        # it has `CM` at all, are the profile's, not this panel's (review I2, I3). A meter with no profile is
        # driven as the Fluke 123 it always was.
        self._profile = PROFILES.get(config.model)
        self._is_190_2ch = bool(self._profile is not None and self._profile.setup_map == "190-2ch")
        # the Depth (Acquisition) combo: the 190-2ch's and the 199C's, each with its own words
        self._has_depth = bool(self._profile is not None and self._profile.setup_map in ("190-2ch", "199c"))
        # the Replay row: a model whose profile has the replay buffer, on a worker that can capture from it
        self._has_replay = bool(self._profile is not None and self._profile.has_replay
                                and hasattr(worker, "capture_replay"))
        # A 199C's TrendPlot is stopped by any QM or QW, and its recording's channels are its trend channels (R1,
        # R2), not its inputs. Whether a download may end a recording is the worker's to ask at download time.
        self._stops_recording = bool(self._profile is not None and self._profile.queries_stop_recording)
        self._trend_channels = tuple(self._profile.trend_trace) if self._stops_recording else self._inputs
        self._slot_readings = all("." not in name for name in self.model.readings)
        self._reading_rows: list[tuple[str, str]] = (
            [(name, name) for name in self.model.readings] if self._slot_readings else list(READINGS))
        self.messages: list[str] = []
        self._dark = True
        self._settings: dict[str, str] = {}
        self._readings: dict[str, float | None] = {}
        self._reading_info: dict[str, tuple[str, str | None]] = {}   # a slot meter: {slot: (source, unit)}
        self._clock: datetime | None = None
        self._status: StatusView | None = None
        self._reason: str | None = None
        self._failure: str | None = None
        self._busy = False
        self._saving: set = set()
        # tag -> (label, group, captures_dir, name, notes): name and notes are None for a Capture all request,
        # whose captures keep the panel's own name and no notes
        self._pending: dict[object, tuple[str, dict | None, object, str | None, str | None]] = {}
        self._meta_saves: dict[object, str] = {}     # save task -> the name typed for it (advance on success)
        self._bench_tag: object = None      # Capture all: the request that has not been answered yet
        self._bench_saving: object = None   # its save task, while that record is being written
        self._last_capture = None           # the capture this panel took last, for the bench lane to show
        self._last_capture_name: str | None = None
        self._last_capture_settings: dict | None = None
        self._last_capture_record = None    # its record, once saved: the math the bench lane draws is this one's
        self._request = 0
        self._keypad_locked = False
        self._raw_dialog = None
        self._memory_registers: list = []
        self._can_list_memory = False
        self._can_recall_capture = False
        self._can_download_recording = False    # this panel's worker can save a TrendPlot as a log
        self._downloading = 0                   # ... and how many it has been asked for, and has not ended yet
        self._can_live = False                  # this panel's worker supports Live waveform streaming
        self._can_dmm = False                   # this panel's worker supports 190-2ch dedicated DMM mode
        self._live_session = 0
        self._live_running = False
        self._live_paused = ""
        self._current_live = None               # (Capture, settings) of the latest Live frame
        # Whether the meter says its TrendPlot is recording, for a meter that decodes no setup to follow:
        # its worker probes the meter itself on each Refresh and answers here (review I1). None: not asked
        # or not answered yet.
        self._trend_active: bool | None = None
        self._save_pool = QThreadPool(self)         # one thread: saves finish in capture order
        self._save_pool.setMaxThreadCount(1)
        # ---- the settings form (task 7c): built when the worker first says the meter has writable settings
        self.settings_form: QWidget | None = None
        self.form_controls: dict[str, QWidget] = {}    # canonical setting name -> its one control ("A": its On box)
        self.form_boxes: list[QGroupBox] = []           # the input boxes and the trigger box, in order
        self._form_titled: list[tuple[QGroupBox, str]] = []   # boxes whose title is in a channel colour
        self._form_row = 0                             # where the form goes in the controls layout (above the table)
        self._writable: dict[str, tuple[str, ...]] = {}
        self._form_disabled: dict[str, str] = {}       # finding 4: rows the model's table names no write
                                                        # for (the 123's Trigger position), with the reason
        self._write_blocked = ""
        self._inflight: int | None = None               # R7-8: write id of the currently running write, or None
        self._writing = False                           # passive mirror of worker's writing(bool) signal
        self._next_write_id = 0                         # R7-8: every write is sent with the next id, and its
                                                        # terminal outcome comes back tagged with it
        self._write_failure = ""                        # a failed write's words, kept through its recovery read
        self._awaiting_fresh = False                    # finding 5: after a failed or uncertain write, edits
                                                        # wait for a fresh setup snapshot (the recovery read)
        self._missing_fields: set[str] = set()          # finding 5: fields the last read-back carried no key for
        self._form_error = ""                           # a typed value the form refused, in the status row
        self._form_readback: dict[str, str] = {}        # last read-back text per field, kept separate from e.shown
        self._settings_paused = False
        self._pending_settings: dict[str, tuple[str, QWidget, bool]] = {}  # name -> (intent, widget, picked)
        self._sent_settings: dict[str, str] = {}       # what the running write sent, for the read-back flash
        self._sent_widgets: dict[str, QWidget] = {}
        self._form_tips: dict[QWidget, str] = {}      # each form control's tip when all is well

        # ---- what the meter says ------------------------------------------------------------------
        self.identity_label = QLabel(f"{self.display} on {config.port}: {NO_METER}")
        self.identity_label.setTextFormat(Qt.PlainText)
        self.identity_label.setWordWrap(True)
        self.identity_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        # two lines while it shows: the column is narrow, and "in use by ..." wraps, so the line does not
        # jump in height. Hidden (green), it takes no room: the status row under the capture bar owns failures.
        self.status_label.setMinimumHeight(2 * self.status_label.fontMetrics().lineSpacing())
        # The meter's own HOLD (not the meter lock): shown while its status says `display_held`, hidden
        # when it clears. A meter with no HOLD never shows it: its worker never says it is held.
        self.held_label = QLabel(HELD_MESSAGE)
        self.held_label.setTextFormat(Qt.PlainText)
        self.held_label.setWordWrap(True)
        self.held_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.held_label.hide()
        # The readings wait while a 199C's TrendPlot records: its own words, shown in place of the numbers, and
        # gone as soon as a reading comes back (`READINGS_PAUSED`).
        self.paused_label = QLabel()
        self.paused_label.setTextFormat(Qt.PlainText)
        self.paused_label.setWordWrap(True)
        self.paused_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.paused_label.hide()
        # the settings wait the same way while a 199C's TrendPlot records (`SETTINGS_PAUSED`; ruling P17)
        self.settings_paused_label = QLabel()
        self.settings_paused_label.setTextFormat(Qt.PlainText)
        self.settings_paused_label.setWordWrap(True)
        self.settings_paused_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.settings_paused_label.hide()
        self._kv_delegate = _OptionPillDelegate(self._dark, self)
        self.settings_heading = QLabel("Settings")
        self.settings_heading.setTextFormat(Qt.PlainText)
        self.settings_heading.setWordWrap(True)     # the 190's note is long: it wraps, and does not widen the pane
        self.settings_heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.settings_table = self._table(0, ("Setting", "Value"), hide_header=True)
        self.settings_box = QGroupBox("Settings")
        sb_lay = QVBoxLayout(self.settings_box)
        sb_lay.setContentsMargins(0, 2, 0, 2)
        sb_lay.setSpacing(2)
        sb_lay.addWidget(self.settings_table)
        if not self.model.decodable_setup:
            # no decoded setup to show, so no empty table: the heading says why, and Raw setup shows the bytes
            self.settings_heading.setText(
                "Settings: not decoded for this meter (Raw setup… shows the meter's own bytes)")
            self.settings_table.hide()
            self.settings_box.hide()
        else:
            self.settings_heading.hide()
        reading_columns = ("Reading", "Value") if self._slot_readings else ("Reading", "A", "B")
        self.readings_table = self._table(len(self._reading_rows), reading_columns, hide_header=self._slot_readings)
        self.readings_table.verticalHeader().setVisible(False)
        self.readings_table.setWordWrap(False)
        for row, (label, _key) in enumerate(self._reading_rows):
            self.readings_table.setItem(row, 0, QTableWidgetItem(label))
        self._fit_readings_height()
        self.readings_box = QGroupBox("Readings")
        rb_lay = QVBoxLayout(self.readings_box)
        rb_lay.setContentsMargins(0, 2, 0, 2)
        rb_lay.setSpacing(4)
        rb_lay.addWidget(self.paused_label)
        rb_lay.addWidget(self.readings_table)
        self.clock_label = QLabel()
        self.clock_label.setTextFormat(Qt.PlainText)
        self.clock_label.setWordWrap(True)
        self.clock_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.read_at_label = QLabel(NOT_READ_YET)       # when the meter was last read, as the Hantek's header says
        self.read_at_label.setTextFormat(Qt.PlainText)
        self.read_at_label.setWordWrap(True)
        self.read_at_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._read_at: datetime | None = None
        self._readings_stale = False                     # the numbers on show are not the latest read's
        self._readings_read_at: datetime | None = None   # when the numbers were last read, not the settings
        self.status_row = StatusRow()                   # busy, saving or failed: the bar's last row

        # ---- what the panel asks for ---------------------------------------------------------------
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.raw_setup_button = QPushButton("Raw setup…")
        self.raw_setup_button.clicked.connect(self.read_setup)
        self.capture_buttons: dict[str, QPushButton] = {}   # label ("A", "A+B", "A+B+C+D") -> button
        self._capture_channels: dict[str, str] = {}         # label -> the letters to capture
        for letter in self._inputs:
            self._add_capture_button(letter, letter)
        self._combo_label = "+".join(self._inputs)
        self._add_capture_button(self._combo_label, "".join(self._inputs))
        self._name_123_buttons()
        self.primary_capture_button = self.capture_buttons[self._combo_label]   # A+B / A+B+C+D, the bar's first
        self.meta = CaptureMeta(f"{self.display} 1")
        self.live_button = QPushButton("Live")
        self.live_button.setCheckable(True)
        self.live_button.setToolTip("Show the signal continuously; frames are not saved (L)")
        self.live_button.toggled.connect(self._on_live)
        self.save_frame_button = QPushButton("Save current frame")
        self.save_frame_button.setEnabled(False)
        self.save_frame_button.setToolTip("Save the latest Live frame to the library")
        self.save_frame_button.clicked.connect(self._save_live_frame)
        self.live_label = QLabel()
        self.live_label.setTextFormat(Qt.PlainText)
        self.live_label.setWordWrap(True)
        self.live_label.hide()
        self.samples_label = QLabel("Depth")
        self.samples_combo = QComboBox()
        is_199c = self._profile is not None and self._profile.setup_map == "199c"
        for label_txt, canonical in (SAMPLES_199C_ITEMS if is_199c else SAMPLES_190_ITEMS):
            self.samples_combo.addItem(label_txt, canonical)
        self._samples_tip = SAMPLES_199C_TIP if is_199c else SAMPLES_190_TIP
        self.samples_combo.setToolTip(self._samples_tip)
        self.samples_combo.activated.connect(self._on_samples_picked)
        if not self._has_depth:
            self.samples_label.hide()
            self.samples_combo.hide()
        # the Replay row: pick a past screen of the meter's replay buffer, capture it, or go back to live
        self.replay_label = QLabel("Replay")
        self.replay_spin = QSpinBox()
        self.replay_spin.setRange(-99, 0)
        self.replay_spin.setValue(-1)
        self.replay_spin.setToolTip("Which past screen: 0 is the newest, -1 the one before it")
        self.replay_count_label = QLabel("of – screens")
        self.replay_capture_button = QPushButton("Capture frame")
        self.replay_capture_button.setToolTip(REPLAY_CAPTURE_TIP)
        self.replay_capture_button.clicked.connect(self.capture_replay_frame)
        self.replay_live_button = QPushButton("Back to live")
        self.replay_live_button.setToolTip(REPLAY_LIVE_TIP)
        self._replay_screens: int | None = None     # the buffer as last read (None: not read yet)
        self._meter_held = False                    # the meter's own HOLD: Replay shows a held screen
        self.replay_live_button.clicked.connect(lambda: self.run_action("arm"))
        self._replay_widgets = (self.replay_label, self.replay_spin, self.replay_count_label,
                                self.replay_capture_button, self.replay_live_button)
        if not self._has_replay:
            for widget in self._replay_widgets:
                widget.hide()
        self.minmax_check = QCheckBox("Min/Max (deep)")
        self.minmax_check.setToolTip("Ask for the min/max record as well, the meter's deepest capture")
        if "minmax" not in self.model.captures:     # a meter with no min/max record has nothing to ask for
            self.minmax_check.hide()
        self.auto_set_button = self._action_button("Auto set", "auto_set")
        self.arm_button = self._action_button("Arm", "arm")
        self.force_trigger_button = self._action_button("Force trigger", "force_trigger")
        self.screenshot_button = QPushButton("Screenshot…")
        self.screenshot_button.clicked.connect(self._screenshot_to_file)
        # The meter's TrendPlot, downloaded as a log: it belongs with the captures, and it is offered only
        # while the meter says a recording is running (ruling L8: its times are the meter's own).
        self.trend_log_button = QPushButton("Download recording")
        self.trend_log_button.clicked.connect(self.download_recording)
        self.clock_button = QPushButton("Sync clock")
        self.clock_button.clicked.connect(self.sync_clock)
        self.keypad_button = QPushButton("Lock keypad")
        self.keypad_button.clicked.connect(lambda _=False: self.set_keypad(not self._keypad_locked))
        self.save_setup_button = QPushButton("Save setup…")
        self.save_setup_button.clicked.connect(self._save_setup_to_file)
        self.load_setup_button = QPushButton("Load setup…")
        self.load_setup_button.clicked.connect(self._load_setup_from_file)
        self.meter_menu = QMenu("Meter", self)
        self.meter_menu.setToolTipsVisible(True)      # so a disabled action says why, on hover (ruling G2)
        self._build_meter_menu()
        self.meter_button = QPushButton("Meter")
        self.meter_button.setMenu(self.meter_menu)

        self.memory_box = QGroupBox("Saved memory")
        self.memory_box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.memory_combo = QComboBox()
        self.memory_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.memory_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.memory_combo.setMinimumContentsLength(8)
        for reg in self._store_registers():
            self.memory_combo.addItem(f"Register {reg}", reg)
        self.list_memory_button = QPushButton("Scan")
        self.list_memory_button.clicked.connect(self.list_memory_registers)
        self.recall_capture_button = QPushButton("Recall & capture")
        self.recall_capture_button.clicked.connect(self.recall_selected_memory)
        mem_layout = QVBoxLayout(self.memory_box)
        mem_layout.setContentsMargins(0, 2, 0, 2)
        mem_layout.setSpacing(4)
        mem_layout.addWidget(self.memory_combo)
        mem_btns = QHBoxLayout()
        mem_btns.setSpacing(4)
        mem_btns.addWidget(self.list_memory_button)
        mem_btns.addWidget(self.recall_capture_button)
        mem_layout.addLayout(mem_btns)
        self._supports_memory_list = (self._profile is None or self._profile.qs_registers is not None)
        if not self._supports_memory_list:
            self.memory_box.hide()

        self.sync_clock_button = self.clock_button      # one button: the clock's own, marked when the meter is off

        # ---- the layout ---------------------------------------------------------------------------
        controls = QVBoxLayout()
        controls.setContentsMargins(3, 6, 3, 6)     # the column's own margins count in its width (CONTROLS_MAX_W)
        controls.setSpacing(6)
        controls.addWidget(self.identity_label)
        controls.addWidget(self.status_label)
        controls.addWidget(self.held_label)
        controls.addWidget(self.settings_paused_label)
        row = QHBoxLayout()
        row.addWidget(self.read_at_label, 1)
        row.addWidget(self.refresh_button)
        row.addWidget(self.raw_setup_button)
        controls.addLayout(row)
        controls.addWidget(self.settings_heading)
        self._form_row = controls.count()      # the settings form, when it is built, goes in above the table
        controls.addWidget(self.settings_box)
        controls.addWidget(self.readings_box)
        self.controls_box = QGroupBox("Meter controls")
        cb_lay = QVBoxLayout(self.controls_box)
        cb_lay.setContentsMargins(0, 2, 0, 2)
        cb_lay.setSpacing(4)
        clock_row = QHBoxLayout()
        clock_row.addWidget(self.clock_label, 1)
        clock_row.addWidget(self.clock_button)
        cb_lay.addLayout(clock_row)
        actions = QGridLayout()             # two to a row: three columns would make the controls column ~490 px
        actions.setHorizontalSpacing(3)
        actions.setVerticalSpacing(4)
        for index, button in enumerate((self.auto_set_button, self.arm_button, self.force_trigger_button,
                                        self.screenshot_button, self.keypad_button, self.meter_button,
                                        self.save_setup_button, self.load_setup_button)):
            actions.addWidget(button, index // ACTION_COLUMNS, index % ACTION_COLUMNS)
        cb_lay.addLayout(actions)
        controls.addWidget(self.controls_box)
        controls.addWidget(self.memory_box)
        controls.addStretch(1)
        box = QWidget()
        box.setLayout(controls)
        scroll = setup_form.scroll_column(box)
        self.scroll = scroll

        self.view = WaveformView()
        self.view.set_channel_names({n: letter for n, letter in enumerate(self._inputs, start=1)})
        # this meter's math setup, by its instrument id: saved with every capture, rewritten onto the shown one
        self.math_keeper = MathKeeper(self, config.id, self.view, library, device_math,
                                      self._math_failed, on_rewritten=self._on_math_rewritten)
        self.view.set_empty_text(f"{self.display} on {config.port}: capture {', '.join(self._inputs)} "
                                 f"or {self._combo_label}.")
        self._waveform_visible = bool(show_waveform)
        self.waveform_view_button = QPushButton("Meter view" if self._waveform_visible else "Waveform view")
        self.waveform_view_button.setCheckable(True)
        self.waveform_view_button.setChecked(self._waveform_visible)
        self.waveform_view_button.setToolTip(
            "Switch back to the digital Meter readout view"
            if self._waveform_visible
            else "Switch to the ScopeMeter waveform plot view"
        )
        self.waveform_view_button.toggled.connect(self.set_waveform_visible)

        self.meter_view = self._build_meter_view()

        # the main canvas column (left side in Option B): capture bar above the meter readout / waveform view.
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(10, 8, 10, 6)
        rl.setSpacing(6)
        self.primary_capture_button.setMinimumWidth(110)
        self.primary_capture_button.setStyleSheet(capture_style(self._dark))
        # two rows of options, not one: a four-input meter's six capture buttons plus Min/Max and Download
        # recording would need ~970 px, and that width would squeeze the controls column out of a 1280 px window
        captures = QHBoxLayout()
        captures.setSpacing(6)
        captures.addWidget(self.primary_capture_button)
        for button in self.capture_buttons.values():
            if button is not self.primary_capture_button:
                captures.addWidget(button)
        captures.addStretch(1)
        captures.addWidget(self.waveform_view_button)
        rl.addLayout(captures)
        options = QHBoxLayout()
        options.setSpacing(6)
        options.addWidget(self.live_button)
        options.addWidget(self.save_frame_button)
        options.addWidget(self.samples_label)
        options.addWidget(self.samples_combo)
        options.addWidget(self.minmax_check)
        options.addStretch(1)
        options.addWidget(self.trend_log_button)
        rl.addLayout(options)
        replay_row = QHBoxLayout()              # a third row: a Replay meter's past screens
        replay_row.setSpacing(6)
        for widget in self._replay_widgets:
            replay_row.addWidget(widget)
        replay_row.addStretch(1)
        rl.addLayout(replay_row)
        rl.addWidget(self.meta)
        rl.addWidget(self.status_row)
        rl.addWidget(self.live_label)
        rl.addWidget(self.meter_view, 1)
        rl.addWidget(self.view, 1)
        self.view.setVisible(self._waveform_visible)
        self.meter_view.setVisible(not self._waveform_visible)
        self._paint_meter_view()
        split = setup_form.split(scroll, right)
        self.splitter = split
        self.controls_toggle = setup_form.make_controls_toggle(scroll, split)
        options.addWidget(self.controls_toggle)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(split)

        # ---- the worker's results, and our requests to it ------------------------------------------
        for signal, slot in (
                ("busy", self._on_busy), ("failed", self._on_failed), ("identity", self._on_identity),
                ("settings", self._on_settings), ("readings", self._on_readings),
                ("setup_block", self._on_setup_block), ("clock", self._on_clock),
                ("captured", self._on_captured), ("capture_skipped", self._on_capture_skipped),
                ("screenshot_saved", self._tell), ("setup_saved", self._tell), ("released", self._on_released)):
            getattr(self.worker, signal).connect(slot)
        if hasattr(self.worker, "capture_failed"):      # which capture a refusal is the answer to
            self.worker.capture_failed.connect(self._on_capture_failed)
        if hasattr(self.worker, "held"):                # the meter's own display HOLD, as its status says it
            self.worker.held.connect(self._on_held)
        if hasattr(self.worker, "trend"):               # whether a TrendPlot is recording, for a meter that
            self.worker.trend.connect(self._on_trend)   # decodes no setup of its own (review I1)
        if hasattr(self.worker, "reading_info"):        # what each display slot holds, and its unit (a slot meter)
            self.worker.reading_info.connect(self._on_reading_info)
        if hasattr(self.worker, "reading_config_failed"):   # a DMM function the meter did not take
            self.worker.reading_config_failed.connect(self._on_reading_config_failed)
        if hasattr(self.worker, "readings_paused"):     # a 199C's readings wait while its TrendPlot records
            self.worker.readings_paused.connect(self._on_readings_paused)
        if hasattr(self.worker, "readings_failed"):     # the readings (not the clock, not a save) did not come
            self.worker.readings_failed.connect(self._readings_not_current)
        if hasattr(self.worker, "readings_stale"):      # a display that changed during the read: values stay, stale
            self.worker.readings_stale.connect(self._on_readings_stale)
        if hasattr(self.worker, "settings_paused"):     # and its settings, which it asks no QS about
            self.worker.settings_paused.connect(self._on_settings_paused)
        if hasattr(self.worker, "writable"):            # the settings the form may pick, on each Refresh (7b)
            self.worker.writable.connect(self._on_writable)
        if hasattr(self.worker, "write_blocked"):       # why writes are refused now ("" when allowed), R7-2
            self.worker.write_blocked.connect(self._on_write_blocked)
        if hasattr(self.worker, "settings_written"):    # the read-back after a set, and the backup's path
            self.worker.settings_written.connect(self._on_settings_written)
        if hasattr(self.worker, "auto_left"):           # a write took a 199C out of AUTO first: say how
            self.worker.auto_left.connect(self._on_auto_left)
        if hasattr(self.worker, "writing"):             # a settings write is running (ruling R7-5): the form
            self.worker.writing.connect(self._on_writing)   # stays usable, the meter's other actions do not
        if hasattr(self.worker, "settings_write_failed"):   # a failed write's own terminal outcome (R7-7)
            self.worker.settings_write_failed.connect(self._on_settings_write_failed)
        if hasattr(self.worker, "set_settings"):
            self._ask_set_settings.connect(self.worker.set_settings)
        if hasattr(self.worker, "done"):
            self.worker.done.connect(self._on_worker_done)
        if hasattr(self.worker, "memory_registers"):
            self.worker.memory_registers.connect(self._on_memory_registers)
        if hasattr(self.worker, "list_memory_registers"):
            self._ask_list_memory.connect(self.worker.list_memory_registers)
            self._can_list_memory = True
        if hasattr(self.worker, "recall_and_capture"):
            self._ask_recall_capture.connect(self.worker.recall_and_capture)
            self._can_recall_capture = True
        # a TrendPlot download is a worker job like any other: its path and anything the meter's clock has
        # to say about its times come back here, and it asks through this panel's own worker
        if hasattr(self.worker, "save_trend_log"):
            self._ask_save_trend_log.connect(self.worker.save_trend_log)
            self._can_download_recording = True
        if hasattr(self.worker, "save_trend_log_stopping"):
            self._ask_save_trend_log_stopping.connect(self.worker.save_trend_log_stopping)
        if hasattr(self.worker, "download_needs_consent"):    # a 199C's download would end a recording
            self.worker.download_needs_consent.connect(self._on_download_needs_consent)
            self._ask_download_declined.connect(self.worker.download_declined)
        for signal, slot in (("trend_log_saved", self._on_trend_log_saved),
                             ("trend_log_notice", self._tell),
                             ("trend_log_ended", self._on_trend_log_ended)):
            if hasattr(self.worker, signal):
                getattr(self.worker, signal).connect(slot)
        # a worker with `capture_failed` answers a Capture all request itself, by its tag: a bare `failed`
        # is then something else the meter was doing, and never that request's answer
        self._tagged_failures = hasattr(self.worker, "capture_failed")
        if hasattr(self.worker, "set_live_session") and hasattr(self.worker, "live_frame"):
            self._can_live = True
            self._ask_live_session.connect(self.worker.set_live_session)
            self.worker.live_frame.connect(self._on_live_frame)
            if hasattr(self.worker, "live_state"):
                self.worker.live_state.connect(self._on_live_state)
        else:
            self.live_button.hide()
            self.save_frame_button.hide()
        if self._has_replay:
            self._ask_replay_capture.connect(self.worker.capture_replay)
            if hasattr(self.worker, "replay_state"):
                self.worker.replay_state.connect(self._on_replay_state)
        if self._is_190_2ch and hasattr(self.worker, "set_dmm") and hasattr(self.worker, "exit_dmm"):
            self._can_dmm = True
            self._ask_set_dmm.connect(self.worker.set_dmm)
            self._ask_exit_dmm.connect(self.worker.exit_dmm)
        self._ask_refresh.connect(self.worker.refresh)
        self._ask_read_setup.connect(self.worker.read_setup)
        self._ask_capture.connect(self.worker.capture)
        self._ask_action.connect(self.worker.run_action)
        self._ask_store_setup.connect(self.worker.store_setup)
        self._ask_recall_setup.connect(self.worker.recall_setup)
        self._ask_save_setup.connect(self.worker.save_setup)
        self._ask_load_setup.connect(self.worker.load_setup)
        self._ask_screenshot.connect(self.worker.save_screenshot)
        self._ask_sync_clock.connect(self.worker.sync_clock)
        self._ask_keypad.connect(self.worker.set_keypad)
        self._to_ask_release.connect(self.worker.ask_release)
        self._to_override.connect(self.worker.override)
        # Fluke 190-2ch shows the Hantek-style channel & trigger cards right away (disabled until first read).
        if self._is_190_2ch:
            self._writable = writable_choices(self.config.model, {})
            if self._writable:
                self._build_settings_form()
        self._fit_settings_height()
        self._paint_status()
        self._paint_clock()
        self._paint_controls()

    # ---- building the panel ----------------------------------------------------------------------
    def _table(self, rows: int, headers: tuple[str, ...], *, hide_header: bool = False) -> QTableWidget:
        table = QTableWidget(rows, len(headers))
        table.setObjectName("flukeKVTable")
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionMode(QTableWidget.NoSelection)
        table.setFocusPolicy(Qt.NoFocus)
        table.setShowGrid(False)
        table.setFrameShape(QFrame.NoFrame)
        table.verticalHeader().setVisible(False)
        table.setItemDelegate(self._kv_delegate)
        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for col in range(1, len(headers)):
            hdr.setSectionResizeMode(col, QHeaderView.Stretch)
        hdr.setStretchLastSection(True)
        hdr.setVisible(not hide_header)
        return table

    def is_waveform_visible(self) -> bool:
        """Whether the ScopeMeter waveform plot pane is currently shown."""
        return self._waveform_visible

    def set_waveform_visible(self, visible: bool) -> None:
        """Toggle between the default Meter readout view and the ScopeMeter waveform plot."""
        want = bool(visible)
        self._waveform_visible = want
        with QSignalBlocker(self.waveform_view_button):
            self.waveform_view_button.setChecked(want)
        self.waveform_view_button.setText("Meter view" if want else "Waveform view")
        self.waveform_view_button.setToolTip(
            "Switch back to the digital Meter readout view"
            if want
            else "Switch to the ScopeMeter waveform plot view"
        )
        self.view.setVisible(want)
        self.meter_view.setVisible(not want)

    def _build_meter_view(self) -> QWidget:
        """High-visibility live digital readout pane shown by default in the Meters tab.

        It scrolls rather than squashes: the Meters workbench can be dragged short (its stack ignores its
        panels' minimum heights so the watch deck above can grow), and a plain layout then compresses the
        readout cards below their contents, clipping the large values. In a scroll area the cards keep their
        full height and the pane scrolls; with room to spare it still fills the column."""
        container = QWidget()
        container.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(2, 6, 2, 10)
        outer.setSpacing(10)

        self._dmm_bar: QWidget | None = None
        self.dmm_mode_combo: QComboBox | None = None
        self.dmm_rel_check: QCheckBox | None = None
        self.dmm_probe_combo: QComboBox | None = None
        self._dmm_card: dict[str, object] | None = None
        if self._is_190_2ch:
            dmm_bar = QWidget()
            dl = QHBoxLayout(dmm_bar)
            dl.setContentsMargins(0, 0, 0, 0)
            dl.setSpacing(6)
            dl.addWidget(QLabel("Meter input:"))
            self.dmm_mode_combo = QComboBox()
            self.dmm_mode_combo.addItem("Scope readings (R1–R4)", "")
            for fn_name in DMM_FUNCTIONS_190:
                self.dmm_mode_combo.addItem(f"4 mm DMM · {fn_name}", fn_name)
            self.dmm_mode_combo.setToolTip(
                "Switch between Scope display readings (R1–R4) and the dedicated 4 mm banana-jack DMM input"
            )
            self.dmm_mode_combo.activated.connect(self._on_dmm_controls_changed)
            dl.addWidget(self.dmm_mode_combo)
            self.dmm_rel_check = QCheckBox("Rel")
            self.dmm_rel_check.setToolTip("Enable DMM relative (Δ) measurement (QM 19)")
            self.dmm_rel_check.toggled.connect(self._on_dmm_controls_changed)
            self.dmm_rel_check.hide()
            dl.addWidget(self.dmm_rel_check)
            self.dmm_probe_combo = QComboBox()
            for probe_label in DMM_CURRENT_PROBES_190:
                self.dmm_probe_combo.addItem(probe_label, probe_label)
            self.dmm_probe_combo.setCurrentText("1 V/A")
            self.dmm_probe_combo.setToolTip("Current clamp probe ratio for 4 mm DMM current measurements")
            self.dmm_probe_combo.activated.connect(self._on_dmm_controls_changed)
            self.dmm_probe_combo.hide()
            dl.addWidget(self.dmm_probe_combo)
            dl.addStretch(1)
            self._dmm_bar = dmm_bar
            outer.addWidget(dmm_bar)

            dmm_frame = QFrame()
            dmm_frame.setFrameShape(QFrame.StyledPanel)
            dmm_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            dcl = QVBoxLayout(dmm_frame)
            dcl.setContentsMargins(16, 14, 16, 14)
            dcl.setSpacing(6)
            dmm_hdr = QLabel("Multimeter (4 mm DMM)")
            dmm_hdr.setTextFormat(Qt.PlainText)
            dmm_hdr_font = QFont(dmm_hdr.font())
            dmm_hdr_font.setBold(True)
            dmm_hdr_font.setPointSize(12)
            dmm_hdr.setFont(dmm_hdr_font)
            dmm_val = QLabel(MISSING)
            dmm_val.setTextFormat(Qt.PlainText)
            dmm_mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
            dmm_mono.setBold(True)
            dmm_mono.setPointSize(28)
            dmm_val.setFont(dmm_mono)
            dmm_sub = QLabel("")
            dmm_sub.setTextFormat(Qt.PlainText)
            dmm_sub_mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
            dmm_sub_mono.setPointSize(13)
            dmm_sub.setFont(dmm_sub_mono)
            dmm_meta = QLabel("")
            dmm_meta.setTextFormat(Qt.PlainText)
            dcl.addWidget(dmm_hdr)
            dcl.addWidget(dmm_val)
            dcl.addWidget(dmm_sub)
            dcl.addWidget(dmm_meta)
            dmm_frame.hide()
            self._dmm_card = {
                "frame": dmm_frame,
                "header": dmm_hdr,
                "value": dmm_val,
                "sub": dmm_sub,
                "meta": dmm_meta,
            }
            outer.addWidget(dmm_frame)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(10)
        self._meter_cards: dict[str, dict[str, object]] = {}

        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setBold(True)
        mono.setPointSize(24)

        sub_mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        sub_mono.setPointSize(12)

        keys = [key for _lbl, key in self._reading_rows] if self._slot_readings else ["A", "B"]
        for idx, key in enumerate(keys):
            card = QFrame()
            card.setFrameShape(QFrame.StyledPanel)
            card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 12, 14, 12)
            cl.setSpacing(6)

            hdr = QLabel(key if self._slot_readings else f"Channel {key}")
            hdr.setTextFormat(Qt.PlainText)
            hdr_font = QFont(hdr.font())
            hdr_font.setBold(True)
            hdr_font.setPointSize(11)
            hdr.setFont(hdr_font)

            val = QLabel(MISSING)
            val.setTextFormat(Qt.PlainText)
            val.setFont(mono)

            sub = QLabel("")
            sub.setTextFormat(Qt.PlainText)
            sub.setFont(sub_mono)

            stats = QLabel("")
            stats.setTextFormat(Qt.PlainText)
            stats.setWordWrap(True)
            stats.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

            cl.addWidget(hdr)
            cl.addWidget(val)
            cl.addWidget(sub)
            cl.addWidget(stats)
            cl.addStretch(1)

            accent = "ch1" if idx % 2 == 0 else "ch2"
            self._meter_cards[key] = {"frame": card, "header": hdr, "value": val, "sub": sub,
                                      "stats": stats, "accent": accent}
            grid.addWidget(card, idx // 2, idx % 2)

        outer.addLayout(grid)

        self._meter_summary_label = QLabel()
        self._meter_summary_label.setTextFormat(Qt.PlainText)
        self._meter_summary_label.setWordWrap(True)
        self._meter_summary_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        outer.addWidget(self._meter_summary_label)

        self._meter_hint_label = QLabel(
            "Meter mode active — press Refresh or Live All in the watch deck to stream readings. "
            "Toggle Waveform view above (or Capture) whenever you want to inspect a trace."
        )
        self._meter_hint_label.setTextFormat(Qt.PlainText)
        self._meter_hint_label.setWordWrap(True)
        self._meter_hint_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        outer.addWidget(self._meter_hint_label)
        outer.addStretch(1)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setWidget(container)
        return scroll

    def _paint_meter_view(self) -> None:
        if not hasattr(self, "_meter_cards"):
            return
        bg = "#252529" if self._dark else "#ffffff"
        border = "#3d3d45" if self._dark else "#d2d4dc"
        fg = "#f2f2f4" if self._dark else "#18181b"
        muted = colours.muted(self._dark)

        view_mode = self._settings.get("View")
        in_dmm = (
            self._is_190_2ch
            and (view_mode == "DMM" if view_mode else ("DMM" in self._readings))
        )
        if self._dmm_card is not None:
            dmm_frame: QFrame = self._dmm_card["frame"]
            dmm_hdr: QLabel = self._dmm_card["header"]
            dmm_val: QLabel = self._dmm_card["value"]
            dmm_sub: QLabel = self._dmm_card["sub"]
            dmm_meta: QLabel = self._dmm_card["meta"]
            dmm_accent = colours.trace("ch1", self._dark)
            dmm_frame.setStyleSheet(
                f"QFrame {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
            )
            dmm_hdr.setStyleSheet(f"color: {dmm_accent}; background: transparent; border: none;")
            dmm_val.setStyleSheet(f"color: {fg}; background: transparent; border: none;")
            dmm_sub.setStyleSheet(f"color: {muted}; background: transparent; border: none;")
            dmm_meta.setStyleSheet(f"color: {muted}; background: transparent; border: none;")
            if in_dmm:
                fn_label = self._settings.get("DMM function", "")
                dmm_hdr.setText(f"Multimeter (4 mm DMM) · {fn_label}" if fn_label else "Multimeter (4 mm DMM)")
                dmm_unit = self._reading_info.get("DMM", (None, None))[1]
                if dmm_unit is None:
                    dmm_unit = self._reading_info.get("R1", (None, None))[1]
                dmm_raw = self._readings.get("DMM", self._readings.get("R1"))
                dmm_val.setText(reading_text(dmm_raw, dmm_unit))
                if "DMM.rel" in self._readings:
                    rel_unit = self._reading_info.get("DMM.rel", (None, dmm_unit))[1]
                    dmm_sub.setText(f"Relative (Δ): {reading_text(self._readings.get('DMM.rel'), rel_unit)}")
                    dmm_sub.show()
                else:
                    dmm_sub.setText("")
                    dmm_sub.hide()
                meta_bits = ["Source: External 4 mm"]
                if self._settings.get("DMM auto-range"):
                    meta_bits.append(f"Auto-range: {self._settings['DMM auto-range']}")
                if self._settings.get("DMM probe"):
                    meta_bits.append(f"Probe: {self._settings['DMM probe']}")
                dmm_meta.setText("   ·   ".join(meta_bits))
                dmm_frame.show()
            else:
                dmm_frame.hide()

        for key, parts in self._meter_cards.items():
            frame: QFrame = parts["frame"]
            frame.setVisible(not in_dmm)
            hdr: QLabel = parts["header"]
            val: QLabel = parts["value"]
            sub: QLabel = parts["sub"]
            stats: QLabel = parts["stats"]
            accent_hex = colours.trace(str(parts["accent"]), self._dark)

            frame.setStyleSheet(
                f"QFrame {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
            )
            hdr.setStyleSheet(f"color: {accent_hex}; background: transparent; border: none;")
            val.setStyleSheet(f"color: {fg}; background: transparent; border: none;")
            sub.setStyleSheet(f"color: {muted}; background: transparent; border: none;")
            stats.setStyleSheet(f"color: {muted}; background: transparent; border: none;")

            if self._slot_readings:
                source, unit = self._reading_info.get(key, (None, None))
                hdr.setText(self._slot_label(key))
                val.setText(reading_text(self._readings.get(key), unit))
                sub.setText(f"Source: {source}" if source else "")
                sub.setVisible(bool(source))
                stats.setText("")
                stats.hide()
            else:
                unit = self._channel_unit(key)
                function = self._settings.get(f"{key} reading", "")
                shown_function = function if function and not function.startswith("unknown") else ""
                hdr.setText(f"Channel {key} · {shown_function}" if shown_function else f"Channel {key}")
                val.setText(_reading(self._readings.get(f"{key}.main"), None, unit))
                sub_txt = _reading(self._readings.get(f"{key}.sub"), None)
                sub.setText(f"Sub: {sub_txt}" if sub_txt != MISSING else "")
                sub.setVisible(sub_txt != MISSING)
                mn = _reading(self._readings.get(f"{key}.min"), self._readings.get(f"{key}.min_time"), unit)
                av = _reading(self._readings.get(f"{key}.avg"), self._readings.get(f"{key}.avg_time"), unit)
                mx = _reading(self._readings.get(f"{key}.max"), self._readings.get(f"{key}.max_time"), unit)
                stats.setText(f"Min {mn}   ·   Avg {av}   ·   Max {mx}")
                stats.show()

        summary_bits = [self.identity_label.text()]
        bench = self.bench_summary()
        if bench:
            summary_bits.append(bench)
        self._meter_summary_label.setText("  ·  ".join(bit for bit in summary_bits if bit))
        self._meter_summary_label.setStyleSheet(f"color: {fg};")
        self._meter_hint_label.setStyleSheet(f"color: {muted};")

    def _channel_unit(self, channel: str) -> str | None:
        """The unit of a 123-style input's main reading (and its TrendPlot max/avg/min): the function its decoded
        setup names (`A reading` / `B reading`). None until the setup has been read, for a function the bench
        never decoded ("unknown (..)"), and for a unitless one (crest factor) - never a guess."""
        if self._profile is None or self._profile.setup_map != "123":
            return None
        return READING_UNITS_123.get(self._settings.get(f"{channel} reading", "")) or None

    def _fit_readings_height(self) -> None:
        """Show the header (when visible) and every reading row without a vertical scrollbar."""
        self.readings_table.resizeRowsToContents()
        hdr = self.readings_table.horizontalHeader()
        hdr_h = hdr.sizeHint().height() if not hdr.isHidden() else 0
        rows_h = sum(self.readings_table.rowHeight(r) for r in range(self.readings_table.rowCount()))
        self.readings_table.setFixedHeight(hdr_h + rows_h + 2 * self.readings_table.frameWidth())

    def _fit_settings_height(self) -> None:
        """Size the read-only settings card cleanly to its rows, hiding it when empty under a settings form."""
        if not self.model.decodable_setup:
            self.settings_box.hide()
            return
        rows = self.settings_table.rowCount()
        if self.settings_form is not None:
            self.settings_heading.hide()
            self.settings_box.setTitle("Other settings")
            if rows == 0:
                self.settings_box.hide()
                return
            self.settings_box.show()
        else:
            self.settings_heading.hide()
            self.settings_box.setTitle("Settings")
            self.settings_box.show()
        self.settings_table.resizeRowsToContents()
        rows_h = sum(self.settings_table.rowHeight(r) for r in range(rows))
        cap = 220 if self.settings_form is not None else 135
        self.settings_table.setFixedHeight(min(max(rows_h, 28 if rows == 0 else rows_h), cap))

    def _capture_button(self, label: str) -> QPushButton:
        button = QPushButton(f"Capture {label}")
        button.clicked.connect(lambda _=False, text=label: self.capture(text))
        return button

    def _add_capture_button(self, label: str, letters: str) -> None:
        """One capture button, named for the inputs it takes ("A", "A+B+C+D") and kept under that label
        in `capture_buttons`, which is how this panel reaches them."""
        button = self._capture_button(label)
        self.capture_buttons[label] = button
        self._capture_channels[label] = letters

    def _name_123_buttons(self) -> None:
        """The three attribute names the Fluke 123's capture buttons have always had, for the code and the
        tests that reach a 123 panel by name. They are the same buttons `capture_buttons` holds; a meter with
        a different shape has no button of one of those names to give, and gets None."""
        self.capture_a_button = self.capture_buttons.get("A")
        self.capture_b_button = self.capture_buttons.get("B")
        self.capture_ab_button = self.capture_buttons.get("A+B")

    def _action_button(self, label: str, action: str) -> QPushButton:
        button = QPushButton(label)
        button.clicked.connect(lambda _=False, name=action: self.run_action(name))
        return button

    def _build_meter_menu(self) -> None:
        self._menu_action("Default setup…", lambda: self.run_action("default_setup", confirm=(
            "Default setup", "Set the meter back to its own default setup? The settings it has now are lost.")))
        for title, pick in (("Store setup", self.store_setup), ("Recall setup", self.recall_setup)):
            submenu = QMenu(title, self.meter_menu)         # parented: the menu owns it, not this function
            self.meter_menu.addMenu(submenu)
            for register in self._store_registers():
                submenu.addAction(QAction(str(register), submenu, triggered=lambda _=False, n=register, p=pick: p(n)))
        self._menu_action("Power off…", lambda: self.run_action("power_off", confirm=(
            "Power off", "Switch the meter off? MetriDeck cannot wake it: bring it back with its own "
            "power button.")))
        power_on = QAction("Power on", self)
        power_on.setEnabled(False)
        power_on.setToolTip(POWER_ON_TIP)
        power_on.setStatusTip(POWER_ON_TIP)
        self.meter_menu.addAction(power_on)
        self._menu_action("Reset…", lambda: self.run_action("reset", confirm=(
            "Reset the meter", "Reset the meter? It stops what it is doing and starts again.")))
        if self._profile is None or self._profile.has_clear_memory:
            self._menu_action("Clear memories…", lambda: self.run_action("clear_memory", confirm=(
                "Clear memories", f"Clear the meter's memories? This wipes its {len(self._store_registers())} "
                "saved setups, the waveforms it has captured and its saved screens.")))

    def _store_registers(self) -> range:
        """The setup registers to offer: the ones this meter's profile has - 1 to 15 for a Fluke 190 Series
        II (190 reference pp. 26, 48), 1 to 10 for a Fluke 123 - so a 15 is offered where the meter has one
        and nowhere it does not (review I2)."""
        return self._profile.store_registers if self._profile is not None else range(1, 11)

    def _menu_action(self, text: str, fn) -> QAction:
        action = QAction(text, self)
        action.triggered.connect(lambda _=False: fn())
        self.meter_menu.addAction(action)
        return action

    # ---- the values the panel shows ---------------------------------------------------------------
    def setting_values(self) -> dict[str, str]:
        return {self.settings_table.item(row, 0).text(): self.settings_table.item(row, 1).text()
                for row in range(self.settings_table.rowCount())}

    def reading_values(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self._slot_readings:
            for row, (name, _key) in enumerate(self._reading_rows):
                item = self.readings_table.item(row, 1)
                out[name] = "" if item is None else item.text()
            return out
        for row, (_label, key) in enumerate(self._reading_rows):
            for column, channel in enumerate(("A", "B"), start=1):
                item = self.readings_table.item(row, column)
                out[f"{channel}.{key}"] = "" if item is None else item.text()
        return out

    def raw_setup_text(self) -> str:
        return "" if self._raw_dialog is None else self._raw_dialog.text()

    @property
    def last_failure(self) -> str | None:
        """What the meter last said went wrong (None: nothing since the last good answer)."""
        return self._failure

    # ---- asking the meter --------------------------------------------------------------------------
    def refresh(self) -> None:
        """Read the meter again. Always allowed: it is how a meter panel retries after anything went wrong."""
        self._ask_refresh.emit()

    def read_setup(self) -> None:
        self._ask_read_setup.emit()

    def download_recording(self) -> None:
        """Ask for the meter's TrendPlot as a log: the inputs the meter itself says are on, into the log
        folder the Library lists. The download is the worker's - a recording of a day is a long transfer,
        and this window stays answerable while it runs - and its answer comes back as a message. For a meter
        whose setup decodes, the inputs are the ones its decoded settings say are on, as they always were;
        for one that decodes none, they are the profile's own inputs, the only inputs there are to offer
        (review I1).

        A 199C's download is of its trend channels (R1 and R2). The worker looks at the meter when the download is
        asked for: if a recording is running it asks the person first (`_on_download_needs_consent`), and only a
        yes lets it end the recording."""
        if self._recording_off_reason() is not None:
            return
        folder = str(self.logs_dir)
        if self._stops_recording:
            self._start_download(self._ask_save_trend_log, "".join(self._trend_channels), folder)
            return
        if self.model.decodable_setup:
            channels = active_channels(self._settings) or "AB"
        else:
            channels = "".join(self._inputs)
        self._start_download(self._ask_save_trend_log, channels, folder)

    def _start_download(self, ask, channels: str, folder: str) -> None:
        self._downloading += hasattr(self.worker, "trend_log_ended")     # else nothing says when it is over
        ask.emit(channels, folder)

    @Slot()
    def _on_trend_log_ended(self) -> None:
        self._downloading = max(0, self._downloading - 1)

    def _recording_off_reason(self) -> str | None:
        """Why "Download recording" would have nothing to download: no log folder to put one in, a meter
        that has not been read yet, or a meter that says it is recording nothing. Which of the meter's own
        answers says the last of those follows the meter: a model with a decoded setup is read from its
        `TrendPlot` setting, as a Fluke 123's always has been; a model that decodes no setup, or whose TrendPlot
        a query ends (a 199C, whose setup has no TrendPlot setting), is read from the TrendPlot probe its
        worker takes on each Refresh (review I1)."""
        if not self._can_download_recording:
            return "This panel cannot ask its meter for a recording"
        if self.logs_dir is None:
            return "No log folder is set: there would be nowhere to save the recording"
        if self._stops_recording:
            return None               # its worker reads the meter at download time, and asks if it must (review I3)
        if self.model.decodable_setup:
            if self._settings.get("TrendPlot") is None:
                return "Read the meter first (Refresh): its settings say whether a TrendPlot is running"
            if self._settings.get("TrendPlot", "").strip().lower() != "on":
                return "TrendPlot is off on the meter: it is recording nothing to download"
            return None
        if self._trend_active is None:
            return "Read the meter first (Refresh): this meter has not said whether a TrendPlot is running"
        if not self._trend_active:
            return "TrendPlot is off on the meter: it is recording nothing to download"
        return None

    def _input_on(self, letter: str) -> bool | None:
        val = self._settings.get(letter, "").strip().lower()
        if val == "on":
            return True
        if val == "off":
            return False
        return None

    def _input_off_reason(self, label: str) -> str | None:
        a_off = self._input_on("A") is False
        b_off = self._input_on("B") is False
        if label == "A" and a_off:
            if b_off:
                return "Both inputs A and B are off on the meter. Switch A or B on at the meter, then press Refresh."
            return "Input A is off on the meter. Switch A on at the meter (or capture B only), then press Refresh."
        if label == "B" and b_off:
            if a_off:
                return "Both inputs A and B are off on the meter. Switch A or B on at the meter, then press Refresh."
            return "Input B is off on the meter. Switch B on at the meter (or capture A only), then press Refresh."
        if label == "A+B" and (a_off or b_off):
            if a_off and b_off:
                return "Both inputs A and B are off on the meter. Switch A or B on at the meter, then press Refresh."
            if b_off:
                return "Input B is off on the meter. Switch B on at the meter (or capture A only), then press Refresh."
            return "Input A is off on the meter. Switch A on at the meter (or capture B only), then press Refresh."
        return None

    def capture(self, label: str | None = None) -> None:
        """Capture the input or inputs this button is named for; with no label, all of this meter's."""
        label = label or self._combo_label
        off_why = self._input_off_reason(label)
        if off_why is not None:
            self._failure = off_why
            self._tell(off_why)
            self._paint_status()
            self._paint_controls()
            return
        self._request += 1
        tag = self._request
        name, notes = self.meta.take()
        self._pending[tag] = (label, None, None, name, notes)
        self._ask_capture.emit(self._capture_channels[label], self.minmax_check.isChecked(), tag, None)
        self._paint_controls()

    def capture_replay_frame(self) -> None:
        """Capture the past screen the Replay box names: the worker selects it (`RP`), so the meter shows and
        holds it, and downloads the inputs that are on. The meter stays in Replay until Back to live."""
        self._request += 1
        tag = self._request
        name, notes = self.meta.take()
        self._pending[tag] = (self._combo_label, None, None, name, notes)
        self._ask_replay_capture.emit(self.replay_spin.value(), tag)
        self._paint_controls()

    @Slot(int, int)
    def _on_replay_state(self, screens: int, index: int) -> None:
        """The meter's replay buffer: how many screens it holds (the oldest is -(screens - 1)) and which is shown."""
        self.replay_count_label.setText(f"of {screens} screens")
        self.replay_spin.setMinimum(-(screens - 1) if screens > 0 else -99)
        self._replay_screens = screens
        self._paint_controls()

    def request_bench_capture(self, tag: object, group: dict | None = None, captures_dir=None) -> None:
        """Capture all: this meter's own capture of the inputs that are on at capture time (read from QS
        inside the worker's bench hold), saved as part of `group`. It waits `BENCH_WAIT_S` for the meter and
        is skipped, not started later, if the meter is not free by then.

        It asks and returns at once. The answer the bench waits for is `bench_capture_done`, exactly once per
        request - captured, refused, busy, cancelled, or never started because this panel is being closed."""
        if (tag in self._pending or self._bench_tag is not None
                or self._bench_saving is not None or self._inflight is not None):
            why = ("a settings write is running on this meter" if self._inflight is not None
                   else "this meter is already capturing")
            self.bench_capture_done.emit(tag, None, why)
            return
        self._bench_tag = tag
        self._pending[tag] = (self._combo_label, group, captures_dir, None, None)
        self._ask_capture.emit("", False, tag, BENCH_WAIT_S)
        self._paint_controls()

    def bench_saving(self) -> object:
        """The tag whose record this panel is still writing; None while it is capturing instead."""
        return self._bench_tag if self._bench_saving is not None else None

    def bench_capture_abandoned(self, tag: object) -> None:
        """The Capture all has answered this request itself - the run is closing and will write that this
        meter was skipped. So stop owing it, and drop the group it was to be saved under: a capture that
        turns up afterwards is an ordinary one, never a Library record of a run that skipped this meter."""
        if tag is not None and tag == self._bench_tag and self._bench_saving is None:
            self._bench_tag = None
            self._pending.pop(tag, None)
            self._paint_controls()

    def _end_bench(self, record, reason: str | None) -> None:
        """The one answer the outstanding Capture all request gets, from capture, save, failure or closing."""
        tag = self._bench_tag
        self._bench_tag, self._bench_saving = None, None
        if tag is not None and record is None:
            # answered with no record: the run will say this meter was skipped, so a capture that turns up
            # afterwards must not be saved into it (the scope's tab drops its group the same way)
            self._pending.pop(tag, None)
            self._paint_controls()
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

    def _on_math_rewritten(self, fresh) -> None:
        if self._last_capture_record is not None and self._last_capture_record.npz == fresh.npz:
            self._last_capture_record = fresh
        self.record_changed.emit(fresh)

    def bench_summary(self) -> str:
        """The few settings a bench lane shows for this meter, in the words its own panel uses: the timebase, the
        ranges and the trigger source where the meter has them, else its first four settings."""
        if not self.model.decodable_setup:
            return "settings not decoded for this meter"
        values = dict(self._settings)      # the full decoded mapping (R7-6): the table shows only what the
                                           # form does not, and the bench lane wants all of it
        if not values:
            return ""
        picked = [(name, values[name]) for name in BENCH_KEYS if name in values]
        if not picked:
            picked = list(values.items())[:4]
        return "  ".join(f"{name} {value}" for name, value in picked)

    def run_action(self, name: str, confirm: tuple[str, str] | None = None) -> None:
        """One of the meter's actions. The ones that destroy something or change its setup are asked about
        first, and every one of them is followed by a read: what it shows is what the meter is doing now."""
        if confirm is not None and not self._confirm(*confirm):
            return
        self._ask_action.emit(name)
        if name == "default_setup":
            self.setup_replaced.emit()
        if name in REFRESH_AFTER:
            self._ask_refresh.emit()

    def store_setup(self, register: int) -> None:
        self._ask_store_setup.emit(int(register))

    def recall_setup(self, register: int) -> None:
        self._ask_recall_setup.emit(int(register))
        self.setup_replaced.emit()
        self._ask_refresh.emit()                    # the meter is a different setup now

    def list_memory_registers(self) -> None:
        """Ask the meter which stored memory registers are occupied."""
        if not self._supports_memory_list or not self._can_list_memory:
            return
        self._ask_list_memory.emit()

    def recall_selected_memory(self) -> None:
        """Recall the selected saved memory register and capture its waveform traces into the Library."""
        if not self._supports_memory_list or not self._can_recall_capture:
            return
        reg = self.memory_combo.currentData()
        if reg is None:
            self._tell(f"{self.display}: no saved memory register selected")
            return
        if not self._confirm("Recall & capture", RECALL_CAPTURE_QUESTION.format(register=int(reg),
                                                                                display=self.display)):
            return
        self.recall_and_capture(int(reg))

    def recall_and_capture(self, register: int, label: str | None = None) -> None:
        """Recall stored register `register` and capture its traces under one hold. The worker backs up the
        setup the meter had first; the panel reads the meter again after, since it has another setup now."""
        if not self._can_recall_capture:
            return
        label = label or self._combo_label
        self._request += 1
        tag = self._request
        name, notes = self.meta.take()
        self._pending[tag] = (label, None, None, f"{name} (setup {int(register)})", notes)
        self._ask_recall_capture.emit(
            int(register), self._capture_channels[label], self.minmax_check.isChecked(), tag,
        )
        self.setup_replaced.emit()
        self._ask_refresh.emit()                    # the meter is a different setup now
        self._paint_controls()

    @Slot(object)
    def _on_memory_registers(self, registers: list) -> None:
        """Populate the memory dropdown with the occupied registers returned by `list_memory_registers()`."""
        self._memory_registers = list(registers or ())
        self.memory_combo.clear()
        if not self._memory_registers:
            self.memory_combo.addItem("No saved memories found", None)
            self._tell(f"{self.display}: no occupied saved memory registers found")
            self._paint_controls()
            return
        unshown = 0
        for entry in self._memory_registers:
            reg = int(getattr(entry, "register", 0))
            parts: list[str] = [f"Register {reg}"]
            text = str(getattr(entry, "text", "") or "").strip()
            settings = getattr(entry, "settings", None) or {}
            if not getattr(entry, "readable", True):
                unshown += 1
                parts.append("not shown by the meter, may hold a setup")
            elif text:
                parts.append(text.splitlines()[0][:28])
            elif settings.get("Timebase"):
                tb = settings.get("Timebase", "")
                ar = settings.get("A range", "")
                summary = f"{tb}, A {ar}" if ar else tb
                parts.append(summary)
            else:
                nodes = int(getattr(entry, "nodes", 0))
                parts.append(f"{nodes} nodes")
            self.memory_combo.addItem(" — ".join(parts), reg)
        shown = len(self._memory_registers) - unshown
        found = f"found {shown} occupied memory {'register' if shown == 1 else 'registers'}"
        if unshown:
            found += (f"; it would not show {unshown} more ({'it is' if unshown == 1 else 'they are'} listed: "
                      f"{'it' if unshown == 1 else 'each'} may hold a setup, and Recall & capture can still "
                      "recall it)")
        self._tell(f"{self.display}: {found}")
        self._paint_controls()

    def sync_clock(self) -> None:
        self._ask_sync_clock.emit()

    def set_keypad(self, locked: bool) -> None:
        self._keypad_locked = bool(locked)
        self.keypad_button.setText("Unlock keypad" if self._keypad_locked else "Lock keypad")
        self._ask_keypad.emit(self._keypad_locked)

    def ask_release(self) -> None:
        self._to_ask_release.emit()

    def override(self) -> None:
        self._to_override.emit()

    def _save_setup_to_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save the meter's setup",
                                              str(self.library.dir / proposed_setup_name(self.config.id)),
                                              "MetriDeck setup (*.fluke-setup.json)")
        if path:
            self._ask_save_setup.emit(path)

    def _load_setup_from_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Program a saved setup into the meter", str(self.library.dir),
                                              "MetriDeck setup (*.fluke-setup.json)")
        if not path:
            return
        # Choosing the file is not agreeing to lose what the meter is set to now: this writes its whole setup,
        # so it asks like the other destructive actions do.
        if not self._confirm("Program a saved setup into the meter",
                             "Write this setup into the meter? The settings it has now are replaced."):
            return
        self._ask_load_setup.emit(path)
        self.setup_replaced.emit()
        self._ask_refresh.emit()

    def _screenshot_to_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save the meter's screen",
                                              str(self.library.dir / proposed_screenshot_name(self.config.id)),
                                              "PNG image (*.png)")
        if path:
            self._ask_screenshot.emit(path)

    def _confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text, QMessageBox.StandardButton.Yes
                                    | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) \
            == QMessageBox.StandardButton.Yes

    # ---- what comes back ---------------------------------------------------------------------------
    @Slot(bool)
    def _on_busy(self, on: bool) -> None:
        self._busy = bool(on)
        self._paint_controls()

    @Slot(bool)
    def _on_writing(self, on: bool) -> None:
        """Passive mirror of the worker's `writing` signal; dispatch and gating use `_inflight` (R7-8)."""
        self._writing = bool(on)

    def _settle_mismatch(self, mismatch: dict) -> None:
        """A verified read-back mismatch, from the failed write itself (final review finding 6): the field shows
        what the meter actually has and flashes amber with no refresh. Every mismatched setting is then settled
        - even one with no decoded value - so a later snapshot equal to the value asked for flashes nothing."""
        names = [str(n) for n in mismatch.get("settings", ())]
        got = {str(n): str(v) for n, v in dict(mismatch.get("readback", {})).items() if str(n) in self.form_controls}
        if got and self.settings_form is not None:
            sent = {n: v for n, v in self._sent_settings.items() if n in got}
            self._show_form_values({**self._settings, **got}, sent, dict(self._sent_widgets))
        self._sent_settings = {n: v for n, v in self._sent_settings.items() if n not in names}
        self._sent_widgets = {n: w for n, w in self._sent_widgets.items() if n not in names}

    @Slot(str, int, object)
    def _on_settings_write_failed(self, why: str, write_id: int, mismatch: object = None) -> None:
        """A settings write went wrong: the write's own terminal outcome (R7-7, R7-8). Stale/duplicate
        ids are ignored; otherwise pending intents are dropped, the message is pinned over 'Working…'
        through the recovery read, and a fresh read is requested."""
        if write_id != self._inflight:
            return
        self._inflight = None
        if isinstance(mismatch, dict):
            self._settle_mismatch(mismatch)
        self._pending_settings.clear()
        # Finding 6: what the write sent stays as mismatch context - the recovery read flashes the fields
        # it touched amber where the meter's value differs - and is consumed when that read lands.
        self._awaiting_fresh = True                     # finding 5: edits wait for the fresh snapshot
        self._write_failure = why
        self._failure = why
        self._tell(why)
        QTimer.singleShot(0, self._ask_refresh.emit)     # a fresh read of the meter, once this is drawn
        self._paint_status()
        self._paint_controls()

    @Slot(str)
    def _on_failed(self, why: str) -> None:
        """One request went wrong. The thread is still running and the panel stays open: the text is the
        meter's own words, never a traceback.

        With a worker that reports a failed capture by its tag - every real one - a bare `failed` is not that
        capture's answer: it is something else the meter was doing, a read that went wrong on the way. So it
        leaves every pending capture, typed or a Capture all's, exactly as it was: `capture_failed`,
        `capture_skipped` or the capture itself answers that one, and keeps its name and notes.

        A failed settings write is not answered here: the worker says it once on `settings_write_failed`
        (ruling R7-7), tied to the write, with its backup path."""
        self._failure = why
        outstanding = list(self._pending)
        if not self._tagged_failures:
            self._pending.clear()           # no tags: a bare failure is the answer to what was asked
        self._tell(why)
        self._paint_status()
        self._paint_controls()
        if (not self._tagged_failures and any(tag == self._bench_tag for tag in outstanding)
                and self._bench_saving is None):
            self._end_bench(None, why)      # a Capture all is waiting on this request, whatever said no

    @Slot(str)
    def _on_identity(self, identity: str) -> None:
        self._failure = None
        self.identity_label.setText(format_fluke_identity(identity))
        self.identity_label.setToolTip(identity)
        self._paint_status()
        self._paint_controls()              # the status row too: it shows the failure it has just lost

    @Slot(object)
    def _on_settings(self, settings: dict) -> None:
        if not self.model.decodable_setup:
            # this meter's setup is not decoded, so there is nothing to show as decoded: a 123's table
            # wording on a Series II would be a made-up reading of another meter's bytes
            return
        self.settings_paused_label.hide()     # the settings came back: the meter is not recording them away
        self._settings_paused = False
        self._awaiting_fresh = False          # finding 5: a fresh snapshot has arrived - edits may go again
        self._apply_settings(settings)
        sent, widgets = self._sent_settings, self._sent_widgets
        if self._write_failure and sent:
            # Finding 6: the recovery read after a failed write flashes the fields that write touched -
            # green where the meter took the value, amber where it chose another - and consumes the context.
            self._sent_settings, self._sent_widgets = {}, {}
            self._show_form_values(self._settings, sent, widgets)
        else:
            self._show_form_values(self._settings)

    def _on_samples_picked(self, _index: int = -1) -> None:
        canonical = self.samples_combo.currentData()
        if not canonical or not self._has_depth:
            return
        self._pick("Acquisition", str(canonical), self.samples_combo, picked=True)

    def _sync_samples_combo(self) -> None:
        if not self._has_depth:
            return
        acq = self._settings.get("Acquisition", "")
        if not acq:
            return
        with QSignalBlocker(self.samples_combo):
            for idx in range(self.samples_combo.count()):
                if self.samples_combo.itemData(idx) == acq:
                    self.samples_combo.setCurrentIndex(idx)
                    break

    def _on_dmm_controls_changed(self, *_args) -> None:
        if not self._can_dmm or self.dmm_mode_combo is None:
            return
        fn = str(self.dmm_mode_combo.currentData() or "")
        is_current = fn.startswith("A ")
        if self.dmm_rel_check is not None:
            self.dmm_rel_check.setVisible(bool(fn))
        if self.dmm_probe_combo is not None:
            self.dmm_probe_combo.setVisible(is_current)
        if not fn:
            self._ask_exit_dmm.emit()
            return
        rel = bool(self.dmm_rel_check.isChecked()) if self.dmm_rel_check is not None else False
        probe = (
            str(self.dmm_probe_combo.currentData() or "")
            if is_current and self.dmm_probe_combo is not None
            else ""
        )
        self._ask_set_dmm.emit(fn, rel, probe)

    @Slot(str, str)
    def _on_reading_config_failed(self, slot: str, _reason: str) -> None:
        """The boxes go back to what the meter was last read as: the reason is said by the Meters page. The meter
        may have changed all the same, so it is read again."""
        if slot == "DMM" and self._is_190_2ch:
            self._sync_dmm_controls()
            QTimer.singleShot(0, self._ask_refresh.emit)

    def _sync_dmm_controls(self) -> None:
        if not self._is_190_2ch or self.dmm_mode_combo is None:
            return
        in_dmm = self._settings.get("View") == "DMM"
        fn = self._settings.get("DMM function", "") if in_dmm else ""
        with QSignalBlocker(self.dmm_mode_combo):
            target = fn if in_dmm else ""
            idx = self.dmm_mode_combo.findData(target)
            if idx >= 0:
                self.dmm_mode_combo.setCurrentIndex(idx)
        if self.dmm_rel_check is not None:
            with QSignalBlocker(self.dmm_rel_check):
                self.dmm_rel_check.setChecked(self._settings.get("DMM relative") == "on")
            self.dmm_rel_check.setVisible(in_dmm)
        if self.dmm_probe_combo is not None:
            is_current = in_dmm and fn.startswith("A ")
            probe = self._settings.get("DMM probe", "")
            if probe:
                with QSignalBlocker(self.dmm_probe_combo):
                    pidx = self.dmm_probe_combo.findData(probe)
                    if pidx >= 0:
                        self.dmm_probe_combo.setCurrentIndex(pidx)
            self.dmm_probe_combo.setVisible(is_current)

    def stop_live(self) -> None:
        """Stop Live waveform streaming cleanly if it is currently active."""
        if self.live_button.isChecked():
            self.live_button.setChecked(False)

    def _on_live(self, on: bool) -> None:
        self._live_running = False
        self._live_paused = ""
        self._live_session += 1
        self._current_live = None
        self.save_frame_button.setEnabled(False)
        if on:
            self.set_waveform_visible(True)
        if self._can_live:
            self._ask_live_session.emit(bool(on), self._live_session)
        self._show_live_state()
        title = self.view.title()
        if not on and title.startswith("Live (not saved)"):
            self.view.set_title(title.replace("Live (not saved)", "Last Live frame (not saved)", 1))

    @Slot(bool, str)
    def _on_live_state(self, running: bool, reason: str) -> None:
        self._live_paused = "" if running else reason
        self._live_running = bool(running)
        self._show_live_state()

    def _show_live_state(self) -> None:
        paused = self.live_button.isChecked() and bool(self._live_paused)
        self.live_label.setText(f"Live paused ({self._live_paused})" if paused else "")
        self.live_label.setStyleSheet(colours.style("amber", self._dark) if paused else "")
        self.live_label.setVisible(paused)
        running = self.live_button.isChecked() and self._live_running and not self._live_paused
        self.live_button.setStyleSheet(live_style(self._dark) if running else "")

    @Slot(object, dict, int)
    def _on_live_frame(self, cap, settings: dict, session: int) -> None:
        if not self.live_button.isChecked() or session != self._live_session:
            return
        self._current_live = (cap, settings)
        self.math_keeper.show(cap)
        self.view.set_capture_info(None, cap, settings, live=True)
        self.view.show_capture(cap)
        self.save_frame_button.setEnabled(True)

    def _save_live_frame(self) -> None:
        if self._current_live is None:
            return
        cap, settings = self._current_live
        name, notes = self.meta.take()
        saved = dict(settings, **({"Serial port": self.config.port} if self.config.port else {}))
        self._last_capture = cap
        self._last_capture_record = None
        self._last_capture_name = name
        self._last_capture_settings = saved
        kwargs = dict(name=name, notes=notes, settings=saved, client=self.display, math=self.view.math())
        task = self._save(cap, kwargs)
        self._meta_saves[task] = name
        self._paint_controls()

    def _apply_settings(self, settings: dict) -> None:
        """The decoded settings: all of them are kept here for the bench summary and the other consumers, and
        the table below the form shows only what the form does not (R7-6: on a panel with a form the 199C's
        table is left with `Reading 1`; a panel without one - a 123 - keeps the full table)."""
        self._mark_read()
        self._settings = {str(key): str(value) for key, value in settings.items()}
        self._sync_samples_combo()
        self._sync_dmm_controls()
        self._fill_settings_table()
        self._paint_meter_view()
        self._paint_controls()
        self.settings_changed.emit()          # whatever shows these settings, the bench lane among them

    def _fill_settings_table(self) -> None:
        """The read-only table: every decoded setting a panel with a settings form does not show, and every
        decoded setting on a panel with no form (R7-6, the spec's GUI: the settings table becomes the form,
        with the read-only information below it)."""
        shown = set(self.form_controls) if self.settings_form is not None else set()
        rows = [(name, value) for name, value in self._settings.items() if name not in shown]
        self.settings_table.clearContents()
        self.settings_table.setRowCount(len(rows))
        for row, (name, value) in enumerate(rows):
            self.settings_table.setItem(row, 0, QTableWidgetItem(name))
            self.settings_table.setItem(row, 1, QTableWidgetItem(value))
        self._fit_settings_height()

    @Slot(dict)
    def _on_reading_info(self, info: dict) -> None:
        """What each display slot holds and in what unit, from the meter's own table: the slot's row says its
        source ('R1 · A') and its values carry the unit ('0.699 V')."""
        self._reading_info = {str(key): (str(source), None if unit is None else str(unit))
                              for key, (source, unit) in info.items()}
        if self._slot_readings:
            for row, (slot, _key) in enumerate(self._reading_rows):
                self.readings_table.item(row, 0).setText(self._slot_label(slot))   # made with the table
        self._paint_meter_view()

    def _slot_label(self, slot: str) -> str:
        """A display slot's row name: 'R1 · A' once the meter has said what the slot holds, else 'R1'."""
        source = self._reading_info.get(slot, (None, None))[0]
        return slot if source is None else f"{slot} · {source}"

    @Slot(dict)
    def _on_readings(self, readings: dict) -> None:
        self.paused_label.hide()              # numbers came back: the meter is not recording a reading away
        self._readings_stale = False
        self._set_readings_stale(False)
        self._mark_read()
        self._readings_read_at = self._read_at          # the time of a good acquisition of the numbers
        self._readings = {str(key): value for key, value in readings.items()}
        if self._slot_readings:
            # the Series II's own display slots: one row each, the reading named for the slot, in its unit
            for row, (_label, key) in enumerate(self._reading_rows):
                unit = self._reading_info.get(key, (None, None))[1]
                item = self.readings_table.item(row, 1) or QTableWidgetItem()
                item.setText(reading_text(self._readings.get(key), unit))
                self.readings_table.setItem(row, 1, item)
        else:
            for row, (_label, key) in enumerate(self._reading_rows):
                for column, channel in enumerate(("A", "B"), start=1):
                    name = f"{channel}.{key}"
                    unit = self._channel_unit(channel) if key in ("main", "max", "avg", "min") else None
                    text = _reading(self._readings.get(name), self._readings.get(f"{channel}.{TIMED.get(key, '')}"),
                                    unit)
                    item = self.readings_table.item(row, column) or QTableWidgetItem()
                    item.setText(text)
                    self.readings_table.setItem(row, column, item)
        self._fit_readings_height()
        self._paint_meter_view()

    @Slot(bool)
    def _on_held(self, held: bool) -> None:
        """The meter's own HOLD, as its status word says it. Arm (`AT`) is what clears it on the meter,
        and the refresh after it is what clears it here."""
        self.held_label.setVisible(bool(held))
        self._meter_held = bool(held)
        self._paint_controls()

    @Slot(str, str)
    def _on_download_needs_consent(self, channels: str, folder: str) -> None:
        """A 199C is recording, so the download would end it: the person decides. Yes sends the download that may
        stop the recording; No sends nothing more, and the recording runs on."""
        if self._confirm("Download recording", DOWNLOAD_QUESTION):
            self._start_download(self._ask_save_trend_log_stopping, channels, folder)
        else:
            self._ask_download_declined.emit()

    @Slot(str)
    def _on_readings_paused(self, why: str) -> None:
        """The readings wait: the meter is recording a TrendPlot, and a reading would end it. Not an error:
        no dialog, no disconnect, and the next Refresh tries again. The numbers in the table are the ones read
        before the pause, not the meter's now, so they are cleared until the next successful read (review M2)."""
        self.paused_label.setText(why)
        self.paused_label.setVisible(True)
        self._readings_stale = False          # nothing is on show to be stale
        self._readings = {}
        for row in range(self.readings_table.rowCount()):
            for column in range(1, self.readings_table.columnCount()):
                item = self.readings_table.item(row, column)
                if item is not None:
                    item.setText("")
        self._paint_meter_view()

    @Slot(str)
    def _on_readings_stale(self, why: str) -> None:
        """The meter's display changed while a Refresh read it, and nothing new came: the numbers in the table are the
        last read, kept and dimmed, with the reason in the same place the pause is said. The next successful read
        (`_on_readings`) clears both."""
        self.paused_label.setText(why)
        self.paused_label.setVisible(True)
        self._readings_not_current()

    def _readings_not_current(self) -> None:
        """A request failed. The settings of a Refresh come before its readings and stamp the header, so a reading that
        then fails (a 123's malformed one) would leave old numbers under that fresh time: they are marked stale, and
        the header says when they were really read."""
        if not self._readings or self._readings_read_at is None:
            return
        self._readings_stale = True
        self._set_readings_stale(True)
        self.read_at_label.setText(f"Readings from {self._readings_read_at:%H:%M:%S}; the latest read failed")

    def _set_readings_stale(self, stale: bool) -> None:
        for row in range(self.readings_table.rowCount()):
            for column in range(1, self.readings_table.columnCount()):
                item = self.readings_table.item(row, column)
                if item is not None:
                    item.setData(Qt.ForegroundRole, QBrush(Qt.gray) if stale else None)

    @Slot(str)
    def _on_settings_paused(self, why: str) -> None:
        """The settings wait: the meter is recording a TrendPlot, and a QS would end it. Not an error, as for the
        readings: no dialog, and the next Refresh tries again. The table keeps the settings read before, and the
        form is greyed while the wait lasts (task 7c)."""
        self.settings_paused_label.setText(why)
        self.settings_paused_label.setVisible(True)
        self._settings_paused = True
        self._paint_controls()

    @Slot(bool)
    def _on_trend(self, active: bool) -> None:
        """The meter's own answer to whether its TrendPlot is recording, taken by its worker on each
        Refresh. For a panel with no decoded settings to follow it is the only thing that can enable
        "Download recording" - and a later Refresh that says no takes the offer away again (review I1)."""
        self._trend_active = bool(active)
        self._paint_controls()

    @Slot(object)
    def _on_setup_block(self, block) -> None:
        """The setup as the meter sent it: the node ids and their bytes, so a node the decoder does not know
        can still be read (and checked against the bench notes)."""
        lines = [f"{self.display} setup, {len(getattr(block, 'raw', b''))} bytes"]
        text = getattr(block, "text", "")
        if text:
            lines.append(f"the meter's own words: {text}")
        for node in getattr(block, "nodes", ()):
            lines.append(f"node {node.id}: 0x{node.data.hex()}  ({len(node.data)} bytes)")
        dialog = _RawSetup(self, "\n".join(lines), f"{self.display} setup, as the meter sent it")
        self._raw_dialog = dialog
        dialog.show()

    @Slot(object)
    def _on_clock(self, when: datetime) -> None:
        self._clock = when
        self._paint_clock()

    @Slot(object, dict, object)
    def _on_captured(self, capture, settings: dict, tag: object) -> None:
        label, group, captures_dir, name, notes = self._pending.pop(
            tag, (self._combo_label, None, None, None, None))
        label = _capture_label(capture, settings, label, self._inputs)
        self._last_capture = capture
        self._last_capture_record = None
        saved = dict(settings, **({"Serial port": self.config.port} if self.config.port else {}))
        typed = name is not None          # a capture the person asked for, not a Capture all's
        if not typed:                     # a Capture all's capture: today's name, no notes
            name, notes = f"{self.display} {label}", ""
        self._last_capture_name = name
        self._last_capture_settings = saved
        kwargs = dict(name=name, notes=notes, settings=saved, client=self.display, math=self.view.math())
        if group is not None:
            kwargs["group"] = group       # one record, written once, already knowing the run it belongs to
        if captures_dir is not None:
            kwargs["captures_dir"] = captures_dir
        task = self._save(capture, kwargs)
        skipped = settings.get("Fluke inputs not captured")
        if skipped:                       # a Recall & capture of a setup with an input off: say what is missing
            self._tell(f"{self.display}: input {skipped}, so it was not captured")
        partial = settings.get("Fluke partial sweep")
        if partial:                       # a slow timebase sent the sweep in progress (hardware-notes 199C-7)
            self._tell(f"{self.display}: partial sweep, {partial}")
        if typed:
            self._meta_saves[task] = name  # the Name field counts up once this one is saved
        if tag == self._bench_tag:
            self._bench_saving = task     # the run waits for that record, not just for the capture
        self._paint_controls()            # after the save is registered: the capture buttons stay off for it

    @Slot(object, str)
    def _on_capture_skipped(self, tag: object, why: str) -> None:
        self._pending.pop(tag, None)
        self._tell(f"Not captured: {why}")
        self._paint_status()
        self._paint_controls()
        if tag == self._bench_tag and self._bench_saving is None:
            self._end_bench(None, why)

    @Slot(object, str)
    def _on_capture_failed(self, tag: object, why: str) -> None:
        """The meter refused this capture. Its tag is what makes it this request's answer: a bare `failed`
        could be anything the meter was doing."""
        self._pending.pop(tag, None)
        if tag == self._bench_tag and self._bench_saving is None:
            self._end_bench(None, why)

    @Slot(str)
    def _tell(self, text: str) -> None:
        self.messages.append(text)
        del self.messages[:-50]
        self.message.emit(text)

    @Slot(int)
    def _on_auto_left(self, register: int) -> None:
        self._tell(f"{self.display}: it was in AUTO, so MetriDeck recalled setup register {register} to turn AUTO "
                   "off, then wrote the change with the ranges AUTO had chosen. Press AUTO on the meter to "
                   "autorange again")

    @Slot()
    def _on_released(self) -> None:
        self._tell(f"{self.display}: its meter was let go again")

    @Slot(str)
    def _on_trend_log_saved(self, path: str) -> None:
        """The recording is a log now: say where it went, and stay ready for the next download. The Library
        hears about it from the same signal (the window connects it), so the person who asked sees it land."""
        self._tell(f"{self.display}: TrendPlot recording saved as a log: {path}")
        self._paint_controls()

    @Slot(str)
    def _on_worker_done(self, name: str) -> None:
        if name == "override":
            self._failure = None
            self._paint_status()
            self._paint_controls()          # the status row too: it shows the failure it has just lost

    # ---- the settings form (task 7c) ---------------------------------------------------------------------
    def _on_writable(self, choices: dict) -> None:
        """The writable settings and their current picking choices, as the worker says them on each Refresh.
        The dict crosses the thread queue (the 7b caveat): its keys arrive alphabetical and its tuples as
        lists, so the form keeps its own canonical order and treats every choice list as a sequence. A meter
        with no writable table says `{}`: the panel keeps its read-only table and grows no form."""
        self._writable = {str(name): tuple(str(v) for v in vals) for name, vals in dict(choices).items()}
        if not self._writable:
            return
        if self.settings_form is None:
            self._build_settings_form()
        else:
            self._rescale_form()
        self._show_form_values(self._settings)
        self._paint_controls()

    def _on_write_blocked(self, why: str) -> None:
        """Why writes are refused now ("" when they are allowed, R7-2): the form is greyed, and the status
        row and the form's tooltips say the meter's own words until the next Refresh clears it. The worker
        says this on every 199C Refresh, `""` included (I6), so the greying and the tip are applied or
        cleared on every emission - a successful AUTO-off Refresh takes an earlier AUTO tip away."""
        self._write_blocked = why
        for widget in self.form_controls.values():
            default = widget.property("meter_has_tip") or self._form_tips.get(widget, "")
            widget.setToolTip(why or default)
        self._paint_status_row()
        self._paint_controls()

    def _build_settings_form(self) -> None:
        """The form the Hantek page's setup panel is built from (spec, GUI): a box per input titled in the
        input's colour, then "Timebase and trigger", each a QFormLayout. It goes in above the read-only
        table, which keeps every decoded setting below it."""
        form = QWidget()
        layout = QVBoxLayout(form)
        layout.setContentsMargins(0, 0, 0, 0)
        self.form_controls, self.form_boxes, self._form_titled = {}, [], []
        for letter, key in (("A", "ch1"), ("B", "ch2")):
            box = QGroupBox()
            box.setLayout(QFormLayout())
            self._form_titled.append((box, key))
            setup_form.titled(box, letter, key, self._dark)
            self._build_input_box(box, letter)
            layout.addWidget(box)
            self.form_boxes.append(box)
        box = QGroupBox("Timebase and trigger")
        box.setLayout(QFormLayout())
        self._build_trigger_box(box)
        layout.addWidget(box)
        self.form_boxes.append(box)
        self.settings_form = form
        self._form_tips = {w: w.toolTip() for w in self.form_controls.values()}
        self._controls().insertWidget(self._form_row, form)
        self._fill_settings_table()       # R7-6: the table now shows only what the form does not show

    def _controls(self):
        """The controls column's layout, so the form can be put in above the settings table."""
        return self.scroll.widget().layout()

    def _build_input_box(self, box: QGroupBox, letter: str) -> None:
        """One input's box: On (label-less first row), V/div, Position, Coupling, Probe - the Hantek page's
        channel rows, with Position standing where the Hantek's Offset is (R7-1)."""
        fl = box.layout()
        on = QCheckBox("On")
        if letter == "A":
            on.setChecked(True)                # R4-7: A on/off is not offered; the box keeps the layout alike
            on.setEnabled(False)
            on.setToolTip(A_ALWAYS_ON_TIP)
        else:
            on.toggled.connect(lambda checked: self._pick("B", "on" if checked else "off", on, picked=True))
        fl.addRow(on)
        self.form_controls[letter] = on
        e = setup_form.edit(fl, "V/div", unit="V", steps=[self._number(c) for c in self._range_choices(letter)],
                            commit=lambda e: self._commit_unit(e, f"{letter} range", "V"))
        self.form_controls[f"{letter} range"] = e
        pos_low, pos_high, _pos_step = self._div_grid(f"{letter} position")     # finding 4: the model's grid
        e = setup_form.edit(fl, "Position", unit="div",
                            steps=self._div_picks(f"{letter} position", pos_low, pos_high),
                            commit=lambda e: self._commit_divs(e, f"{letter} position"))
        self.form_controls[f"{letter} position"] = e
        c = setup_form.combo(fl, "Coupling", self._writable.get(f"{letter} coupling", ()),
                             pick=lambda c: self._pick(f"{letter} coupling", c.currentText(), c, picked=True))
        self.form_controls[f"{letter} coupling"] = c
        if f"{letter} bandwidth" in self._writable:
            c = setup_form.combo(fl, "Bandwidth", self._writable.get(f"{letter} bandwidth", ()),
                                 pick=lambda c: self._pick(f"{letter} bandwidth", c.currentText(), c, picked=True))
            self.form_controls[f"{letter} bandwidth"] = c
        probes = self._writable.get(f"{letter} probe", ())
        c = setup_form.combo(fl, "Probe", [v.split(":")[0] for v in probes],
                             pick=lambda c: self._pick(f"{letter} probe", c.currentText(), c, picked=True))
        c.setToolTip("The probe on this input; the meter's own words are " + ", ".join(probes))
        self.form_controls[f"{letter} probe"] = c

    def _build_trigger_box(self, box: QGroupBox) -> None:
        """"Timebase and trigger": s/div, Trigger position, Source, Level, Slope, Sweep - the Hantek page's
        rows plus the Fluke's own Trigger position, in the Hantek's words (R7-1)."""
        fl = box.layout()
        e = setup_form.edit(fl, "s/div", unit="s", steps=[self._number(c) for c in self._writable.get("Timebase", ())],
                            commit=lambda e: self._commit_unit(e, "Timebase", "s"))
        self.form_controls["Timebase"] = e
        tp_low, tp_high = (writable_grid(self.config.model, "Trigger position")
                           or (Decimal("-12"), Decimal("1000"), DIV_GRID))[:2]   # finding 4: the model's grid
        e = setup_form.edit(fl, "Trigger position", unit="div",
                            steps=self._div_picks("Trigger position", tp_low, tp_high),
                            commit=lambda e: self._commit_divs(e, "Trigger position", tp_low, tp_high))
        self.form_controls["Trigger position"] = e
        if "Trigger position" not in self._writable:
            # Finding 4: the model's table names no Trigger position write (the 123): the row stays in
            # the layout, disabled with the reason, through every repaint (_form_disabled in _paint_controls).
            self._form_disabled["Trigger position"] = "The meter's trigger position is not settable from here"
            e.setToolTip(self._form_disabled["Trigger position"])
        if "Trigger type" in self._writable:
            c = setup_form.combo(fl, "Trigger mode", self._writable.get("Trigger type", ()),
                                 pick=lambda c: self._pick("Trigger type", c.currentText(), c, picked=True))
            self.form_controls["Trigger type"] = c
        c = setup_form.combo(fl, "Source", self._writable.get("Trigger source", ()),
                             pick=lambda c: (self._pick("Trigger source", c.currentText(), c, picked=True),
                                             self._paint_controls()))     # Level waits while the source is Ext
        self.form_controls["Trigger source"] = c
        volts = self._volts_per_div()
        src = self._settings.get("Trigger source", "A")
        lvl_low, lvl_high, _lvl_step = self._div_grid("Trigger level")
        e = setup_form.edit(fl, "Level", unit="V",
                            steps=([float(v) for d in self._div_picks("Trigger level", lvl_low, lvl_high)
                                    if (v := self._level_volts(Decimal(d), volts, src)) is not None]
                                   if volts else []),
                            commit=self._commit_level)
        e.setToolTip("The trigger level in volts, at the source input's current V/div")
        self.form_controls["Trigger level"] = e
        c = setup_form.combo(fl, "Slope", self._slope_items(),
                             pick=lambda c: self._pick("Trigger slope", c.currentText(), c, picked=True))
        c.setToolTip("The meter's own words are rising and falling")
        self.form_controls["Trigger slope"] = c
        c = setup_form.combo(fl, "Sweep", self._sweep_items(),
                             pick=lambda c: self._pick("Trigger mode", c.currentText(), c, picked=True))
        modes = self._writable.get("Trigger mode", ())
        c.setToolTip("The meter's own words are " + (", ".join(modes) if modes else "free run and on trigger"))
        self.form_controls["Trigger mode"] = c

    def _rescale_form(self) -> None:
        """New choices arrived (the probe changed, say): the step fields and choice lists are refilled, and
        the values already shown are kept where the new choices still hold them."""
        for letter in ("A", "B"):
            vdiv = self.form_controls.get(f"{letter} range")
            if vdiv is not None:
                vdiv.set_values([self._number(c) for c in self._range_choices(letter)])
            probe = self.form_controls.get(f"{letter} probe")
            if probe is not None:
                self._drop_display_only(probe)      # the next repaint shows the meter's value again
                words = [v.split(":")[0] for v in self._writable.get(f"{letter} probe", ())]
                if [probe.itemText(i) for i in range(probe.count())] != words:
                    shown = probe.currentText()
                    probe.clear()
                    probe.addItems(words)
                    probe.setCurrentIndex(max(probe.findText(shown), 0) if shown else -1)
        tb = self.form_controls.get("Timebase")
        if tb is not None:
            tb.set_values([self._number(c) for c in self._writable.get("Timebase", ())])
        volts = self._volts_per_div()
        level = self.form_controls.get("Trigger level")
        if level is not None and volts:
            src = self._settings.get("Trigger source", "A")
            lvl_low, lvl_high, _ = self._div_grid("Trigger level")
            level.set_values([float(v) for d in self._div_picks("Trigger level", lvl_low, lvl_high)
                              if (v := self._level_volts(Decimal(d), volts, src)) is not None])
        slope = self.form_controls.get("Trigger slope")
        if slope is not None:
            self._drop_display_only(slope)
            slope_items = self._slope_items()
            if [slope.itemText(i) for i in range(slope.count())] != slope_items:
                shown = slope.currentText()
                slope.clear()
                slope.addItems(slope_items)
                slope.setCurrentIndex(max(slope.findText(shown), 0) if shown else -1)
        sweep = self.form_controls.get("Trigger mode")
        if sweep is not None:
            self._drop_display_only(sweep)
            items = self._sweep_items()
            if [sweep.itemText(i) for i in range(sweep.count())] != items:
                shown = sweep.currentText()
                sweep.clear()
                sweep.addItems(items)
                sweep.setCurrentIndex(max(sweep.findText(shown), 0) if shown else -1)

    def _range_choices(self, letter: str) -> tuple[str, ...]:
        """The V/div choices for one input: the driver's, already scaled by the probe it sent."""
        return self._writable.get(f"{letter} range", ())

    def _slope_items(self) -> list[str]:
        """The Slope combo's items: the model's verified Trigger slope choices (`rise`/`fall`, plus `dual` on 190-2ch)."""
        slopes = self._writable.get("Trigger slope")
        if not slopes:
            return list(SLOPE_ITEMS)
        words = {canonical: word for word, canonical in SLOPE_WORDS.items()}
        return [words.get(slope, slope) for slope in slopes]

    def _sweep_items(self) -> list[str]:
        """The Sweep combo's items: the model's verified Trigger mode choices in the Hantek's words (I2) -
        the 123's table offers free run, on trigger and single shot; a table that names no Trigger mode
        keeps the static pair."""
        modes = self._writable.get("Trigger mode")
        if not modes:
            return list(SWEEP_ITEMS)
        words = {canonical: word for word, canonical in SWEEP_WORDS.items()}
        return [words.get(mode, mode) for mode in modes]

    def _div_picks(self, name: str, low: Decimal = Decimal("-4"), high: Decimal = Decimal("4")) -> list[float]:
        """The driver's picking steps for a division setting, as numbers (the form shows plain divisions)."""
        return [float(Decimal(v.removesuffix(" div").strip())) for v in self._writable.get(name, ())
                if low <= Decimal(v.removesuffix(" div").strip()) <= high]

    def _div_grid(self, name: str) -> tuple[Decimal, Decimal, Decimal]:
        """The (low, high, step) division grid the model's own data gives for a division setting
        (finding 4): its WritableSetting's grid - the 123's Position and Level are -3.96..3.96 in 0.04 -
        and -4..4 in 0.04 steps when the model's table names no grid for it."""
        return writable_grid(self.config.model, name) or (Decimal("-4"), Decimal("4"), DIV_GRID)

    @staticmethod
    def _level_pos_divs(text: str) -> Decimal:
        """A position read-back like '-0.99 div' as divisions; 0 when the text is missing or unknown."""
        try:
            return Decimal(text.removesuffix(" div").strip())
        except (ArithmeticError, AttributeError):
            return Decimal("0")

    def _level_volts(self, divs: Decimal, volts: Decimal | None, source: str,
                     positions: dict[str, str] | None = None) -> Decimal | None:
        """One Trigger level in volts at the source's V/div (finding 3): the 199C measures its divisions
        from the source trace's own zero - volts = divs * Vdiv; the 123 measures from screen centre, with
        the source's position between screen centre and the trace zero - volts = (divs - position) * Vdiv.
        `positions` is the batch's settings when a Position change is pending, else the last read-back."""
        if volts is None:
            return None
        if level_origin(self.config.model) == "screen_centre":
            src = self._settings if positions is None else positions
            divs = divs - self._level_pos_divs(src.get(f"{source} position", ""))
        return divs * volts

    def _level_divs(self, volts: Decimal, volts_per_div: Decimal, source: str,
                    effective: dict[str, str]) -> Decimal:
        """A typed Level in volts as the setting's divisions (finding 3): the 123's are measured from
        screen centre with the batch's own source position in them - div = volts / Vdiv + position -
        so a pending Position change is already in the conversion when the batch carries one."""
        divs = volts / volts_per_div
        if level_origin(self.config.model) == "screen_centre":
            divs += self._level_pos_divs(effective.get(f"{source} position", ""))
        return divs

    def _volts_per_div(self) -> Decimal | None:
        """The source input's current V/div from the read-back settings (the probe is already in it), for the
        Level row's volts (R7-1)."""
        source = self._settings.get("Trigger source", "A")
        if source not in ("A", "B"):
            return None
        parsed = parse_unit_value(self._settings.get(f"{source} range", ""))
        return parsed[0] if parsed is not None else None

    def _number(self, text: str) -> float:
        """A canonical choice text like '200 mV/div' as the number the step field shows (volts or seconds)."""
        parsed = parse_unit_value(text)
        return float(parsed[0]) if parsed is not None else float("nan")

    def _snap_divs(self, text: str, low: Decimal, high: Decimal) -> str:
        """A typed division value snapped to the meter's 0.04-div grid and clamped, as canonical div text."""
        divs = Decimal(text.replace(" div", "").strip() or "0")
        divs = (divs / DIV_GRID).to_integral_value(rounding=ROUND_HALF_UP) * DIV_GRID
        return format_divs(max(low, min(high, divs)))

    # -- picking and sending ------------------------------------------------------------------------------
    def _refuse(self, widget, why: str) -> None:
        """A typed value the form will not send (I5): refused here, in the form, with the reason in the
        status row - never a raise out of the Qt callback, and never a raw write past `_pick`. The field keeps
        what was typed, and the next commit of the same text is tried again."""
        self._form_error = why
        self._paint_status_row()
        if isinstance(widget, QComboBox) and widget.isEditable():
            widget.lineEdit().setFocus()
            widget.lineEdit().selectAll()

    def _refuse_field(self, widget, name: str, text: str, exc: ValueError) -> None:
        """Refuse invalid typed text; if the field was cleared, drop any queued edit and restore its last read-back."""
        if not text:
            self._pending_settings.pop(name, None)
            readback = self._form_readback.get(name, "")
            if readback:
                widget.setText(readback)
                widget.shown = readback
        self._refuse(widget, str(exc))

    def _pick(self, name: str, intent: str, widget, *, picked: bool = False) -> None:
        """One pick or typed intent: sent at once when no write is inflight, else merged into `_pending`
        as a display intent (R7-8, R7-9) and resolved against the latest read-back when dispatched."""
        self._form_error = ""                     # a new pick or write takes the last words away (R7-7)
        self._write_failure = ""
        if self._inflight is not None:
            self._pending_settings[name] = (intent, widget, picked)
            self._paint_status_row()
            return
        changes, widgets = self._resolve_batch({name: (intent, widget, picked)})
        if changes:
            self._send_settings(changes, widgets)
        else:
            self._paint_status_row()
            self._paint_controls()

    def _choice_decimal(self, choice: str, unit: str) -> Decimal | None:
        text = choice.removesuffix("/div").strip()
        try:
            return setup_form.parse_field(text, unit)
        except ValueError:
            return None

    @staticmethod
    def _probe_factor(probe: str) -> Decimal | None:
        head = probe.split(":", 1)[0].strip()
        try:
            val = Decimal(head)
        except DecimalException:
            return None
        return val if val.is_finite() and val > 0 else None

    def _resolve_batch(self, pending: dict[str, tuple[str, QWidget, bool]]) -> tuple[dict[str, str], dict[str, QWidget]]:
        """Resolve display intents in driver order against the latest read-back (R7-9, R7-12, R7-13):
        1. probes (and independent settings); 2. Timebase; 3. ranges using resulting probe (and scaling
        unchanged ranges); 4. source; 5. Level using resulting source and its resulting V/div."""
        effective = dict(self._settings)
        changes: dict[str, str] = {}
        widgets: dict[str, QWidget] = {}
        dropped: list[str] = []

        # 1. Probes and independent settings
        for name in ("A probe", "B probe"):
            if name in pending:
                intent, widget, _picked = pending[name]
                canonical = intent if ":" in intent else f"{intent}:1"
                effective[name] = canonical
                changes[name] = canonical
                widgets[name] = widget
        for name in ("B", "A coupling", "B coupling", "Acquisition", "A bandwidth", "B bandwidth", "Display",
                     "Trigger type"):
            if name in pending:
                intent, widget, _picked = pending[name]
                effective[name] = intent
                changes[name] = intent
                widgets[name] = widget
        if "Trigger slope" in pending:
            intent, widget, _picked = pending["Trigger slope"]
            canonical = SLOPE_WORDS.get(intent, intent)
            effective["Trigger slope"] = canonical
            changes["Trigger slope"] = canonical
            widgets["Trigger slope"] = widget
        if "Trigger mode" in pending:
            intent, widget, _picked = pending["Trigger mode"]
            canonical = SWEEP_WORDS.get(intent, intent)
            effective["Trigger mode"] = canonical
            changes["Trigger mode"] = canonical
            widgets["Trigger mode"] = widget
        for name in ("A position", "B position"):
            if name in pending:
                intent, widget, picked = pending[name]
                try:
                    divs = setup_form.parse_field(intent, "div")
                    low, high, step = self._div_grid(name)     # finding 4: the model's own grid, not +-4
                    if not picked:          # a free-typed value snaps to the grid; a listed pick goes exactly (I3)
                        divs = (divs / step).to_integral_value(rounding=ROUND_HALF_UP) * step
                    canonical = format_divs(max(low, min(high, divs)))
                except (ValueError, DecimalException) as exc:
                    dropped.append(f"{name}: {exc}")
                    continue
                effective[name] = canonical
                changes[name] = canonical
                widgets[name] = widget

        # 2. Timebase and Trigger position
        if "Timebase" in pending:
            intent, widget, _picked = pending["Timebase"]
            choices = self._writable.get("Timebase", ())
            if not choices:
                dropped.append("Timebase: the meter has not said which steps it offers yet")
            else:
                try:
                    step_map = [(self._choice_decimal(c, "s"), c) for c in choices]
                    step_vals = [d for d, _c in step_map if d is not None]
                    snapped = setup_form.parse_field(intent, "s", steps=step_vals)
                    canonical = next(c for d, c in step_map if d == snapped)
                except (ValueError, DecimalException, StopIteration) as exc:
                    dropped.append(f"Timebase: {exc}")
                else:
                    effective["Timebase"] = canonical
                    changes["Timebase"] = canonical
                    widgets["Timebase"] = widget
        if "Trigger position" in pending:
            intent, widget, _picked = pending["Trigger position"]
            try:
                divs = setup_form.parse_field(intent, "div", grid=DIV_GRID)
                tp_low, tp_high = (writable_grid(self.config.model, "Trigger position")
                                   or (Decimal("-12"), Decimal("1000"), DIV_GRID))[:2]   # finding 4
                canonical = format_divs(max(tp_low, min(tp_high, divs)))
            except (ValueError, DecimalException) as exc:
                dropped.append(f"Trigger position: {exc}")
            else:
                effective["Trigger position"] = canonical
                changes["Trigger position"] = canonical
                widgets["Trigger position"] = widget

        # 3. Ranges, using the batch's resulting probe (R7-12):
        # (a) For each input, compute the probe-scaled baseline V/div.
        baseline_vdiv: dict[str, Decimal | None] = {}
        resulting_settings = dict(effective)
        for letter in ("A", "B"):
            name = f"{letter} range"
            base_vdiv = self._choice_decimal(self._settings.get(name, ""), "V")
            old_f = self._probe_factor(self._settings.get(f"{letter} probe", ""))
            new_f = self._probe_factor(effective.get(f"{letter} probe", ""))
            if base_vdiv is not None and old_f is not None and new_f is not None and new_f != old_f:
                try:
                    scaled = base_vdiv * new_f / old_f
                except DecimalException:
                    scaled = base_vdiv
            else:
                scaled = base_vdiv
            baseline_vdiv[letter] = scaled
            # (b) Build resulting_settings with the pending probes and those scaled baselines.
            if scaled is not None and scaled != base_vdiv:
                resulting_settings[name] = _eng(scaled, _VOLT_UNITS) + "/div"

        # (c) Call writable_choices with resulting_settings.
        fresh = writable_choices(self.config.model, resulting_settings)
        effective_choices = fresh if fresh else self._writable

        # (d) Resolve any range pick against those choices; only a resolved pick overwrites the baseline.
        resulting_vdiv: dict[str, Decimal | None] = dict(baseline_vdiv)
        for letter in ("A", "B"):
            name = f"{letter} range"
            choices = effective_choices.get(name, ())
            if baseline_vdiv[letter] is not None:
                matched = next((c for c in choices if self._choice_decimal(c, "V") == baseline_vdiv[letter]), None)
                if matched is not None:
                    resulting_settings[name] = matched
            if name not in pending:
                continue

            intent, widget, picked = pending[name]
            if not choices:
                dropped.append(f"{name}: the meter has not said which steps it offers yet")
                continue
            try:
                step_map = [(self._choice_decimal(c, "V"), c) for c in choices]
                step_vals = [d for d, _c in step_map if d is not None]
                val = setup_form.parse_field(intent, "V")
                if picked:
                    canonical = next((c for d, c in step_map if d == val), None)
                    if canonical is None:
                        dropped.append(f"{name} {intent!r} is not a verified choice at probe "
                                       f"{effective.get(f'{letter} probe', '')}")
                        continue
                    resolved_val = val
                else:
                    resolved_val = setup_form.parse_field(intent, "V", steps=step_vals)
                    canonical = next(c for d, c in step_map if d == resolved_val)
            except (ValueError, DecimalException, StopIteration) as exc:
                dropped.append(f"{name}: {exc}")
                continue
            resulting_settings[name] = canonical
            effective[name] = canonical
            changes[name] = canonical
            widgets[name] = widget
            resulting_vdiv[letter] = resolved_val

        # 4. Source
        if "Trigger source" in pending:
            intent, widget, _picked = pending["Trigger source"]
            effective["Trigger source"] = intent
            changes["Trigger source"] = intent
            widgets["Trigger source"] = widget

        # 5. Level, converting volts to divisions with the batch's resulting source and its resulting V/div
        if "Trigger level" in pending:
            intent, widget, picked = pending["Trigger level"]
            src = effective.get("Trigger source", "A")
            if src not in ("A", "B"):
                dropped.append(f"Trigger level {intent!r} was dropped because Trigger source is {src}")
            else:
                volts_per_div = resulting_vdiv.get(src)
                if volts_per_div is None:
                    volts_per_div = self._choice_decimal(resulting_settings.get(f"{src} range", ""), "V")
                if volts_per_div is None or volts_per_div == 0:
                    dropped.append(f"Trigger level {intent!r} could not be converted (unknown {src} V/div)")
                else:
                    try:
                        volts = setup_form.parse_field(intent, "V")
                        # finding 3: the model's own reference - the 123's divisions are measured from
                        # screen centre with the batch's own source position in them
                        divs = self._level_divs(volts, volts_per_div, src, effective)
                        low, high, step = self._div_grid("Trigger level")     # finding 4: the model's grid
                        clamped = max(low, min(high, divs))
                        # a listed pick goes exactly only while the divisions it converts to are still one
                        # of the setting's verified picks at dispatch (fix round 2); typed values, and picks
                        # a queued V/div change turned into something the driver would refuse, snap to the grid
                        picks = self._writable.get("Trigger level", ())
                        if not picked or format_divs(clamped) not in picks:
                            divs = (clamped / step).to_integral_value(rounding=ROUND_HALF_UP) * step
                        canonical = format_divs(max(low, min(high, divs)))
                    except (ValueError, DecimalException) as exc:
                        dropped.append(f"Trigger level: {exc}")
                    else:
                        effective["Trigger level"] = canonical
                        changes["Trigger level"] = canonical
                        widgets["Trigger level"] = widget

        if dropped:
            self._form_error = "; ".join(dropped)
            self._tell(self._form_error)
        return changes, widgets

    def _send_settings(self, changes: dict, widgets: dict) -> None:
        self._sent_settings, self._sent_widgets = dict(changes), dict(widgets)
        self._next_write_id += 1                      # R7-8: this write's id, on its terminal outcome
        self._inflight = self._next_write_id
        self._ask_set_settings.emit(dict(changes), self._inflight)
        self._paint_status_row()
        self._paint_controls()

    @Slot(dict, str, int)
    def _on_settings_written(self, settings: dict, backup: str, write_id: int) -> None:
        """The write went through (R7-8, R7-9): ignore stale/duplicate ids; otherwise rebuild dependent
        choices from the read-back, show the values, and resolve & dispatch any pending intents."""
        if write_id != self._inflight:
            return
        self._inflight = None
        self._apply_settings(settings)
        self._rescale_from_readback()
        sent, widgets = self._sent_settings, self._sent_widgets
        self._sent_settings, self._sent_widgets = {}, {}
        self._show_form_values(self._settings, sent, widgets)
        if "Acquisition" in sent and self._has_depth:
            got_acq = self._settings.get("Acquisition", "")
            ok = got_acq == sent["Acquisition"]
            self._flash_widget(
                self.samples_combo,
                ok,
                "" if ok else f"The meter chose {got_acq} (you asked for {sent['Acquisition']})",
            )
        pending = self._pending_settings
        self._pending_settings = {}
        if pending:
            changes, next_widgets = self._resolve_batch(pending)
            if changes:
                self._send_settings(changes, next_widgets)
                return
        self._paint_status_row()
        self._paint_controls()

    def _rescale_from_readback(self) -> None:
        """Rebuild the picking choices from the settings the meter read back after a write (I3), from the
        driver's own table and with no meter traffic: the choices a probe or a range change rescales are the
        driver's, and the Level's volts come from the read-back's own source and range."""
        fresh = writable_choices(self.config.model, self._settings)
        if fresh:
            self._writable = {str(name): tuple(str(v) for v in vals) for name, vals in fresh.items()}
        self._rescale_form()

    def _commit_unit(self, e, name: str, unit: str) -> None:
        """A V/div or s/div field (I5/R7-10/R7-13): validated with `setup_form.parse_field`."""
        text = e.text().strip()
        if text == e.shown:
            return
        try:
            setup_form.parse_field(text, unit)
        except ValueError as exc:
            self._refuse_field(e, name, text, exc)
            return
        if not self._writable.get(name, ()):
            self._refuse(e, f"the meter has not said which {name} it offers yet")
            return
        e.shown = text
        self._pick(name, text, e, picked=getattr(e, "picked", False))

    def _commit_divs(self, e, name: str, low: Decimal = Decimal("-4"), high: Decimal = Decimal("4")) -> None:
        """A division field (Position, Trigger position): validated with `setup_form.parse_field` (R7-10/R7-13)."""
        text = e.text().strip()
        if text == e.shown:
            return
        try:
            setup_form.parse_field(text, "div", grid=DIV_GRID)
        except ValueError as exc:
            self._refuse_field(e, name, text, exc)
            return
        e.shown = text
        self._pick(name, text, e, picked=getattr(e, "picked", False))

    def _commit_level(self, e) -> None:
        """The Level field, in volts (I5/R7-10/R7-13): validated with `setup_form.parse_field`; conversion to
        divisions happens at dispatch against the batch's resulting source and range (R7-9/R7-12)."""
        text = e.text().strip()
        if text == e.shown:
            return
        try:
            setup_form.parse_field(text, "V")
        except ValueError as exc:
            self._refuse_field(e, "Trigger level", text, exc)
            return
        if self._inflight is None and self._settings.get("Trigger source", "A") not in ("A", "B"):
            self._refuse(e, f"the trigger source is {self._settings.get('Trigger source', 'A')}, so the meter "
                            f"has no volts per division to convert {text!r} with")
            return
        e.shown = text
        self._pick("Trigger level", text, e, picked=getattr(e, "picked", False))

    # -- showing the meter's state -------------------------------------------------------------------------
    def _show_form_values(self, settings: dict, sent: dict | None = None, widgets: dict | None = None) -> None:
        """Every control shows the settings read back: the value sent, in the form's words. With `sent`, the
        fields that write touched flash - green where the meter took the value, amber where it chose another
        (the Hantek page's flash, shared)."""
        if self.settings_form is None:
            return
        sent = sent or {}
        widgets = widgets or {}
        volts = self._volts_per_div()
        for name, widget in self.form_controls.items():
            if name == "A":
                continue
            if name not in settings:
                # Finding 5: the read-back carries no value for this field - blank it (an en dash for a
                # step field, blank for a choice combo) and gate it until a value arrives, never leaving
                # a stale value on screen as if the meter had it.
                self._missing_fields.add(name)
                self._form_readback.pop(name, None)
                if isinstance(widget, QComboBox) and widget.isEditable():
                    widget.setEditText(MISSING)
                elif isinstance(widget, QComboBox):
                    self._show_display_only(widget, MISSING)    # the marker is visible; the control stays gated
                else:
                    widget.setText(MISSING)
                widget.shown = MISSING
                continue
            self._missing_fields.discard(name)
            value = settings[name]
            # typed and not sent yet: the field keeps it, and `shown` still becomes the meter's value
            typed = (widget.currentText() if isinstance(widget, QComboBox) and widget.isEditable()
                     and widget.hasFocus() and widget.currentText() != getattr(widget, "shown", "") else None)
            try:
                if name in ("A coupling", "B coupling", "A bandwidth", "B bandwidth", "Trigger type", "Trigger source"):
                    self._set_combo(widget, value)
                elif name in ("A probe", "B probe"):
                    self._set_combo(widget, value.split(":")[0])
                elif name == "Trigger slope":
                    word = next((w for w, c in SLOPE_WORDS.items() if c == value), value)
                    self._set_combo(widget, word if widget.findText(word) >= 0 else value)
                elif name == "Trigger mode":
                    word = next((w for w, c in SWEEP_WORDS.items() if c == value), value)
                    # a value the form does not offer is shown in the meter's own words, not the form's
                    self._set_combo(widget, word if widget.findText(word) >= 0 else value)
                elif name == "B":
                    with QSignalBlocker(widget):
                        widget.setChecked(value == "on")
                elif name in ("A range", "B range", "Timebase"):
                    self._set_step(widget, self._number(value), raw=value)
                elif name in ("A position", "B position", "Trigger position"):
                    self._set_step(widget, float(Decimal(value.removesuffix(" div").strip())))
                elif name == "Trigger level":
                    # a present value that does not decode ("unknown (...)") is shown before any volts conversion
                    divs = Decimal(value.removesuffix(" div").strip())
                    if volts is None:
                        # I3: no source input, no volts to show - the field is blank, and greyed with it
                        widget.setCurrentIndex(-1)
                        widget.setEditText("")
                    else:
                        # finding 3: the model's own reference - the 123's divisions run from screen
                        # centre, so the source's position comes out of the volts
                        shown = self._level_volts(divs, volts, self._settings.get("Trigger source", "A"))
                        self._set_step(widget, float(shown))
            except (ValueError, ArithmeticError):
                # Finding 5: a value the meter has but the form cannot decode ("unknown (0x01)") is shown as
                # the meter's own words - never the previous value left on screen as if it were current
                if isinstance(widget, QComboBox) and widget.isEditable():
                    widget.setEditText(value)
            shown_text = widget.text() if hasattr(widget, "text") else widget.currentText()
            widget.shown = shown_text
            self._form_readback[name] = shown_text
            if typed is not None:
                widget.setEditText(typed)
            if name in sent:
                ok = value == sent[name]
                self._flash_widget(widget, ok, "" if ok else
                                   f"The meter chose {value} (you asked for {sent[name]})")
        self._paint_controls()          # finding 5: the missing fields' gating takes effect with this paint

    @staticmethod
    def _drop_display_only(combo) -> None:
        """Take the display-only item (see `_set_combo`) out of a choice combo, if it has one."""
        for i in range(combo.count() - 1, -1, -1):
            if combo.itemData(i, DISPLAY_ONLY_ROLE):
                combo.removeItem(i)
        combo.setProperty("meter_has_tip", None)

    def _show_display_only(self, combo, text: str) -> None:
        """`text` as the choice combo's current text without making it a choice: an item that is greyed and not
        selectable, marked so the next repaint takes it away."""
        self._drop_display_only(combo)
        combo.addItem(text)
        i = combo.count() - 1
        combo.setItemData(i, True, DISPLAY_ONLY_ROLE)
        item = combo.model().item(i)
        if item is not None:
            item.setFlags(Qt.ItemFlag.NoItemFlags)
        combo.setCurrentIndex(i)

    def _set_combo(self, combo, text: str) -> None:
        self._drop_display_only(combo)
        i = combo.findText(text)
        if i >= 0:
            combo.setCurrentIndex(i)
            if combo.toolTip().startswith("the meter has "):
                combo.setToolTip(self._form_tips.get(combo, ""))   # finding 5: the offer tip lifts
        else:
            # Finding 5: a read-back value this form does not offer is shown as the combo's current text -
            # a display-only item, greyed and not selectable, so it is never a pick and never a stale pick
            # left on screen - with a tip saying what the meter has. It is rebuilt on every repaint.
            self._show_display_only(combo, text)
            tip = f"the meter has {text}, which this form does not offer"
            combo.setProperty("meter_has_tip", tip)
            combo.setToolTip(tip)

    def _set_step(self, combo, value: float, raw: str | None = None) -> None:
        """A step field onto the value it holds: the list's own item when there is one, else the value in the
        same words the list uses (I1: '79 mV', '-0.8 div'), never a bare `str(value)`. A value that does not
        decode (nan) shows `raw`, the meter's own words, when there are some."""
        if value != value:                    # nan: a value the meter would not decode
            if raw is not None:
                combo.setEditText(raw)
            return
        for i in range(combo.count()):
            if abs(combo.itemData(i) - value) <= 1e-9 * max(abs(value), 1e-12):
                combo.setCurrentIndex(i)
                return
        combo.setEditText(setup_form.show(value, combo.unit))

    def _flash_widget(self, w, ok: bool, tip: str = "") -> None:
        """The shared read-back flash: the step field's own line, or - for a choice combo, which has none -
        the combo itself, with the Hantek's styles and timings. The "the meter chose" tip is only for the
        flash: the control's own tip comes back with it."""
        default = self._form_tips.get(w, self._samples_tip if w is self.samples_combo else "")
        delay = setup_form.FLASH_MS if ok else 4 * setup_form.FLASH_MS
        if isinstance(w, QComboBox) and not w.isEditable():
            w.setStyleSheet(setup_form._OK_STYLE if ok else setup_form._DIFF_STYLE)
            w.setToolTip(tip)
            QTimer.singleShot(delay, w, lambda: w.setStyleSheet(""))
        else:
            setup_form.flash(w, ok, tip)
        QTimer.singleShot(delay, w, lambda: w.setToolTip(default))

    def _form_free(self) -> bool:
        """When the form may be picked: nothing running or pending on this meter, the slot usable, writes
        not refused (R7-2), the meter not recording its settings away, and - finding 5 - no failed or
        uncertain write waiting for its fresh snapshot."""
        return (not self._busy and not self._pending and not self._blocked()
                and not self._write_blocked and not self._settings_paused
                and not self._awaiting_fresh)

    # ---- saving, exactly as CaptureTab does ---------------------------------------------------------
    class _SaveDone(QObject):
        done = Signal(object, object, object, object)      # Capture, CaptureRecord | None, error, task

    class _SaveTask(QRunnable):
        """`Library.save_capture` off the GUI thread: compressing a deep record takes seconds."""

        def __init__(self, panel: "FlukePanel", capture, kwargs: dict) -> None:
            super().__init__()
            self.panel, self.capture, self.kwargs = panel, capture, kwargs
            self.signals = FlukePanel._SaveDone()

        def run(self) -> None:
            record = error = None
            try:
                record = self.panel.library.save_capture(self.capture, **self.kwargs)
            except Exception as e:  # noqa: BLE001 - the panel reports it and keeps going
                error = str(e)
            self.signals.done.emit(self.capture, record, error, self)

    def _save(self, capture, kwargs: dict):
        task = FlukePanel._SaveTask(self, capture, kwargs)
        self._saving.add(task)
        self.math_keeper.begin(task, capture)
        task.signals.done.connect(self._on_saved)
        self._save_pool.start(task)
        self._paint_controls()
        return task

    def _math_failed(self, text: str) -> None:
        """A math edit that could not be written onto the shown capture: in the status row; the setup still changed."""
        self._failure = text
        self._tell(text)
        self._paint_controls()

    @Slot(object, object, object, object)
    def _on_saved(self, capture, record, error, task) -> None:
        self._saving.discard(task)
        if error is None and capture is self._last_capture:
            self._last_capture_record = record          # before the bench hears: its lane draws this record's math
        counts_up = self._meta_saves.pop(task, None) is not None
        if counts_up and error is None and record is not None:
            self.meta.advance(record.name)      # only now: a failed save keeps the name the person typed
        if error is not None:
            self._failure = f"Could not save the capture: {error}"
            self._tell(self._failure)
            self.math_keeper.saved(task, None, capture, False)
        else:
            self._failure = None
            if getattr(record, "warning", None):
                self._tell(f"Saved {record.npz.name}, but {record.warning}")
            self._last_capture_name = record.name
            self._last_capture_settings = record.settings
            self.view.set_capture_info(record.name, capture, record.settings)
            self.view.show_capture(capture)
            if counts_up:
                self.set_waveform_visible(True)
            self.math_keeper.saved(task, record, capture, True)
            self.capture_saved.emit(record)
        self._paint_status()
        self._paint_controls()
        if task is self._bench_saving:
            self._end_bench(record, error)        # the Capture all hears about this meter now, exactly once
        if not self._saving:
            self.saves_finished.emit()

    # ---- status, and what the panel may do --------------------------------------------------------
    def set_status(self, public: dict | None, me_pid: int) -> None:
        """This meter's slot in the service's status (None: the service does not report it). A slot in
        `error`, one being removed or one another program is working with disables everything but Refresh,
        which is how the panel retries."""
        self._status = instrument_view(public, me_pid) if public is not None else None
        self._reason = None
        if public is not None:
            if public.get("state") == "error":
                self._reason = public.get("error") or "not connected"
            elif public.get("retiring"):
                self._reason = "this instrument is being removed"
            elif not self._status.can_use_scope:
                self._reason = self._status.reason or self._status.text
        self._paint_status()
        self._paint_controls()

    def status_view(self) -> StatusView | None:
        return self._status

    def capture_in_progress(self) -> bool:
        return bool(self._pending) or bool(self._saving) or self._downloading > 0

    def saves_pending(self) -> bool:
        return bool(self._saving)

    def _blocked(self) -> bool:
        return self._reason is not None

    def _paint_status(self) -> None:
        """The meter's service or holder status, when it is not green. A failure is the status row's alone."""
        colour = self._status.color if self._status is not None else "green"
        self.status_label.setText(self._status.text if self._status is not None else "")
        self.status_label.setStyleSheet(colours.style(colour, self._dark))
        # green: the status bar says "Free"; the panel does not repeat it, and the line takes no room
        self.status_label.setVisible(colour != "green")

    def _mark_read(self) -> None:
        if self._readings_stale:
            return          # the header dates the numbers on show: only a good readings read moves it again
        self._read_at = datetime.now()
        self.read_at_label.setText(f"Read from the meter at {self._read_at:%H:%M:%S}")

    def _paint_status_row(self) -> None:
        """What the bar's status row says now: the busiest thing first, then a failure, else nothing."""
        if self._busy and any(tag != self._bench_tag for tag in self._pending):
            self.status_row.show_busy("Capturing…")
        elif self._saving:
            self.status_row.show_busy("Saving capture…")
        elif self._inflight is not None:
            text = f"{SENDING_SETUP} — {self._form_error}" if self._form_error else SENDING_SETUP
            self.status_row.show_busy(text)
        elif self._write_failure:
            self.status_row.show_error(self._write_failure)  # I4/R7-7: pinned over "Working…" through recovery
        elif self._busy:
            self.status_row.show_busy("Working…")
        elif self._form_error:
            self.status_row.show_error(self._form_error)     # a typed value the form refused (I5)
        elif self._failure:
            self.status_row.show_error(self._failure)
        elif self._write_blocked:
            self.status_row.show_error(self._write_blocked)   # R7-2: why writes are refused, in the meter's words
        else:
            self.status_row.clear()

    def _capture_tips(self) -> list[tuple[QPushButton, str]]:
        """The capture buttons, each with the tip it has when all is well. The 123's wording is the one
        it has always had; a meter with more inputs says what its own inputs are stored as."""
        tips = []
        for label, button in self.capture_buttons.items():
            if "+" not in label:
                tips.append((button, f"Capture the meter's input {label} as a Library record"))
            elif len(self._inputs) == 2:
                tips.append((button, "Capture both inputs: A is stored as channel 1, B as channel 2"))
            else:
                stored = ", ".join(f"{letter} as channel {n}" for n, letter in enumerate(self._inputs, start=1))
                tips.append((button, f"Capture all {len(self._inputs)} inputs: {stored}"))
        return tips

    def _paintable(self) -> list[tuple[QWidget, str]]:
        """Every control that asks the meter for something, with the tip it has when all is well."""
        return [
            *self._capture_tips(),
            (self.minmax_check, "Ask for the min/max record too: the meter's deepest capture"),
            (self.auto_set_button, "Let the meter choose its range, coupling and trigger"),
            (self.arm_button, "Arm one single-shot capture"),
            (self.force_trigger_button, "Trigger now, whether the signal is ready or not"),
            (self.screenshot_button, "Save a PNG of the meter's screen"),
            (self.trend_log_button, "Download the meter's TrendPlot recording as a log in the log folder"),
            (self.clock_button, "Set the meter's clock to this PC's time"),
            (self.keypad_button, "Lock or unlock the meter's front-panel buttons"),
            (self.save_setup_button, "Save the meter's setup to a file"),
            (self.load_setup_button, "Program a saved setup file into the meter"),
            (self.raw_setup_button, "See the setup exactly as the meter sent it"),
            (self.meter_button, f"Default setup, the meter's {len(self._store_registers())} setup registers, "
                                "power off and resets"),
            (self.list_memory_button, "Scan the meter's saved memory registers for occupied slots"),
            (self.recall_capture_button, "Recall the selected saved memory register and capture its waveform"),
        ]

    def _paint_controls(self) -> None:
        """One request at a time per meter, and nothing but Refresh while its slot says it cannot be used.
        A settings write is not "busy" for the form (ruling R7-5): the form stays usable while it runs, and
        every other action this meter takes is held until it ends."""
        free = (not self._busy and not self._pending and not self._blocked()
                and self._inflight is None)
        # a capture the person asked for keeps the capture buttons (and Space) off until its record is saved,
        # because the name only counts up once that save has gone through
        capture_free = free and not self._meta_saves
        capture_widgets = set(self.capture_buttons.values())
        for widget, tip in self._paintable():
            widget.setEnabled(capture_free if widget in capture_widgets else free)
            widget.setToolTip(self._reason or tip)
        if free:
            for label, button in self.capture_buttons.items():
                off_why = self._input_off_reason(label)
                if off_why is not None:
                    button.setEnabled(False)
                    button.setToolTip(off_why)
            why = self._recording_off_reason()
            if why is not None:                 # a recording the meter is not making is not worth asking for
                self.trend_log_button.setEnabled(False)
                self.trend_log_button.setToolTip(why)
            if not self._can_list_memory:
                self.list_memory_button.setEnabled(False)
            if not self._can_recall_capture or self.memory_combo.currentData() is None:
                self.recall_capture_button.setEnabled(False)
        self.memory_combo.setEnabled(free and self.memory_combo.count() > 0)
        if self._can_live:
            self.live_button.setEnabled(self.live_button.isChecked() or not self._blocked())
            self.save_frame_button.setEnabled(self._current_live is not None and not self._meta_saves)
        if self._has_depth:
            self.samples_combo.setEnabled(self._form_free())
        if self._has_replay:                    # one request at a time, and none while Live streams
            replay_free = capture_free and not self.live_button.isChecked()
            empty = self._replay_screens == 0   # Back to live empties the meter's buffer (hardware-notes 199C-7)
            self.replay_spin.setEnabled(replay_free and not empty)
            self.replay_capture_button.setEnabled(replay_free and not empty)
            self.replay_capture_button.setToolTip(REPLAY_EMPTY_TIP if empty else REPLAY_CAPTURE_TIP)
            # leaving Replay empties the buffer: offered only while the meter holds a screen
            self.replay_live_button.setEnabled(replay_free and self._meter_held)
        if self._is_190_2ch:
            if self.dmm_mode_combo is not None:
                dmm_ok = free and self._can_dmm
                self.dmm_mode_combo.setEnabled(dmm_ok)
                if self.dmm_rel_check is not None:
                    self.dmm_rel_check.setEnabled(dmm_ok)
                if self.dmm_probe_combo is not None:
                    self.dmm_probe_combo.setEnabled(dmm_ok)
        if self.settings_form is not None:
            free_form = self._form_free() and bool(self._settings)
            for name, widget in self.form_controls.items():
                if name == "A":
                    continue                       # shown, never writable (R4-7): its own tip stays
                usable = free_form and name not in self._missing_fields   # finding 5: no value, no edit
                if name in self._form_disabled:    # finding 4: the model's table names no write for this row
                    usable = False
                if name == "Trigger level" and self._settings.get("Trigger source", "A") == "Ext":
                    usable = False                 # the driver refuses the level while the source is Ext
                widget.setEnabled(usable)
        self.refresh_button.setEnabled(self._inflight is None)   # R7-8: held while a write is inflight; the
        # panel's own recovery read is not this button
        self.refresh_button.setToolTip("Read the meter again (this is how a meter panel retries)")
        self._paint_status_row()

    def _paint_clock(self) -> None:
        if self._clock is None:
            self.clock_label.setText("Meter clock: not read yet")
            self.clock_button.setStyleSheet("")
            return
        off = _clock_off(self._clock)
        self.clock_label.setText(f"Meter clock: {self._clock:%Y-%m-%d %H:%M:%S}"
                                 + (f" ({off} off this PC)" if off else ""))
        # the button is marked (amber) while the meter is off: the one thing on this row that asks for a change
        self.clock_button.setStyleSheet(colours.style("amber", self._dark) if off else "")

    # ---- theme and closing -------------------------------------------------------------------------
    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self._kv_delegate.set_dark(dark)
        self.settings_table.viewport().update()
        self.readings_table.viewport().update()
        self.view.apply_theme(dark)
        self.primary_capture_button.setStyleSheet(capture_style(dark))
        self.status_row.apply_theme(dark)
        self._show_live_state()
        for box, key in self._form_titled:          # the form's box titles follow the theme, as the Hantek's do
            setup_form.titled(box, box.title(), key, dark)
        self._paint_status()
        self._paint_clock()                 # the clock button's mark follows the theme too
        self._paint_meter_view()

    def shutdown(self) -> bool:
        """Let the saves this panel started finish (the window calls this when it closes, after it has
        stopped the worker, so no capture can arrive afterwards). False: a save is still on its way, and the
        panel must stay alive until it reports - the record belongs in the library, and in the note for the
        Capture all it was part of."""
        self.stop_live()
        done = self._save_pool.waitForDone(SAVE_WAIT_MS)
        if self._bench_tag is not None and self._bench_saving is None:
            self._end_bench(None, "cancelled")   # nothing will answer this request now the meter is closed
        return done


class _RawSetup(QDialog):
    """The setup block as the meter sent it: node ids and their bytes. Not modal - the panel and the meter
    stay usable behind it - because reading a setup costs the meter nothing."""

    def __init__(self, parent: QWidget, text: str, title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 400)
        layout = QVBoxLayout(self)
        self.box = QPlainTextEdit()
        self.box.setReadOnly(True)
        self.box.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.box.setPlainText(text)
        layout.addWidget(self.box)

    def text(self) -> str:
        return self.box.toPlainText()
