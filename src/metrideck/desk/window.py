"""MetriDeck's main window: theme, tabs, scope-status bar and the scope-control registry."""
from __future__ import annotations

import importlib.resources
import math
import os
import re
import sys
import tempfile
import threading
import time

from collections import ChainMap
from dataclasses import replace
from datetime import datetime

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QActionGroup, QColor, QDesktopServices, QFont, QFontDatabase, QKeySequence, QPainter,
                           QPixmap)
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
                               QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
                               QPushButton, QScrollArea, QTabWidget, QTextBrowser, QVBoxLayout, QWidget)

from ..auxio.files import left_out
from ..instruments.models import MODELS
from ..instruments.registry import HANTEK, load_instruments
from ..qt_gc import collect_garbage_on_gui_thread  # noqa: F401 - re-exported (moved to metrideck.qt_gc)
from ..service.bench import out_of_reach
from ..service.theme import apply_dark, apply_light, desk_stylesheet
from ..service.whats_on import what_is_on
from .. import colours
from . import status as st
from .analyse_tab import AnalyseTab
from .busy_popup import Busy
from .capture_tab import CaptureTab
from .files import use_own_windows
from ..config import DeskConfig, DeviceMath
from .instruments_page import BENCH, InstrumentsPage
from .io_page import IoPage
from ..records.library import CaptureRecord, Library, reload_verified, sidecar_absent
from .library_tab import LibraryTab
from .listing import CaptureLister
from .log_tab import LogTab
from .log_worker import LogWorker
from .meters_page import MetersPage
from ..records.report import app_version
from .report_tab import ReportTab
from .safe_state import KEYS, SafeStateButton, SafeStateInReach, SafeStateWindow, WhatIsOn, can_be_switched
from .status import StatusView
from .supplies_page import SuppliesPage

# the worker reconnects (auto-starting the service, or making it reopen USB) on the next action
_RECOVERABLE = (st.SERVICE_DOWN, st.SCOPE_DOWN)
CLOSE_DURING_CAPTURE = "A capture or a recording download is in progress — close anyway? It will be discarded."
CLOSE_WITH_OUTPUTS_ON = ("{outputs}\n\nSwitch them off before closing?\n\nYes switches them off and closes once "
                         "the instrument has confirmed it. No closes and leaves them as they are. Cancel keeps "
                         "MetriDeck open.")
CLOSE_WITH_BOARDS_ON = ("{outputs}\n\nMake everything safe before closing?\n\nYes switches supplies and loads off, then "
                        "puts the I/O boards at their safe values, and closes once they have confirmed it. No closes and "
                        "leaves everything as it is. Cancel keeps MetriDeck open.")
OUTPUTS_NOT_OFF = ("{outputs}\n\nMetriDeck could not confirm that everything was switched off, so it stays open. "
                   "Check the instrument itself.")
OUTPUTS_ONLY_SENT_OFF = ("{outputs}\n\nOFF was sent, but this instrument cannot confirm it for these outputs. Look at "
                         "the instrument.\n\nAre they off? Yes closes MetriDeck. Cancel keeps it open.")
BOARDS_ONLY_TOLD = ("{outputs}\n\nNobody but you can see whether they are. Look at the instruments.\n\nIs everything off, or "
                    "at its safe value? Yes closes MetriDeck. Cancel keeps it open.")
SWITCHING_OFF_RETRY_MS = 100
CLOSE_WITH_GENERATOR_ON = ("The generator of the Hantek {is_on}.\n\nSwitch it off before closing?\n\nYes switches it off "
                           "and closes once the scope has confirmed it. No closes and leaves it as it is. Cancel keeps "
                           "MetriDeck open.")
GENERATOR_NOT_OFF = ("The generator could not be confirmed off, so MetriDeck stays open. Look at the scope. To close all the "
                     "same, close again and answer No.")
REMOVE_WITH_OUTPUTS_ON = ("{name}: {outputs}.\n\nSwitch it off before it is removed?\n\nYes switches it off and removes it "
                          "once that is confirmed. No removes it as it is. Cancel keeps it in the list.")
REMOVE_OUT_OF_REACH = ("{name} may not be at its safe value: {outputs}. MetriDeck has no contact with it.\n\nWhile it is in the list, "
                       "MetriDeck makes it safe as soon as it answers. Once it is removed, nobody does.\n\nRemove it all the "
                       "same?")
GENERATOR_OFF_S = 15.0                  # how long the scope has for it
CLOSE_DURING_LOG = ("A log is running. Close anyway? Yes stops the log and closes once its files are "
                    "written; No keeps this window open and the log running.")
CLOSE_RETRY_MS = 1000                 # a meter thread that will not stop: the window asks it again this often
LOG_SHUTDOWN_S = 2.0                  # one try at stopping the log's thread; the retry timer tries again
MESSAGE_MS = 15000
HISTORY = 200                           # messages kept for View > Messages
TABS = ("Waveforms", "Meters", "Supplies & Loads", "I/O", "Log", "Analyse", "Report", "Library")
# the bench status shows the worst of its instruments: one instrument in trouble is worth looking at
WORSE = {"green": 0, "amber": 1, "red": 2}


def help_html() -> str:
    """Return the packaged offline user guide HTML from the installed distribution."""
    return importlib.resources.files("metrideck.desk").joinpath("help.html").read_text(encoding="utf-8")


def _help_file_path() -> Path:
    """Return a local file path to the packaged help HTML for opening in an external browser."""
    direct = Path(__file__).with_name("help.html")
    if direct.is_file():
        return direct
    target = Path(tempfile.gettempdir()) / f"metrideck_help_{app_version()}.html"
    target.write_text(help_html(), encoding="utf-8")
    return target


def _dot(colour: str, dark: bool) -> QPixmap:
    pm = QPixmap(14, 14)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(colours.trace(colour, dark)))
    p.setPen(Qt.NoPen)
    p.drawEllipse(1, 1, 12, 12)
    p.end()
    return pm


class DeskStatusBar(QWidget):
    """Colour dot, text, and (while someone else holds the scope) Ask to release / Override."""

    ask_release = Signal()
    override = Signal()

    def __init__(self) -> None:
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 0, 6, 0)
        self._dot = QLabel()
        self._text = QLabel()
        self.ask_button = QPushButton("Ask to release")
        self.override_button = QPushButton("Override")
        for b in (self.ask_button, self.override_button):
            b.setVisible(False)
        self.ask_button.clicked.connect(self.ask_release)
        self.override_button.clicked.connect(self.override)
        self.override_button.setToolTip("Stop the program holding the scope and take it (asks first)")
        for w in (self._dot, self._text, self.ask_button, self.override_button):
            lay.addWidget(w)
        self.setAttribute(Qt.WA_StyledBackground)        # so the class-scoped tint below is painted
        self._colour = "red"
        self._dark = True
        self.set_state("red", "")
        self._sync_min_height()

    def _sync_min_height(self) -> None:
        self.setMinimumHeight(max(b.sizeHint().height() for b in (self.ask_button, self.override_button)))

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_min_height()

    def set_state(self, colour: str, text: str, buttons: bool = False) -> None:
        self._colour = colour
        self._paint()
        self._text.setText(text)
        self.ask_button.setVisible(buttons)
        self.override_button.setVisible(buttons)

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self._paint()

    def _paint(self) -> None:
        """The state's dot, text colour and a faint tint behind the whole bar (scoped to this class, so the
        label and the buttons keep their own backgrounds)."""
        c, dark = self._colour, self._dark
        self._dot.setPixmap(_dot(c, dark))
        self._text.setStyleSheet(colours.style(c, dark))
        tint = colours.blend(colours.trace(c, dark), colours.WINDOW[dark], colours.APP_TINT)
        self.setStyleSheet(f"DeskStatusBar {{ background-color: {tint}; }}")
        self.override_button.setStyleSheet(f"QPushButton {{ color: {colours.text('red', dark)}; font-weight: 600; }}")
        self._sync_min_height()

    def set_text(self, text: str) -> None:
        self._text.setText(text)

    def text(self) -> str:
        return self._text.text()

    def color(self) -> str:
        return self._colour


def _fit_page(page: QWidget) -> None:
    """Let a compact window scroll a tab without shrinking its primary controls."""
    content = QWidget()
    content.setLayout(page.layout())
    scroll = QScrollArea()
    scroll.setFrameShape(QScrollArea.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setWidget(content)
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.addWidget(scroll)


def _takes_typing(w: QWidget) -> bool:
    """A list or table (or a child of one, such as an open combo popup or a view's viewport). A closed combo box is
    not one: after picking Points or Coupling with the mouse, Space still captures."""
    while w is not None:
        if isinstance(w, QAbstractItemView):
            return True
        w = w.parentWidget()
    return False


class MainWindow(QMainWindow):
    _ask_release = Signal()
    _override = Signal()
    _read_settings = Signal()

    def __init__(self, config: DeskConfig, worker=None, make_fluke_worker=None,
                 make_openlcr_worker=None) -> None:
        super().__init__()
        self.config = config
        self.setWindowTitle(f"MetriDeck {app_version()}")
        self.resize(1200, 760)
        if worker is None:
            from .worker import ScopeWorker
            worker = ScopeWorker().start()
        if make_fluke_worker is None:
            from .fluke_worker import FlukeWorker

            def make_fluke_worker(instrument):
                return FlukeWorker(instrument, captures_dir=config.captures_dir).start()
        if make_openlcr_worker is None:
            from .openlcr_worker import OpenLcrWorker

            def make_openlcr_worker(instrument):
                return OpenLcrWorker(instrument).start()
        self._make_fluke_worker = make_fluke_worker
        self._make_openlcr_worker = make_openlcr_worker
        self.worker = worker
        self._me_pid = getattr(worker, "me_pid", os.getpid())
        self._scope_controls: list[tuple[QWidget, str]] = []
        self._settings_controls: list[tuple[QWidget, str]] = []
        self._view: StatusView | None = None
        self._service_status: dict | None = None      # the service's own status, every instrument
        self._can_be_switched = False                 # ... and the instrument list has a supply, a load or a board
        self._capturing = False
        self._cancelling = False
        self._close_asked = False               # the close question, and the scope shutdown, happen once
        self._close_answers = None              # what was said about a running log and a running capture
        self._close_waiting = False             # a meter thread has not stopped: the window waits for it
        self._log_stopping = False              # ... and so does a log the person asked to stop by closing
        self._close_generator: float | None = None      # until when it has to be off; inf: settled
        self._close_outputs: str | None = None  # closing over what is on, in sight: "looking", "off", "boards",
                                                # "confirming", "settled" (see `_outputs_settled`)
        self._close_left_on: set[tuple[object, str]] = set()     # what may stay on: that has been asked, and answered No
        self._close_said = ""                   # the last waiting message, said once
        self._close_timer = QTimer(self)        # ... and asks it again on this timer
        self._close_timer.setInterval(CLOSE_RETRY_MS)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self._retry_close)
        self._diagnostic_error = "none"
        self.messages: list[tuple[datetime, str]] = []
        self._scope_state: tuple[bool, str | None] = (True, None)
        self._settings_asked = False            # the setup panel is filled once, when the scope is first usable
        self.library = Library(config.captures_dir)
        self.lister = CaptureLister(self.library, self)     # one background listing, shared by the tabs
        self.current_record: CaptureRecord | None = None     # Report's current record: the latest saved, or the last opened
        self.latest_saved: CaptureRecord | None = None       # the newest capture this Desk saved (Analyse's first row)
        # a save whose verified re-read failed once (a transient sidecar lock): kept pending so the
        # next listing retries it and the first row follows the new capture as soon as it is readable
        self._save_unverified: CaptureRecord | None = None

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.safe_state_button = SafeStateButton()          # in sight on every tab
        self.safe_state_window = SafeStateWindow(self)
        corner = QWidget()
        corner_row = QHBoxLayout(corner)
        corner_row.setContentsMargins(0, 2, 8, 2)
        self.what_is_on = WhatIsOn()
        corner_row.addWidget(self.what_is_on)
        corner_row.addWidget(self.safe_state_button)
        self.tabs.setCornerWidget(corner, Qt.TopRightCorner)
        self.what_is_on.asked.connect(self._show_instrument_that_is_on)
        self.safe_state_button.finished.connect(self.safe_state_window.show_stop)
        self.safe_state_button.failed.connect(self.safe_state_window.show_error)
        QApplication.instance().installEventFilter(self)   # single-key shortcuts vs type-ahead, see eventFilter
        self.device_math = DeviceMath(config)       # each instrument page's math setup, kept in the desk config
        self.capture_tab = CaptureTab(worker, self.library, self.register_scope_control,
                                      self.register_settings_control, device_math=self.device_math)
        # Per ADR-001 (Option B: Data-Model Split), Waveforms owns bench oscilloscopes + the bench-wide
        # "All instruments" overview, Meters owns the ScopeMeters, OpenLCR bridges and multimeters,
        # Supplies & Loads what can be switched on, and I/O the boards, with zero duplication between tabs.
        self.meters_page = MetersPage(self.library, config, self._make_fluke_worker, self._make_openlcr_worker,
                                      logs_dir=config.logs_dir, device_math=self.device_math)
        self.busy = Busy(self)                  # who has what somebody wants to change here: wait, or stop it
        self.supplies_page = SuppliesPage(config, self.busy)
        self.supplies_page.set_instruments(self.meters_page.followed())
        self.io_page = IoPage(config, self.busy)
        self._panels = ChainMap(self.meters_page.panels, self.supplies_page.panels)     # live: both pages' own
        self.instruments_page = InstrumentsPage(self.capture_tab, self.library,
                                                logs_dir=config.logs_dir, device_math=self.device_math,
                                                meter_panels=self._panels)
        # The Log tab is the desk's own log: its worker runs the log on a thread of its own, and saves any
        # waveforms it takes into this window's Library.
        self.log_worker = LogWorker(library=self.library, math_for=self.device_math.get)
        self.log_tab = LogTab(self.library, config, self.log_worker)
        self.io_page.profiles_changed.connect(self._update_log_instruments)
        self.analyse_tab = AnalyseTab(self.library, lambda: self.latest_saved, self.lister)
        self.report_tab = ReportTab(self.library, config, lambda: self.current_record, self.lister)
        self.library_tab = LibraryTab(self.library, config, self.lister)
        for name, page in zip(TABS, (self.instruments_page, self.meters_page, self.supplies_page, self.io_page,
                                     self.log_tab, self.analyse_tab, self.report_tab, self.library_tab)):
            self.tabs.addTab(page, name.replace("&", "&&"))         # a single & would underline the next letter
        for page in (self.capture_tab, self.log_tab, self.analyse_tab, self.report_tab, self.library_tab):
            _fit_page(page)
        self.log_tab.message.connect(self.show_message)
        # a finished log is news twice over: its three files in the logs folder, and any waveforms it
        # saved. Heard from the tab, not the worker: a window that swapped its worker for another still
        # refreshes, because the tab is what the worker is wired to.
        self.log_tab.log_finished.connect(lambda _reason: self.library_tab.refresh())
        self.log_tab.log_finished.connect(lambda _reason: self.lister.refresh())
        self.analyse_tab.record_updated.connect(self._on_record_updated)
        self.analyse_tab.record_updated.connect(lambda _r: self.report_tab.refresh())    # analysis counts
        self.library_tab.record_updated.connect(self._on_record_updated)
        self.library_tab.record_updated.connect(lambda _r: self.analyse_tab.refresh())
        self.library_tab.message.connect(self.show_message)
        self.library_tab.open_requested.connect(self._on_open_external)
        self.library_tab.report_requested.connect(self._on_add_to_report)
        self.library_tab.record_deleted.connect(self._on_record_deleted)
        self.library_tab.folders_changed.connect(self._on_folders_changed)
        self._last_tab: QWidget | None = self.instruments_page
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.analyse_tab.message.connect(self.show_message)
        # a save whose verified re-read failed once stays pending: every listing retries it (math F1)
        self.lister.listed.connect(self._retry_unverified_save)
        self.instruments_page.capture_saved.connect(self._on_capture_saved)
        self.instruments_page.capture_saved.connect(self.library_tab.on_capture_saved)
        self.instruments_page.capture_saved.connect(self.analyse_tab.on_capture_saved)
        self.instruments_page.capture_saved.connect(self.report_tab.on_capture_saved)
        self.instruments_page.record_changed.connect(self._on_record_updated)
        self.instruments_page.record_changed.connect(self.analyse_tab.on_record_changed)
        self.instruments_page.record_changed.connect(lambda _r: self.report_tab.refresh())
        self.instruments_page.group_finished.connect(lambda _manifest: self.lister.refresh())
        self.instruments_page.message.connect(self.show_message)
        # a TrendPlot recording downloaded from a meter is a log like any other: the Library lists it as
        # soon as it lands (the panel itself says where it went, through its own message)
        self.instruments_page.trend_log_saved.connect(lambda _path: self.library_tab.refresh())
        self.instruments_page.selected.connect(lambda _ident: self._on_instrument_changed())
        self.instruments_page.meter_selected.connect(self.show_instrument)
        # a ScopeMeter picked in Waveforms opens there, in its Waveform view: the Meters page lends its panel
        self.instruments_page.set_meter_lender(self.meters_page)
        self.instruments_page.instruments_changed.connect(self.meters_page.reload)
        # The "+ Add instrument…" row: the dialog writes the instrument list and tells a running service
        # about it. Meters rereads it, then Supplies & Loads, then everything that shows all instruments.
        self.instruments_page.add_requested.connect(self.instruments_page.open_add_dialog)
        # Meters tab signals -> shared Library / Analyse / Report / BenchView pipeline.
        self.meters_page.capture_saved.connect(self._on_capture_saved)
        self.meters_page.capture_saved.connect(self.library_tab.on_capture_saved)
        self.meters_page.capture_saved.connect(self.analyse_tab.on_capture_saved)
        self.meters_page.capture_saved.connect(self.report_tab.on_capture_saved)
        self.meters_page.capture_saved.connect(lambda _rec: self.instruments_page.refresh_bench())
        self.meters_page.record_changed.connect(self._on_record_updated)
        self.meters_page.record_changed.connect(self.analyse_tab.on_record_changed)
        self.meters_page.record_changed.connect(lambda _r: self.report_tab.refresh())
        self.meters_page.record_changed.connect(lambda _r: self.instruments_page.refresh_bench())
        self.meters_page.trend_log_saved.connect(lambda _path: self.library_tab.refresh())
        self.meters_page.sweep_saved.connect(self.report_tab.on_lcr_saved)
        self.meters_page.batch_saved.connect(self.report_tab.on_lcr_saved)
        self.meters_page.sweep_saved.connect(self.library_tab.on_lcr_saved)
        self.meters_page.batch_saved.connect(self.library_tab.on_lcr_saved)
        self.meters_page.message.connect(self.show_message)
        self.meters_page.selected.connect(lambda _ident: self._on_instrument_changed())
        self.meters_page.scope_selected.connect(self._show_hantek)
        if hasattr(worker, "set_meter_live"):
            self.meters_page.scope_live_requested.connect(worker.set_meter_live)
        if hasattr(worker, "meter_failed"):          # a failed poll for the Hantek tiles: said in Meters, not Waveforms
            worker.meter_failed.connect(self.meters_page.on_hantek_poll_failed)
        if hasattr(worker, "meter_skipped"):         # the memory is too deep to poll: the tiles say so
            worker.meter_skipped.connect(self.meters_page.on_hantek_poll_skipped)
        if hasattr(worker, "captured"):
            worker.captured.connect(self._on_hantek_captured)
        self.meters_page.settings_changed.connect(self.instruments_page.refresh_bench)
        self.meters_page.panel_leaving.connect(self.instruments_page.bench_page.instrument_leaving)
        self.meters_page.panel_closing.connect(self.instruments_page.bench_page.instrument_closing)
        self.meters_page.instruments_changed.connect(
            lambda: self.supplies_page.set_instruments(self.meters_page.followed())
        )
        self.meters_page.supply_selected.connect(self.show_instrument)
        self.meters_page.scope_stops.connect(self.instruments_page.stop_live)
        self.meters_page.supplies_watched.connect(self.supplies_page.set_watched)
        self.meters_page.add_requested.connect(self.instruments_page.open_add_dialog)
        self.supplies_page.readings_updated.connect(self.meters_page.deck.update_scpi_readings)
        for page in (self.supplies_page, self.io_page):
            page.message.connect(self.show_message)
            page.selected.connect(lambda _ident: self._on_instrument_changed())
            page.add_requested.connect(self.instruments_page.open_add_dialog)
            self.safe_state_window.enable.connect(page.enable)
        self.busy.message.connect(self.show_message)
        self.supplies_page.panel_leaving.connect(self.instruments_page.bench_page.instrument_leaving)
        self.supplies_page.panel_closing.connect(self.instruments_page.bench_page.instrument_closing)
        self.supplies_page.instruments_changed.connect(self.instruments_page.sync_bench)
        self.supplies_page.instruments_changed.connect(self._paint_status_bar)
        self.supplies_page.instruments_changed.connect(self._look_at_the_list)
        self._look_at_the_list()
        self.meters_page.capture_all_requested.connect(self._capture_all_bench)
        self.capture_tab.message.connect(self.show_message)
        self.capture_tab.cancelling.connect(self._on_cancelling)
        self.capture_tab.controls_changed.connect(self._apply_controls)
        self._read_settings.connect(worker.read_settings)
        self.capture_tab.read_requested.connect(self._start_read)

        self.desk_status = DeskStatusBar()
        self.busy_bar = QProgressBar()                  # the worker is talking to the scope (not a capture)
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setMaximumWidth(90)
        self.busy_bar.setMaximumHeight(14)
        self.busy_bar.setToolTip("Working with the scope…")
        self.busy_bar.hide()
        self.statusBar().addPermanentWidget(self.busy_bar)
        self.statusBar().addPermanentWidget(self.desk_status)
        self._build_menu()
        self._apply_theme(config.theme)

        self.io_page.state_changed.connect(self._on_instrument_changed)
        self.io_page.look_again.connect(self.instruments_page.read_files_again)
        self.desk_status.ask_release.connect(self._on_ask_release)
        self.desk_status.override.connect(self._on_override)
        self._ask_release.connect(worker.ask_release)       # queued onto the worker thread
        self._override.connect(worker.override)
        worker.status_changed.connect(self._on_status)
        if hasattr(worker, "service_status"):         # protocol 2: the list's dots and the meter panels
            worker.service_status.connect(self._on_service_status)
            self._on_service_status(getattr(worker, "last_service_status", None))   # the status it already has
        worker.progress.connect(self._on_progress)
        worker.capture_finished.connect(self._on_capture_end)
        worker.failed.connect(self._on_failed)
        if hasattr(worker, "diagnostic_error"):
            worker.diagnostic_error.connect(self._on_diagnostic_error)
        worker.release_asked.connect(self._on_release_asked)
        worker.busy.connect(self._on_busy)
        self._restore_geometry()
        # the worker only emits a view when it changes, and its first poll can finish before the signals above
        # were connected: ask it for the latest view instead of waiting for a change that may never come
        last = getattr(worker, "last_view", None)
        self._on_status(last if last is not None else StatusView(
            "red", "Scope service not running", None, False, "scope service not running", None))
        if config.problem:
            self.show_message(config.problem)

    # ---- structure ------------------------------------------------------------------------
    def fit_to_screen(self) -> None:
        """Shrink to the screen's free area (a 1366x768 laptop): the capture bar never sits under the taskbar."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            g = screen.availableGeometry()
            self.resize(min(self.width(), g.width() - 40), min(self.height(), g.height() - 60))
            f = self.frameGeometry()
            self.move(max(g.left(), min(f.left(), g.right() - f.width())),
                      max(g.top(), min(f.top(), g.bottom() - f.height())))

    def show_message(self, text: str) -> None:
        """In the status bar for a while, and kept in View > Messages."""
        self.messages.append((datetime.now(), text))
        del self.messages[:-HISTORY]
        self.statusBar().showMessage(text, MESSAGE_MS)

    def show_messages(self) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle("Messages")
        dlg.resize(640, 360)
        lay = QVBoxLayout(dlg)
        box = QPlainTextEdit()
        box.setReadOnly(True)
        lines = [f"{t:%H:%M:%S}  {m}" for t, m in self.messages]
        box.setPlainText("\n".join(lines) or "No messages yet.")
        lay.addWidget(box)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        dlg.show()
        return dlg

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt API
        """Plain letters and Space go to a focused list or table (type-ahead, ticking a row), not to the window-wide
        single-key shortcuts (L = Live, F = Fit, Space = Capture). Space also ticks a focused check box or presses a
        focused button. Ctrl/Alt shortcuts and Esc still work."""
        # (not in an `event` of its own: Qt would then delete this window through Python, with Python's lock held,
        # and wait for threads of the window that need the lock: for ever)
        if event.type() == QEvent.WindowBlocked and isinstance(obj, QWidget) and obj.isWindow():     # (this one, or a question)
            QTimer.singleShot(0, self, self._keep_safe_state_in_reach)      # (the question is not in sight yet)
        if (event.type() == QEvent.KeyPress and event.key() == Qt.Key_F12
                and event.modifiers() & ~Qt.KeypadModifier == Qt.ControlModifier and not self.safe_state_button.isHidden()):
            if not event.isAutoRepeat():        # (here and not a QShortcut, which is dead while a question is open)
                self.safe_state_button.click()
            return True
        if (event.type() == QEvent.ShortcutOverride and len(event.text()) == 1 and event.text().isprintable()
                and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
                and isinstance(obj, QWidget)
                and (_takes_typing(obj) or event.key() == Qt.Key_Space and isinstance(obj, QAbstractButton))):
            event.accept()
        return super().eventFilter(obj, event)

    def _act(self, menu, text: str, fn, keys=None, tip: str = ""):
        a = menu.addAction(text)
        if keys:
            a.setShortcut(QKeySequence(keys))
        if tip:
            a.setStatusTip(tip)
        a.triggered.connect(lambda _=False: fn())
        return a

    def _build_menu(self) -> None:
        bar = self.menuBar()
        file = bar.addMenu("&File")
        self._act(file, "&Open capture…", self.library_tab._on_open, "Ctrl+O")
        self._act(file, "&Import capture…", self.library_tab._on_import, "Ctrl+I")
        self._act(file, "&Export report", self._export, "Ctrl+E")
        file.addSeparator()
        self._act(file, "&Quit", self.close, "Ctrl+Q")
        cap = bar.addMenu("&Capture")
        ct = self.capture_tab
        # Capture, Live, and Read settings act on the instrument page that is showing (Hantek or a meter), never
        # on the bench view or another outer tab.
        self.capture_action = self._act(cap, "&Capture", self._capture_shown, "Space",
                                        "Take one capture of the instrument shown")
        self.live_action = self._act(cap, "&Live on/off", self._toggle_live_shown,
                                     "L", "Show the signal continuously on the instrument shown")
        # Ctrl+Shift+R reads the shown instrument again: the Hantek's settings (about 25 s of the scope's time)
        # or a meter panel's Refresh, which is that panel's own read on its own button
        self.read_action = self._act(cap, "&Read settings", self._read_shown, "Ctrl+Shift+R",
                                     "Read the shown instrument's settings again")
        # Cancel is not one of them: a scope capture that is running stays cancellable whatever is showing,
        # and cancelling asks nothing new of the scope.
        self._act(cap, "C&ancel the capture",
                  lambda: ct.cancel_button.isVisible() and ct.cancel_button.isEnabled() and ct.cancel_button.click(),
                  "Esc")
        an = bar.addMenu("&Analyse")
        self._act(an, "&Run analysis", self._run_analysis, "Ctrl+R")
        view = bar.addMenu("&View")
        self._act(view, "&Fit signals", lambda: self._plot().fit(), "F")
        self._act(view, "&Scope view (divisions)", lambda: self._plot().reset_view(), "Shift+F")
        view.addSeparator()
        for i, name in enumerate(TABS, 1):
            self._act(view, f"{name.replace('&', '&&')} tab", lambda i=i: self.tabs.setCurrentIndex(i - 1), f"Ctrl+{i}")
        view.addSeparator()
        view.addAction("&Messages…").triggered.connect(lambda: self.show_messages())
        menu = view.addMenu("&Theme")
        group = QActionGroup(self)
        self._theme_actions = {}
        for key, label in (("dark", "Dark"), ("light", "Light")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(self.config.theme == key)
            group.addAction(a)
            a.triggered.connect(lambda _=False, k=key: self.set_theme(k))
            self._theme_actions[key] = a
        helpm = bar.addMenu("&Help")
        self._act(helpm, "Copy &diagnostics", self.copy_diagnostics)
        self._act(helpm, "&Keyboard shortcuts", self.show_shortcuts, "F1")
        self._act(helpm, "&User guide", self.show_help)
        self._act(helpm, "&About MetriDeck", self._about)

    def copy_diagnostics(self) -> None:
        # Only fixed labels and application-controlled versions belong on the clipboard.
        v = self._view
        if v is None or v.reason == st.SERVICE_DOWN:
            state = "service unavailable"
        elif v.reason == st.SCOPE_DOWN:
            state = "scope missing"
        elif v.holder and not st.is_me(v.holder, self._me_pid):
            state = "busy"
        else:
            state = "available"
        phase = ("cancelling" if self._cancelling else
                 "capture" if self.capture_tab._explicit else
                 "saving" if self.capture_tab._saving else "idle")
        QApplication.clipboard().setText(
            f"MetriDeck version: {app_version()}\nConnection: {state}\n"
            f"Activity: {phase}\nLast error category: {self._diagnostic_error}")
        self.show_message("Diagnostics copied to clipboard.")

    def _update_instrument_actions(self) -> None:
        """Capture, Live, and Read settings work while the Hantek's page, a LAN scope page, or a meter's page
        is showing. The bench view and the other tabs take no instrument key."""
        if not hasattr(self, "capture_action"):
            return
        panel = self._meter_panel() or self._scope_panel()
        hantek = self._hantek_visible()
        can_capture = hantek or (panel is not None and hasattr(panel, "primary_capture_button"))
        can_read = hantek or (panel is not None and hasattr(panel, "refresh_button"))
        can_live = hantek or (panel is not None and bool(getattr(panel, "_can_live", False)))
        self.capture_action.setEnabled(can_capture)
        self.read_action.setEnabled(can_read)
        self.live_action.setEnabled(can_live)

    def _toggle_live_shown(self) -> None:
        """L: toggle Live waveform streaming on the Hantek, LAN scope, or Fluke ScopeMeter page that is showing."""
        if self._hantek_visible():
            button = self.capture_tab.live_button
        else:
            panel = self._meter_panel() or self._scope_panel()
            if panel is None or not getattr(panel, "_can_live", False):
                return
            button = panel.live_button
        if button.isEnabled():
            button.toggle()

    def _capture_shown(self) -> None:
        """Space: one capture of the instrument page that is showing. A meter's capture is its own panel's
        guarded request (the button), so the window never sends a meter a query itself."""
        if self._hantek_visible():
            button = self.capture_tab.capture_button
        else:
            panel = self._meter_panel() or self._scope_panel()
            if panel is None or not hasattr(panel, "primary_capture_button"):
                return
            button = panel.primary_capture_button
            if not button.isEnabled():
                # A+B is off only because one of its inputs is off: the input that is on is what Space captures
                # (the panel's own button, never a query the window sends)
                on = [b for b in panel.capture_buttons.values() if b is not button and b.isEnabled()]
                if len(on) == 1:
                    button = on[0]
        if button.isEnabled():
            button.click()

    def _read_shown(self) -> None:
        """Ctrl+Shift+R: the Hantek's settings read, a LAN scope's Read settings, or a meter panel's Refresh."""
        if self._hantek_visible():
            button = self.capture_tab.read_button
        else:
            panel = self._meter_panel() or self._scope_panel()
            if panel is None or not hasattr(panel, "refresh_button"):
                return
            button = panel.refresh_button
        if button.isEnabled():
            button.click()

    def _plot(self):
        page = self.tabs.currentWidget()
        if page is self.instruments_page:
            return self.instruments_page.visible_plot()
        if page is self.meters_page:
            return self.meters_page.visible_plot() or self.capture_tab.view
        if page is self.analyse_tab:
            return page.view
        return self.capture_tab.view

    def _on_hantek_captured(self, cap, settings, _live: bool = False) -> None:
        self.meters_page.update_hantek_capture(cap, settings)

    def _show_hantek(self) -> None:
        """Jump from the Hantek view's "Open in Waveforms" in Meters to Waveforms -> Hantek DSO2D15 (its controls)."""
        self.tabs.setCurrentWidget(self.instruments_page)
        self.instruments_page.select(HANTEK.id)

    def show_instrument(self, ident: str) -> None:
        """Open the tab that a meter, a supply, a load or a board belongs to, with that instrument in sight."""
        page = next((page for page in (self.supplies_page, self.io_page) if ident in page.panels), self.meters_page)
        self.tabs.setCurrentWidget(page)
        page.select(ident)
        self._on_instrument_changed()

    def _capture_all_bench(self) -> None:
        """Triggered by the Meters deck's Capture all button: switch to All instruments and capture."""
        self.tabs.setCurrentWidget(self.instruments_page)
        self.instruments_page.select(BENCH)
        self.instruments_page.bench_page.capture()

    def _run_analysis(self) -> None:
        self.tabs.setCurrentWidget(self.analyse_tab)
        self.analyse_tab.run()

    def _export(self) -> None:
        self.tabs.setCurrentWidget(self.report_tab)
        self.report_tab.export()

    def shortcut_lines(self) -> list[str]:
        out = [f"{QKeySequence(KEYS).toString(QKeySequence.NativeText):<14} Safe State, also while a question is open"]
        for top in self.menuBar().actions():
            m = top.menu()
            for a in (m.actions() if m else []):
                if not a.shortcut().isEmpty():
                    text = re.sub("&(.)", r"\1", a.text())             # &Fit is Fit, && is &
                    out.append(f"{a.shortcut().toString(QKeySequence.NativeText):<14} {text}")
        return out

    def show_shortcuts(self) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle("Keyboard shortcuts")
        dlg.resize(620, 420)
        lay = QVBoxLayout(dlg)
        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setPlainText("\n".join(self.shortcut_lines() + [
            "", "Library: double-click = Analyse, F2 = rename, Delete = delete.",
            "Space, L (Live), and Ctrl+Shift+R act on the instrument page that is showing. "
            "Nothing starts from the All instruments page.",
            "Space ticks a focused check box.",
            "Space, L and F type into a focused text field, list or table instead."]))
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setFamilies(["Consolas", "Cascadia Mono", "Courier New", mono.family()])
        mono.setStyleHint(QFont.Monospace)
        box.setFont(mono)                                   # the key column lines up
        lay.addWidget(box)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        dlg.show()
        return dlg

    def show_help(self) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle("MetriDeck — User guide")
        dlg.resize(760, 560)
        lay = QVBoxLayout(dlg)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        try:
            browser.setHtml(help_html())
        except OSError as e:
            browser.setPlainText(f"Could not load the packaged user guide: {e}")
        lay.addWidget(browser)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        open_btn = bb.addButton("Open in browser", QDialogButtonBox.ActionRole)
        open_btn.clicked.connect(self._open_help_in_browser)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        dlg.show()
        self._help_dialog = dlg
        return dlg

    def _open_help_in_browser(self) -> None:
        try:
            path = _help_file_path()
        except OSError as e:
            self.show_message(f"Could not open user guide: {e}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.show_message(f"User guide file: {path}")

    def _open_readme(self) -> QDialog:
        return self.show_help()

    def _about(self) -> None:
        QMessageBox.about(self, "About MetriDeck",
                          f"MetriDeck {app_version()}\n\nCapture, log, analyse, and report across bench instruments "
                          "through the MetriDeck service.\n\nPress F1 for the keyboard shortcuts.")

    def _apply_theme(self, theme: str) -> None:
        """The app palette and every tab's own colours (at startup and on a switch)."""
        dark = theme != "light"
        (apply_dark if dark else apply_light)(QApplication.instance())
        self.setStyleSheet(desk_stylesheet(dark))
        for w in (self.capture_tab, self.log_tab, self.analyse_tab, self.report_tab,
                  self.library_tab, self.desk_status, self.what_is_on):
            w.apply_theme(dark)
        self.instruments_page.apply_theme(dark)
        self.meters_page.apply_theme(dark)
        self.supplies_page.apply_theme(dark)
        self.io_page.apply_theme(dark)

    def set_theme(self, theme: str) -> None:
        self._apply_theme(theme)
        self.config.theme = "light" if theme == "light" else "dark"
        self._theme_actions[self.config.theme].setChecked(True)
        try:
            self.config.save()
        except OSError as e:
            # the theme is shown, but it is not kept: say so (the settings file may be locked by OneDrive)
            self.show_message(f"Could not save the theme: {e}")

    # ---- scope-control registry -----------------------------------------------------------
    def register_scope_control(self, widget: QWidget) -> None:
        self._scope_controls.append((widget, widget.toolTip()))
        self._apply_controls()

    def register_settings_control(self, widget: QWidget) -> None:
        self._settings_controls.append((widget, widget.toolTip()))
        self._apply_controls()

    def scope_controls_enabled(self, enabled: bool, reason: str | None) -> None:
        self._scope_state = (enabled, reason)
        self._apply_controls()

    def _apply_controls(self) -> None:
        enabled, reason = self._scope_state
        for w, tip in self._scope_controls:
            w.setEnabled(enabled)
            w.setToolTip(tip if enabled else (reason or tip))
        lock = self._view.settings_locked_by if self._view else None
        tab = getattr(self, "capture_tab", None)            # None while the tab registers its controls
        if tab is not None:
            tab.set_lock(lock if enabled else None)
            if tab._reading:                                # "Read settings" stays off until its read is in
                tab.read_button.setEnabled(False)
        for w, tip in self._settings_controls:
            if not enabled:
                w.setEnabled(False)
                w.setToolTip(reason or tip)
            elif lock:
                w.setEnabled(False)
                w.setToolTip(f"settings locked by {lock}")
            else:
                w.setEnabled(True)
                w.setToolTip(tip)

    # ---- worker events --------------------------------------------------------------------
    def _on_status(self, v: StatusView) -> None:
        self._view = v
        if self._capturing:
            self.desk_status.set_state(v.color, self.desk_status.text(), buttons=False)
        else:
            self._paint_status_bar()
        enabled = v.can_use_scope or v.reason in _RECOVERABLE
        self.scope_controls_enabled(enabled, None if enabled else v.reason)
        self.capture_tab.set_connection(v.reason)
        if v.can_use_scope and not self._settings_asked:
            # once: a full read takes ~25 s on the real scope. Later reads come from the worker (after
            # another program held the scope, or its own changes) or the "Read settings" button.
            self._settings_asked = True
            self._start_read()

    def _on_service_status(self, status: dict | None) -> None:
        """The service's own status, which names every instrument (None: no service, or one too old to say).
        The instrument list's dots and the meter panels come from this, not from the Hantek's `StatusView`."""
        self._service_status = status
        self.busy.set_status(status, self._me_pid)
        self.safe_state_window.set_status(status)
        self._offer_safe_state()
        self.what_is_on.show_these(what_is_on(status))
        self.meters_page.set_status(status, self._me_pid)
        self.supplies_page.set_status(status, self._me_pid)
        self.io_page.set_status(status, self._me_pid)
        self.instruments_page.set_status(status, self._me_pid)
        self._update_log_instruments()
        if not self._capturing:
            self._paint_status_bar()

    def _look_at_the_list(self) -> None:
        """The instrument list has changed: which boards there are, and whether anything can be switched."""
        try:
            items = load_instruments()
        except Exception:                                 # noqa: BLE001 - an unreadable list: the button is in sight
            self._can_be_switched = True
        else:
            self._can_be_switched = any(can_be_switched(config.model) for config in items)
            self.io_page.set_instruments(items)
            self.io_page.set_left_out(left_out())
        self._update_log_instruments()
        self._offer_safe_state()

    def _update_log_instruments(self) -> None:
        self.log_tab.set_instruments(self._log_instruments(), self.io_page.profiles())

    def _offer_safe_state(self) -> None:
        """Its button is there as soon as the list, or the service, has something that it could switch off."""
        in_service = ((self._service_status or {}).get("instruments") or {}).values()
        there = self._can_be_switched or any("outputs" in e or "io" in e for e in in_service)
        self.safe_state_button.setVisible(there)
        use_own_windows(there)

    def _show_instrument_that_is_on(self, ident: str) -> None:
        page = self.supplies_page if ident in self.supplies_page.panels else self.io_page
        self.tabs.setCurrentWidget(page)
        if ident in page.panels:
            page.select(ident)

    def _log_instruments(self) -> list[tuple[str, str]]:
        """What the Log tab offers readings for, as (id, model): every instrument the service names, or the
        instrument list while no service has answered. The worker resolves a log's instruments the same way,
        so the picker can only ever ask for what a log could open."""
        instruments = (self._service_status or {}).get("instruments") or {}
        if instruments:
            return [(ident, str(slot.get("model") or "")) for ident, slot in sorted(instruments.items())]
        try:
            return [(config.id, config.model) for config in load_instruments()]
        except Exception:                                 # noqa: BLE001 - an unreadable list offers nothing
            return []

    # ---- the instrument being shown ---------------------------------------------------------
    def _hantek_visible(self) -> bool:
        """The scope's own page is what the person is looking at: its keys, its menu and its status."""
        return (self.tabs.currentWidget() is self.instruments_page
                and self.instruments_page.current() == HANTEK.id)

    def _shown_meter(self) -> str | None:
        """The instrument whose panel is showing: the selection of the Meters tab or of Supplies & Loads, or a
        ScopeMeter opened in Waveforms."""
        page = self.tabs.currentWidget()
        if page in (self.meters_page, self.supplies_page):
            return page.current()
        if page is self.instruments_page:
            return self.instruments_page.shown_meter()
        return None

    def _meter_panel(self):
        """That instrument's panel, or None."""
        ident = self._shown_meter()
        return None if ident is None else self._panels.get(ident)

    def _scope_panel(self):
        """A non-Hantek oscilloscope panel currently shown in the Waveforms tab, or None."""
        if self.tabs.currentWidget() is not self.instruments_page:
            return None
        ident = self.instruments_page.current()
        if ident in (HANTEK.id, BENCH):
            return None
        return self.instruments_page.panels.get(ident)

    def _shown_status(self) -> StatusView:
        """What the status bar shows: the selected instrument's state, or every instrument's at the bench."""
        if self.tabs.currentWidget() is self.io_page and (state := self.io_page.state()) is not None:
            colour, words = state
            return StatusView(colour, f"{self.io_page.current()}: {words}", None, False, None, None)
        if self.tabs.currentWidget() in (self.meters_page, self.supplies_page) or self._shown_meter() is not None:
            ident = self._shown_meter()
            if ident is not None and ident in self._panels:
                panel = self._panels[ident]
                view = self._meter_view(ident)
                # a panel that failed its own request says why: the slot may still look fine, and its words are better
                return view if getattr(panel, "last_failure", None) is None else StatusView(
                    "red", panel.last_failure, view.holder, view.can_use_scope, view.reason, None)
            return self._view or st.view(self._service_status, self._me_pid)
        ident = self.instruments_page.current()
        if ident not in (HANTEK.id, BENCH) and ident in self.instruments_page.panels:
            panel = self.instruments_page.panels[ident]
            view = self._meter_view(ident)
            return view if getattr(panel, "last_failure", None) is None else StatusView(
                "red", panel.last_failure, view.holder, view.can_use_scope, view.reason, None)
        if ident == BENCH:
            instruments = (self._service_status or {}).get("instruments") or {}
            shown = [(MODELS[HANTEK.model].display_name, self._view or st.view(self._service_status, self._me_pid))]
            for panel_ident in self.instruments_page.ordered_ids():     # bench order, Hantek first
                if panel_ident != HANTEK.id:
                    label = self.instruments_page.display_name(panel_ident)
                    shown.append((label, st.instrument_view(instruments.get(panel_ident), self._me_pid)))
            colour = "green"
            for _label, v in shown:                     # the worst of them: one problem is a problem
                if WORSE[v.color] > WORSE[colour]:
                    colour = v.color
            return StatusView(colour, " · ".join(f"{label}: {v.text}" for label, v in shown),
                              None, False, None, None)
        return self._view or st.view(self._service_status, self._me_pid)

    def _meter_view(self, ident: str) -> StatusView:
        slot = ((self._service_status or {}).get("instruments") or {}).get(ident)
        return st.instrument_view(slot, self._me_pid)

    def _paint_status_bar(self) -> None:
        """The status bar speaks of the instrument being shown. Ask/Override need one target, so they are not
        offered while the bench view (which shows every instrument) is up. They follow whether someone else
        holds the instrument, not the colour: a meter panel's own failure shows red, and that failure is
        often the very refusal Ask/Override exist for."""
        v = self._shown_status()
        if self.tabs.currentWidget() is self.io_page:
            self.desk_status.set_state(v.color, v.text)
            return
        mine = st.is_me(v.holder, self._me_pid)
        if self.tabs.currentWidget() in (self.meters_page, self.supplies_page) or self._shown_meter() is not None:
            ident = self._shown_meter()
            one = ident is not None and ident in self._panels
            held = self._meter_view(ident).color == "amber" if one else (v.color == "amber")
        else:
            ident = self.instruments_page.current()
            one = ident != BENCH
            held = v.color == "amber"
        # (a supply or load is waited for, or its program stopped, by clicking what one wants to change)
        self.desk_status.set_state(v.color, v.text,
                                   buttons=one and held and not mine and ident not in self.supplies_page.panels)

    def _on_instrument_changed(self) -> None:
        if not self._capturing:
            self._paint_status_bar()
        self._update_instrument_actions()

    def _start_read(self) -> None:
        """A settings read starts: the panel says so (and can recover from a failed read), then the
        worker reads (the automatic first read and the "Read settings" button go the same way)."""
        self.capture_tab.begin_read()
        self._read_settings.emit()

    def _on_capture_saved(self, record: CaptureRecord) -> None:
        self.current_record = record
        # The report carries the record as the save read it; a page edit can rewrite its sidecar
        # while the save was still pending. Cache what the library holds now, but only from a
        # verified sidecar read: a bare .npz record (read failed) is not the capture's content and
        # must never become the row Analyse edits from (math F1). A failed re-read keeps the save
        # pending: the next listing retries it (`_retry_unverified_save`), so the first row never
        # stays on the previous capture once this one is readable (review, fix round 2).
        fresh = reload_verified(record)
        if fresh is not None:
            self.latest_saved = fresh
            self._save_unverified = None
        elif sidecar_absent(record):
            # Confirmed absent (final review I1, R-A4): a save whose metadata write warned left a
            # valid bare .npz - the capture is usable as it is. Analyse gets an independent copy of
            # the save's record - the same description, copied lists, no math and no analyses - with
            # no disk read: it cannot fail, cannot fall back to the caller's object the page's
            # MathKeeper holds, and the row keeps the save-time name and client (final review round
            # 3, R-A11). A verified re-read (a sidecar appearing since) takes over on the next listing.
            self.latest_saved = replace(record, math=[], analyses=[],
                                        channels=list(record.channels), settings=dict(record.settings),
                                        group=dict(record.group) if record.group is not None else None)
            self._save_unverified = None
        else:
            self._save_unverified = record

    def _retry_unverified_save(self, _records) -> None:
        """Retry the verified re-read of a save whose first one failed (a transient sidecar lock), on
        every listing: once it succeeds the new capture replaces the first row and the selection
        follows it just as a normal save's report does (math F1, review I1/New-B)."""
        pending = self._save_unverified
        if pending is None:
            return
        fresh = reload_verified(pending)
        if fresh is not None:
            self._save_unverified = None
            self.latest_saved = fresh
            self.analyse_tab.on_capture_saved(fresh)

    def _on_tab_changed(self, _i: int) -> None:
        prev = self._last_tab
        w = self.tabs.currentWidget()
        self._last_tab = w
        if prev in (self.meters_page, self.supplies_page, self.io_page) and w is not prev:
            prev.on_tab_left()
        if prev is self.instruments_page and w is not self.instruments_page:
            self.instruments_page.on_tab_left()     # a borrowed ScopeMeter panel goes back to Meters first
        self._update_instrument_actions()
        if not self._capturing:
            self._paint_status_bar()
        if w in (self.meters_page, self.supplies_page, self.io_page, self.instruments_page):
            w.on_tab_entered()
        elif w is self.report_tab or w is self.library_tab:
            w.activated()

    def _on_open_external(self, record: CaptureRecord) -> None:
        if record.error:
            self.show_message(f"Not a usable capture: {record.error}")
            return
        self.current_record = record
        self.analyse_tab.show_record(record)            # shown and pinned in Analyse; the first row stays the latest save
        self.tabs.setCurrentWidget(self.analyse_tab)

    def _on_add_to_report(self, record: CaptureRecord) -> None:
        self.report_tab.include(record)
        self.tabs.setCurrentWidget(self.report_tab)

    def _on_record_deleted(self, record: CaptureRecord) -> None:
        if self.current_record is not None and self.current_record.npz == record.npz:
            self.current_record = None
        if self.latest_saved is not None and self.latest_saved.npz == record.npz:
            self.latest_saved = None
        self.analyse_tab.refresh()
        self.report_tab.refresh()

    def _on_folders_changed(self) -> None:
        self.analyse_tab.refresh()
        self.report_tab.refresh()

    def _on_record_updated(self, record: CaptureRecord) -> None:
        # A page rewrite (or an Analyse/Library edit) reports its record; the sidecar can have
        # advanced since, so cache what the library holds now - from a verified read only, the
        # same rule as the save report above (math F1, review I1). Unverified: keep the cache.
        fresh = reload_verified(record)
        if fresh is None:
            return
        if self.current_record is not None and self.current_record.npz == record.npz:
            self.current_record = fresh
        if self.latest_saved is not None and self.latest_saved.npz == record.npz:
            self.latest_saved = fresh

    def _on_progress(self, done: int, total: int) -> None:
        self._capturing = True
        self.busy_bar.hide()                            # the capture has its own progress bar
        pct = int(100 * done / total) if total else 0
        text = "Cancelling: finishing the current transfer…" if self._cancelling else f"Capturing… {pct} %"
        self.desk_status.set_state("amber", text, buttons=False)

    def _on_cancelling(self) -> None:
        self._cancelling = True
        if self._capturing:
            self.desk_status.set_state("amber", "Cancelling: finishing the current transfer…", buttons=False)

    def _end_capture(self) -> None:
        self._cancelling = False
        if self._capturing:
            self._capturing = False
            if self._view is not None:
                self._on_status(self._view)

    def _on_capture_end(self, *_a) -> None:
        self._end_capture()

    def _on_busy(self, on: bool) -> None:
        self.busy_bar.setVisible(bool(on) and not self._capturing)

    def _on_failed(self, message: str) -> None:
        self.show_message("Capture cancelled." if message == "cancelled" else message)

    def _on_diagnostic_error(self, category: str) -> None:
        if category in {"cancelled", "service unavailable", "scope missing", "trigger", "busy", "other"}:
            self._diagnostic_error = category

    def _on_release_asked(self, delivered: bool) -> None:
        holder = self._shown_status().holder or {}
        name = holder.get("name", "the holder")
        what = "meter" if self._meter_panel() is not None else "scope"
        msg = (f"Asked {name} to release the {what}" if delivered else
               f"{name} doesn't respond to release requests — use Override to take the {what}")
        self.show_message(msg)

    def _on_ask_release(self) -> None:
        panel = self._meter_panel() or self._scope_panel()
        if panel is not None:
            panel.ask_release()                       # of this very instrument; off the GUI thread
        else:
            self._ask_release.emit()

    def _on_override(self) -> None:
        meter = self._meter_panel()
        panel = meter or self._scope_panel()
        Btn = QMessageBox.StandardButton
        view = self._shown_status()
        holder = view.holder or {}
        what = "meter" if meter is not None else "scope"
        text = (f"Stop {holder.get('name', '?')} (PID {holder.get('pid', '?')}) and take the {what}? "
                "Its run will be marked interrupted.")
        answer = QMessageBox.question(self, "Override", text, Btn.Yes | Btn.No, Btn.No)
        if answer == QMessageBox.StandardButton.Yes:
            if panel is not None:
                panel.override()                      # of this very instrument; off the GUI thread
            else:
                self._override.emit()

    # ---- the Safe State button while a question is open ------------------------------------
    def _keep_safe_state_in_reach(self) -> None:
        question = QApplication.activeModalWidget()
        if question is None or not question.isVisible() or self.safe_state_button.isHidden():
            return
        if question.findChild(SafeStateInReach) is None:
            SafeStateInReach(question, self.safe_state_button).show()

    # ---- a supply or load is taken out of the instrument list ------------------------------
    def before_removal(self, ident: str, go_on: Callable[[], None]) -> None:
        """Offer to switch it off first, as closing does. `go_on`: remove it."""
        panel = self.supplies_page.panels.get(ident)
        if panel is None:
            self._before_a_board_is_removed(ident, go_on)
            return
        panel.assess()
        self._once(lambda: not panel.assessing(), lambda: self._ask_before_removal(ident, panel, go_on))

    def _before_a_board_is_removed(self, ident: str, go_on: Callable[[], None]) -> None:
        """One that can be reached is made safe by its removal. One that cannot is tried once, and then never again."""
        answer: list[list[str]] = []

        def look() -> None:
            try:
                answer.append(out_of_reach(ident))
            except Exception as exc:  # noqa: BLE001 - then nobody knows
                answer.append([f"something ({exc})"])
        threading.Thread(target=look, name="before-removal", daemon=True).start()

        def then() -> None:
            left = answer[0] if answer else ["something (the MetriDeck service does not answer)"]
            Btn = QMessageBox.StandardButton
            if not left or QMessageBox.question(self, "Remove instrument", REMOVE_OUT_OF_REACH.format(
                    name=ident, outputs=", ".join(left)), Btn.Yes | Btn.No, Btn.No) == Btn.Yes:
                go_on()
        self._once(lambda: bool(answer), then)

    def _ask_before_removal(self, ident: str, panel, go_on: Callable[[], None]) -> None:
        Btn = QMessageBox.StandardButton
        if left := panel.outputs_left_on(unconfirmed=False):
            answer = QMessageBox.question(self, "Remove instrument", REMOVE_WITH_OUTPUTS_ON.format(
                name=panel.title, outputs=", ".join(left)), Btn.Yes | Btn.No | Btn.Cancel, Btn.Yes)
            if answer == Btn.Cancel:
                return
            if answer == Btn.Yes:
                panel.switch_off_for_closing()
                self._once(lambda: not panel.switching_off(), lambda: self._removal_after_off(panel, go_on))
                return
        go_on()

    def _removal_after_off(self, panel, go_on: Callable[[], None]) -> None:
        if left := panel.outputs_left_on(unconfirmed=False):
            QMessageBox.warning(self, "Remove instrument", f"{panel.title}: {', '.join(left)}. It could not be switched off, "
                                "so it was not removed.")
            return
        go_on()

    def _once(self, ready: Callable[[], bool], then: Callable[[], None], until: float | None = None) -> None:
        """`then`, once `ready`, or after 15 s in any case."""
        until = time.monotonic() + 15.0 if until is None else until
        if ready() or time.monotonic() > until:
            then()
        else:
            QTimer.singleShot(50, self, lambda: self._once(ready, then, until))

    # ---- geometry / close -----------------------------------------------------------------
    def _restore_geometry(self) -> None:
        g = self.config.window.get("geometry")
        if isinstance(g, str):
            try:
                self.restoreGeometry(QByteArray.fromBase64(g.encode("ascii")))
            except Exception:
                pass

    def _ask_close_questions(self) -> dict[str, bool]:
        """What the person says about closing over a log, and over a capture - both questions in one go,
        before anything is stopped or hidden. Answering one can then never leave the window hidden and
        waiting on a log the other answer has just stopped; and a question is never asked a second time
        while the close it belongs to is still under way. Empty when nothing is running to ask about."""
        Btn = QMessageBox.StandardButton
        answers: dict[str, bool] = {}
        if self.log_worker.is_logging():
            answers["log"] = QMessageBox.question(self, "Close MetriDeck", CLOSE_DURING_LOG,
                                                  Btn.Yes | Btn.No, Btn.No) == Btn.Yes
        if (self.capture_tab.capture_in_progress() or self.instruments_page.capture_in_progress()
                or self.meters_page.capture_in_progress()):
            answers["capture"] = QMessageBox.question(self, "Close MetriDeck", CLOSE_DURING_CAPTURE,
                                                      Btn.Yes | Btn.No, Btn.No) == Btn.Yes
        return answers

    def closeEvent(self, event) -> None:
        if not self._close_asked and not self._log_stopping and self._close_answers is None:
            if not self._outputs_settled() or not self._generator_settled():
                event.ignore()
                return
            self._close_answers = self._ask_close_questions()
        if self._close_answers and False in self._close_answers.values():
            # "No" to either: nothing has been stopped and nothing hidden, so the next close asks again and
            # finds everything - the log, the capture, this window - exactly as it was.
            self._close_answers = None
            self._end_output_close()
            event.ignore()
            return
        self.busy.shutdown()                    # it closes, now or in a moment: no popup may stay, or come up, without it
        self.safe_state_window.hide()
        if self._close_answers.get("log") and not self._log_stopping and self.log_worker.is_logging():
            # Stop first: the log finalizes its own files and lets go of its instruments, and nothing else
            # in the window is shut down while that is still happening.
            self.log_worker.stop_log()
            self._log_stopping = True
        if self._log_stopping and (self.log_worker.is_logging()
                                   or not self.log_worker.shutdown(LOG_SHUTDOWN_S)):
            # The log's thread has not finished writing, or will not stop. Its saves and its instrument
            # session are still live, so nothing is drained yet: the window hides itself, stays open, and
            # asks it again a second later, exactly as it does for a stubborn meter thread.
            self.hide()
            event.ignore()
            self._close_timer.start()
            if not self._close_waiting:
                self._close_waiting = True
                self.show_message("A log is still writing. MetriDeck closes as soon as it is finished.")
            return
        self._log_stopping = False
        if not self._close_asked:
            try:
                self.config.window["geometry"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
                self.config.save()
            except OSError:
                pass
            self.log_worker.shutdown()          # a log that already ended leaves no thread behind
            self._close_asked = True            # asked once: a retry is not a new request to close
        scope_stopped = self.worker.shutdown() is not False     # first: no capture can arrive after the draining
        waveforms_stopped = self.instruments_page.stop_workers()
        meters_stopped = self.meters_page.stop_workers()
        self.supplies_page.stop_workers()
        boards_stopped = self.io_page.stop_workers()
        if not (scope_stopped and waveforms_stopped and meters_stopped and boards_stopped):
            # A meter thread is still talking to its meter. Its saves must not be drained while a capture
            # can still land in them, so nothing is drained yet: the window hides itself, stays open, and
            # asks that meter again a second later until every thread has stopped.
            self.hide()
            event.ignore()
            self._close_timer.start()
            if not self._close_waiting:
                self._close_waiting = True
                self.show_message("An instrument is still answering. MetriDeck closes as soon as it is finished.")
            return
        self._close_timer.stop()
        QCoreApplication.sendPostedEvents()     # a capture already on its way is delivered (and saved)
        # Drain meters_page before instruments_page so any meter Capture all saves land and emit
        # bench_capture_done before instruments_page.bench_page.shutdown() finalizes the manifest.
        draining = [self._drain(tab) for tab in (self.meters_page, self.supplies_page, self.io_page,
                                                 self.instruments_page, self.analyse_tab, self.report_tab,
                                                 self.library_tab)]
        if False in draining:
            # A capture is still being written. Its record and the note for the Capture all it was part of
            # are only known when that finishes, and the result has nowhere to come back to in a closed
            # window: hide, and close again once it has landed, exactly as a stubborn meter is waited for.
            self.hide()
            event.ignore()
            self._close_timer.start()
            if not self._close_waiting:
                self._close_waiting = True
                self.show_message("MetriDeck is saving a capture. It closes as soon as that is finished.")
            return
        self.lister.shutdown()
        QCoreApplication.sendPostedEvents()
        super().closeEvent(event)
        if self._close_waiting:
            # Qt ends the program when the last *visible* window closes; this one hid itself while it
            # waited for a meter, so that never happens on its own and the program would linger unseen
            self._quit_if_last_window()

    def _outputs_settled(self) -> bool:
        """Before anything else is stopped, and with the window in sight: no new change to a supply, a load or a
        board, a fresh look at every one once what each was doing has ended, then the question, then the OFFs it
        asked for, then the boards (a relay does not open under load if that can be avoided), and a person's word
        for the outputs that cannot report themselves. False: not yet (the window asks again on a timer), or the
        close was cancelled or failed and the window stays."""
        power, boards, Btn = self.supplies_page, self.io_page, QMessageBox.StandardButton
        if self.safe_state_button.running():
            return self._wait_for_outputs("A Safe State is under way. MetriDeck closes as soon as it is through.")
        if self._close_outputs is None:
            for page in (power, boards):
                page.fence_outputs()
                page.assess_outputs()
            self._close_outputs = "looking"
        if self._close_outputs == "looking":
            if power.assessing_outputs() or boards.assessing_outputs():
                return self._wait_for_outputs("Looking at what is on before closing.")
            left, at_boards = power.outputs_left_on(), boards.outputs_left_on()
            which = power.which_are_left_on() | boards.which_are_left_on()
            if which <= self._close_left_on:
                self._close_outputs = "settled"
            else:
                question = CLOSE_WITH_BOARDS_ON if at_boards else CLOSE_WITH_OUTPUTS_ON
                answer = QMessageBox.question(self, "Close MetriDeck",
                                              question.format(outputs="\n".join([*left, *at_boards])),
                                              Btn.Yes | Btn.No | Btn.Cancel, Btn.Yes)
                if answer == Btn.Cancel:
                    return self._end_output_close()
                if answer == Btn.No:
                    # a script may have switched something on while the question was open: look once more, and ask again
                    # only about what nobody has been asked about yet
                    self._close_left_on |= which
                    for page in (power, boards):
                        page.assess_outputs()
                    return self._wait_for_outputs("Looking once more at what is on before closing.")
                else:
                    power.switch_outputs_off()
                    self._close_outputs = "off"
        if self._close_outputs == "off":
            if power.switching_outputs_off():
                return self._wait_for_outputs("Switching the outputs off. MetriDeck closes once that is confirmed.")
            boards.switch_outputs_off()             # also if a supply could not be switched off: as at a Safe State
            self._close_outputs = "boards"
        if self._close_outputs == "boards":
            if boards.switching_outputs_off():
                return self._wait_for_outputs("Putting the boards at their safe values. MetriDeck closes once that is "
                                              "confirmed.")
            if left := [line for page in (power, boards) for line in page.outputs_left_on(unconfirmed=False)]:
                QMessageBox.warning(self, "Close MetriDeck", OUTPUTS_NOT_OFF.format(outputs="\n".join(left)))
                return self._end_output_close()
            sent, told = power.outputs_to_confirm(), boards.outputs_to_confirm()
            if sent or told:
                question = BOARDS_ONLY_TOLD if told else OUTPUTS_ONLY_SENT_OFF
                if QMessageBox.question(self, "Close MetriDeck", question.format(outputs="\n".join(
                                            [*(f"{line}: OFF was sent" for line in sent), *told] if told else sent)),
                                        Btn.Yes | Btn.Cancel, Btn.Cancel) != Btn.Yes:
                    return self._end_output_close()
                power.confirm_outputs_off()
                boards.confirm_outputs_off()
                self._close_outputs = "confirming"
            else:
                self._close_outputs = "settled"
        if self._close_outputs == "confirming":
            if power.switching_outputs_off():
                return self._wait_for_outputs("Recording that the outputs are off.")
            if sent := power.outputs_to_confirm():
                QMessageBox.warning(self, "Close MetriDeck", OUTPUTS_NOT_OFF.format(outputs="\n".join(sent)))
                return self._end_output_close()
            self._close_outputs = "settled"
        return True

    def _generator_settled(self) -> bool:
        """The same for the generator of the Hantek, which goes on by itself when nobody uses it any more."""
        tab, Btn = self.capture_tab, QMessageBox.StandardButton
        if self._close_generator is None:
            if not tab.generator_may_be_on():
                return True
            is_on = "is on" if not tab.generator_unsure() else "may be on"
            answer = QMessageBox.question(self, "Close MetriDeck", CLOSE_WITH_GENERATOR_ON.format(is_on=is_on),
                                          Btn.Yes | Btn.No | Btn.Cancel, Btn.Yes)
            if answer == Btn.Cancel:
                return self._end_output_close()
            if answer == Btn.No:
                self._close_generator = math.inf            # settled: not asked again while this close goes on
                return True
            tab.switch_generator_off()
            self._close_generator = time.monotonic() + GENERATOR_OFF_S
        if self._close_generator == math.inf:
            return True
        if tab.change_under_way() and time.monotonic() < self._close_generator:
            return self._wait_for_outputs("Switching the generator off. MetriDeck closes once that is confirmed.")
        if tab.change_under_way() or tab.generator_may_be_on():
            QMessageBox.warning(self, "Close MetriDeck", GENERATOR_NOT_OFF)
            return self._end_output_close()
        self._close_generator = math.inf
        return True

    def _wait_for_outputs(self, message: str) -> bool:
        if self._close_said != message:
            self._close_said = message
            self.show_message(message)
        QTimer.singleShot(SWITCHING_OFF_RETRY_MS, self, self._retry_close)    # gone with the window
        return False

    def _end_output_close(self) -> bool:
        """The close is off: supplies, loads and boards may be changed again, and the next close starts afresh."""
        self._close_outputs, self._close_said, self._close_generator = None, "", None
        self._close_left_on = set()
        self._close_answers = None
        self.supplies_page.unfence_outputs()
        self.io_page.unfence_outputs()
        return False

    def _quit_if_last_window(self) -> None:
        app = QApplication.instance()
        if app is not None and app.quitOnLastWindowClosed() and not any(
                w.isVisible() for w in app.topLevelWidgets()):
            app.quit()

    def _retry_close(self) -> None:
        """The timer's turn, while a meter thread has not stopped: close again. `closeEvent` asks every
        meter that has not stopped yet, and drains and closes only once all of them have."""
        self.close()

    @staticmethod
    def _drain(tab) -> bool:
        """Let a tab's background work finish AND deliver its result.

        `waitForDone` blocks the event loop, so the queued slot that shows the result (a failed export
        raises its message box there) would never run: the window would close and the user would never
        learn that the export failed. False: the tab says a job is still on its way, so the window must
        stay alive (hidden) until it reports."""
        draining = tab.shutdown() is not False
        QCoreApplication.sendPostedEvents()
        return draining


def main(argv=None) -> int:
    app = QApplication(list(sys.argv if argv is None else argv))
    app._gc_timer = collect_garbage_on_gui_thread(app)
    from .launch import apply_app_icon
    apply_app_icon(app)
    config = DeskConfig.load()
    win = MainWindow(config)
    win.fit_to_screen()
    win.show()
    return app.exec()


def main_entry() -> None:
    sys.exit(main())
