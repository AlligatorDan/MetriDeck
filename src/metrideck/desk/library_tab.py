"""MetriDeck's Library tab: browse, rename, annotate, open and delete captures; list logs, LCR files and report folders."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QBrush, QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QSizePolicy, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import colours
from ..config import DeskConfig
from ..records.library import (CaptureRecord, LcrBatchRecord, LcrSweepRecord, Library, display_group, group_mark,
                               is_log_group)
from .files import open_path, show_in_folder
from .listing import CaptureLister
from ..quantities import eng, points, short_channel_label
from .swatch import channels_icon

CAPTURE_HEADERS = ("Time", "Name", "Points", "Channels", "Timebase", "Analyses", "Group", "Notes")
NAME_COL, NOTES_COL = 1, 7
GROUP_COL = CAPTURE_HEADERS.index("Group")
CHANNELS_COL = CAPTURE_HEADERS.index("Channels")
LOG_HEADERS = ("Time", "Name", "Rows", "Instruments", "Stopped")
LOG_PATH_COL = 0
LCR_HEADERS = ("Time", "Name", "Kind", "Result", "Notes")
SORT_ROLE = Qt.UserRole + 1
NAME_MAX = 420                              # px: the Name column fits its longest name up to this width
GREY = QBrush(QColor(140, 140, 140))


class _Opened(QObject):
    done = Signal(object, object, object)      # CaptureRecord | None, error text | None, task


class _OpenTask(QRunnable):
    """A capture file from anywhere, read off the GUI thread: it is decompressed in full (64 MB per
    channel at the 8 M depth), which would freeze the window for seconds."""

    def __init__(self, library: Library, path: Path) -> None:
        super().__init__()
        self.library, self.path = library, path
        self.signals = _Opened()

    def run(self) -> None:
        record = error = None
        try:
            record = self.library.open_external(self.path)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        self.signals.done.emit(record, error, self)


class _ImportTask(QRunnable):
    """Import an external oscilloscope capture (.csv, .wfm, .bin) into the Library off the GUI thread."""

    def __init__(self, library: Library, path: Path) -> None:
        super().__init__()
        self.library, self.path = library, path
        self.signals = _Opened()
        self.notes: tuple[str, ...] = ()

    def run(self) -> None:
        from ..importers import import_capture

        record = error = None
        notes: tuple[str, ...] = ()
        try:
            imported = import_capture(self.path)
            notes = imported.notes
            record = self.library.save_capture(
                imported.capture,
                name=self.path.stem,
                notes="",
                settings=imported.settings,
                client="MetriDeck Import",
            )
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        self.notes = notes
        self.signals.done.emit(record, error, self)


_FLUKE_TIMEBASE = re.compile(r"^\s*([0-9.]+)\s*([pnuµm]?)s/div\s*$")
_PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0}


def _timebase(settings: dict) -> float | None:
    """Seconds per division: the Hantek's setting, else a Fluke's "Timebase" text ("500 µs/div"); None if neither."""
    settings = settings or {}
    try:
        return float(settings[":TIMebase:SCALe"])
    except (KeyError, TypeError, ValueError):
        pass
    m = _FLUKE_TIMEBASE.match(str(settings.get("Timebase", "")))
    if m is None:
        return None
    try:
        return float(m.group(1)) * _PREFIX[m.group(2)]
    except ValueError:                               # "1.2.3" is not a number
        return None


def report_time(folder_name: str) -> str:
    """'2026-11-18_0930_name' -> '2026-11-18 09:30' ('' when the name has no such prefix)."""
    try:
        return f"{datetime.strptime(folder_name[:15], '%Y-%m-%d_%H%M'):%Y-%m-%d %H:%M}"
    except ValueError:
        return ""


def report_label(folder_name: str) -> str:
    return folder_name[16:] if report_time(folder_name) else folder_name


def log_time_label(started: object) -> str:
    """A log sidecar's `started` as the Library shows it: '2026-11-18T09:30:15+00:00' ->
    '2026-11-18 09:30:15' ('' when the sidecar does not say)."""
    try:
        return datetime.fromisoformat(str(started)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""


def log_sort_key(started: object) -> float:
    """A log sidecar's `started` as the instant it means, which is what the Library lists logs by.

    A sidecar written today says which offset its wall time had; an older one does not, and a bare face can
    only be this machine's own clock. Text cannot order the two: `2026-11-18T10:00:00+05:00` is five hours
    *before* `2026-11-18T09:00:00-05:00` and sorts after it. A sidecar whose time cannot be read at all sorts
    last rather than taking the listing down with it - and a date this platform cannot place is unreadable
    even when it parses: the clock conversion refuses year 1 and year 9999.

    The fallback is below every instant a real date can be, not zero: a recording from before this machine's
    clock counts from zero has a negative timestamp, and 0.0 would put every unreadable date ahead of it."""
    try:
        when = datetime.fromisoformat(str(started))
        # the conversion is guarded too, not just the parsing: a legacy sidecar can hold a face this
        # computer's clock has no answer for, and one such file must not leave the folder with no logs in it
        return (when if when.tzinfo is not None else when.astimezone()).timestamp()
    except (OSError, OverflowError, TypeError, ValueError):
        return float("-inf")


def log_sidecar(path: Path) -> dict | None:
    """One log's sidecar, read and checked over: None when it is not one the Library can list.

    A sidecar is a log's own account of itself, written by the writer - but a half-written file, one edited
    by hand, or one left by an older program can have any part of it in the wrong shape. Listing that here
    would take every other log in the folder down with it, so the parts this table reads are checked before
    the log is listed. A sidecar that does not add up is left out: its CSV and its journal are still on disk
    for the person to look at, and the Log tab's own listing is not the place to explain why."""
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None                                   # half written, or not a log's sidecar at all
    if not isinstance(data, dict):
        return None
    rows = data.get("rows")
    if not isinstance(data.get("started"), str):
        return None
    if not isinstance(rows, int) or isinstance(rows, bool):
        return None
    for key in ("definition", "instruments"):          # the two parts rendered into cells and tooltips
        if data.get(key) is not None and not isinstance(data[key], dict):
            return None
    if not isinstance((data.get("definition") or {}).get("readings", []), list):
        return None
    for key in ("name", "kind", "stop_reason"):
        if data.get(key) is not None and not isinstance(data[key], str):
            return None
    return data


def log_instruments(instruments: object, readings: list[str]) -> str:
    """Which instruments a log is about, for its Library row: the instruments its sidecar recorded, and
    if it recorded none (a log written from a definition alone), the instruments its readings name."""
    if isinstance(instruments, dict) and instruments:
        return ", ".join(sorted(str(ident) for ident in instruments))
    named = {ref.partition(":")[0] for ref in readings if ":" in ref}
    return ", ".join(sorted(named))


class _Item(QTableWidgetItem):
    """Sorts by its sort key (points as numbers, analyses as counts), not by the text shown."""

    def __lt__(self, other) -> bool:
        a, b = self.data(SORT_ROLE), other.data(SORT_ROLE)
        if a is not None and b is not None:
            return a < b
        return super().__lt__(other)


def _log_csv(group: dict | None) -> str:
    """The log a logged waveform came from, as its capture was saved with it: the CSV's full path, or "" for
    a capture saved before the path was kept. `--out` can put a log anywhere, and two logs that started in
    the same second in two folders share a stem, so the stem alone is neither where the log is nor which
    log it was."""
    if group is None:
        return ""
    path = group.get("log")
    return path if isinstance(path, str) else ""


def _log_folder(group: dict | None, default: Path) -> Path:
    """Where that log's three files are: the folder its own path names, falling back to the folder this desk
    keeps logs in for a capture written before that path was saved."""
    csv = _log_csv(group)
    return Path(csv).parent if csv else Path(default)


def _group_key(rec: CaptureRecord) -> tuple:
    """The default order for a row: a Capture all's members keep each other, at the instant the run started,
    and inside a group they stay in the order of their own captures. A log's members are keyed by that log's
    own file rather than its stem, because two logs that started in the same second in different folders
    share a stem without being one log; a capture saved before the path was kept falls back to the stem, as
    it always did. Every row gets the same shape of key, or the table cannot compare a grouped row with an
    ordinary one."""
    own = rec.created_epoch_seconds
    group = display_group(rec)        # an inferred member sorts with its group, though nothing is stored
    if group is None:
        return (own, "", own)
    try:
        started = datetime.fromisoformat(str(group.get("started"))).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        started = own
    return (started, _log_csv(group) or str(group.get("id") or ""), own)


class FoldersDialog(QDialog):
    """Both folders in one dialog: captures and reports, each with Browse…"""

    def __init__(self, parent, captures: Path, reports: Path) -> None:
        super().__init__(parent)
        self.setWindowTitle("Folders")
        form = QFormLayout(self)
        self.edits = {}
        for key, label, value in (("captures", "Captures folder", captures), ("reports", "Reports folder", reports)):
            e = QLineEdit(str(value))
            b = QPushButton("Browse…")
            b.clicked.connect(lambda _=False, e=e, label=label: self._browse(e, label))
            row = QHBoxLayout()
            row.addWidget(e, 1)
            row.addWidget(b)
            form.addRow(label, row)
            self.edits[key] = e
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self.resize(560, 0)

    def _browse(self, e: QLineEdit, label: str) -> None:
        d = QFileDialog.getExistingDirectory(self, label, e.text())
        if d:
            e.setText(d)

    @staticmethod
    def ask(parent, captures: Path, reports: Path) -> tuple[Path, Path] | None:
        dlg = FoldersDialog(parent, captures, reports)
        if dlg.exec() != QDialog.Accepted:
            return None
        c, r = dlg.edits["captures"].text().strip(), dlg.edits["reports"].text().strip()
        return (Path(c), Path(r)) if c and r else None


class LibraryTab(QWidget):
    message = Signal(str)
    open_requested = Signal(object)         # CaptureRecord to make the current capture (window switches tabs)
    report_requested = Signal(object)       # CaptureRecord to tick in the Report tab (window switches tabs)
    record_updated = Signal(object)         # the fresh record after a rename / notes edit
    record_deleted = Signal(object)
    folders_changed = Signal()

    def __init__(self, library: Library, config: DeskConfig, lister: CaptureLister | None = None) -> None:
        super().__init__()
        self.library, self.config = library, config
        self.lister = lister if lister is not None else CaptureLister(library, self)
        self.lister.listed.connect(self._fill_captures)
        self._filling = False
        self._open_pool = QThreadPool(self)          # one thread: a capture file is read off the GUI thread
        self._open_pool.setMaxThreadCount(1)
        self._open_tasks: set = set()                # kept alive until they report

        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter by name or notes")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.captures_table = QTableWidget(0, len(CAPTURE_HEADERS))
        self.captures_table.setHorizontalHeaderLabels(CAPTURE_HEADERS)
        self.captures_table.horizontalHeaderItem(4).setToolTip(
            "Panel reading for reference. The settings at acquisition may differ.")
        self.captures_table.setIconSize(QSize(48, 10))          # up to four channel swatches, the same width on every row
        self._dark = True                                       # the theme (apply_theme)
        self.captures_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.captures_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.captures_table.setEditTriggers(QAbstractItemView.EditKeyPressed)          # F2 renames
        self.captures_table.setShowGrid(False)
        self.captures_table.setMinimumHeight(100)
        self.captures_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.captures_table.horizontalHeader().setStretchLastSection(True)
        self.captures_table.verticalHeader().hide()
        self.captures_table.setSortingEnabled(True)
        self.captures_table.sortByColumn(0, Qt.DescendingOrder)
        self.captures_table.itemChanged.connect(self._on_item_changed)
        self.captures_table.itemSelectionChanged.connect(self._update_buttons)
        self.captures_table.cellDoubleClicked.connect(lambda _r, _c: self.analyse_selected())
        self.captures_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.captures_table.customContextMenuRequested.connect(self._menu)
        QShortcut(QKeySequence.Delete, self.captures_table, self._on_delete, context=Qt.WidgetShortcut)
        self.reports_table = QTableWidget(0, 2)
        self.reports_table.setHorizontalHeaderLabels(("Time", "Name"))
        self.reports_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.reports_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.reports_table.setShowGrid(False)
        self.reports_table.setMinimumHeight(70)
        self.reports_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.reports_table.horizontalHeader().setStretchLastSection(True)
        self.reports_table.verticalHeader().hide()
        self.reports_table.cellDoubleClicked.connect(self._open_report)
        # Every log in the log folder, whoever wrote it: the Log tab, `metrideck log`, a TrendPlot
        # download. Its sidecar is what says it is a log, and a log that never reached a row is still one.
        self.logs_table = QTableWidget(0, len(LOG_HEADERS))
        self.logs_table.setHorizontalHeaderLabels(LOG_HEADERS)
        self.logs_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.logs_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.logs_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.logs_table.setShowGrid(False)
        self.logs_table.setMinimumHeight(70)
        self.logs_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.logs_table.horizontalHeader().setStretchLastSection(True)
        self.logs_table.verticalHeader().hide()
        self.logs_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.logs_table.customContextMenuRequested.connect(self._log_menu)
        self.logs_table.cellDoubleClicked.connect(lambda _r, _c: self.show_selected_log())

        # OpenLCR sweeps and component batches; hidden as long as there are none
        self.lcr_label = QLabel("LCR sweeps and batches (double-click to show the file in its folder)")
        self.lcr_table = QTableWidget(0, len(LCR_HEADERS))
        self.lcr_table.setHorizontalHeaderLabels(LCR_HEADERS)
        self.lcr_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.lcr_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.lcr_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.lcr_table.setShowGrid(False)
        self.lcr_table.setMinimumHeight(70)
        self.lcr_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.lcr_table.horizontalHeader().setStretchLastSection(True)
        self.lcr_table.verticalHeader().hide()
        self.lcr_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.lcr_table.customContextMenuRequested.connect(self._lcr_menu)
        self.lcr_table.cellDoubleClicked.connect(lambda _r, _c: self.show_selected_lcr())

        self.analyse_button = QPushButton("Analyse")
        self.analyse_button.setToolTip("Open the selected capture in the Analyse tab (double-click)")
        self.report_button = QPushButton("Add to report")
        self.report_button.setToolTip("Tick the selected capture in the Report tab")
        self.show_button = QPushButton("Show in folder")
        self.open_button = QPushButton("Open capture…")
        self.open_button.setToolTip("Open a capture file (.npz, .parquet, .h5) from anywhere (Ctrl+O)")
        self.import_button = QPushButton("Import…")
        self.import_button.setToolTip("Import an oscilloscope capture (.csv, .wfm, .bin) into the Library (Ctrl+I)")
        self.delete_button = QPushButton("Delete")
        self.delete_button.setToolTip("Move the selected capture to the Recycle Bin (Delete)")
        self.folders_button = QPushButton("Folders…")
        self.analyse_button.clicked.connect(self.analyse_selected)
        self.report_button.clicked.connect(self._on_report)
        self.show_button.clicked.connect(self._on_show)
        self.open_button.clicked.connect(self._on_open)
        self.import_button.clicked.connect(self._on_import)
        self.delete_button.clicked.connect(self._on_delete)
        self.folders_button.clicked.connect(self._on_folders)
        self.folders_label = QLabel()
        self.folders_label.setWordWrap(True)
        self.folders_label.setMinimumHeight(20)
        self.folders_label.setStyleSheet(f"color: {colours.muted(self._dark)}; font-size: 8.5pt;")

        buttons = QHBoxLayout()
        for b in (self.analyse_button, self.report_button, self.show_button, self.delete_button):
            buttons.addWidget(b)
        buttons.addStretch(1)
        for b in (self.import_button, self.open_button, self.folders_button):
            buttons.addWidget(b)
        self.empty_label = QLabel("No captures yet. Every capture you take in the Waveforms or Meters tabs is "
                                  "saved here automatically, with its settings, notes and analyses.")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()
        top = QHBoxLayout()
        top.addWidget(QLabel("Captures (double-click to analyse, F2 to rename, right-click for more)"), 1)
        top.addWidget(self.filter_edit)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lay.addLayout(top)
        lay.addWidget(self.empty_label)
        lay.addWidget(self.captures_table, 3)
        lay.addLayout(buttons)
        lay.addWidget(QLabel("Logs (double-click to show the log in its folder)"))
        lay.addWidget(self.logs_table, 2)
        lay.addWidget(self.lcr_label)
        lay.addWidget(self.lcr_table, 2)
        lay.addWidget(QLabel("Reports (double-click to open the folder)"))
        lay.addWidget(self.reports_table, 2)
        lay.addWidget(self.folders_label)
        self._update_buttons()
        self.refresh()

    # ---- listing -------------------------------------------------------------------------------
    def refresh(self) -> None:
        """Reports, logs, LCR files and folders now; the captures when the background listing arrives."""
        self.lister.refresh()
        self._fill_lcr()
        self._fill_reports()
        self._fill_logs()
        self.folders_label.setText(f"Captures: {self.library.dir}    Logs: {self.config.logs_dir}    "
                                   f"Reports: {self.config.reports_dir}")

    def apply_theme(self, dark: bool) -> None:
        """The channel swatches in the theme's trace colours."""
        self._dark = dark
        self.folders_label.setStyleSheet(f"color: {colours.muted(dark)}; font-size: 8.5pt;")
        t = self.captures_table
        for r in range(t.rowCount()):
            it = t.item(r, CHANNELS_COL)
            rec = it.data(Qt.UserRole) if it is not None else None
            if rec is not None and not rec.error:
                it.setIcon(channels_icon(rec.channels, dark))

    def _group_note(self, rec: CaptureRecord) -> str:
        """The tooltip of a Capture all's row: what became of the whole run. Its manifest came with the
        listing (`CaptureLister.group_notes`), so filling a row reads no file."""
        group = display_group(rec)
        if group is None:
            return ""
        if "run" in group:
            return f"Taken in the test run {group.get('id')}: its record is in {group['run']}"
        if is_log_group(group):
            # A waveform a log saved: its own files are the log's three, and there is no run manifest. The
            # log's path came with the capture, so the row says where that log is - a log written with
            # `--out`, or on another machine, is not in the folder this desk happens to use.
            where = _log_folder(group, self.config.logs_dir)
            return (f"Waveform logged with {group.get('id')}: that log's CSV, sidecar and journal are in "
                    f"{where}")
        manifest = self.lister.group_notes.get(str(group.get("id")))
        if manifest is None:
            return f"Capture all {group.get('started', '')} - its outcome was not written"
        captured_map = manifest.get("captured")
        skipped_map = manifest.get("skipped")
        warnings_map = manifest.get("warnings")
        captured = ", ".join(str(k) for k in captured_map) if isinstance(captured_map, dict) else ""
        skipped = ("; ".join(f"{ident}: {why}" for ident, why in skipped_map.items())
                   if isinstance(skipped_map, dict) else "")
        warnings = ("; ".join(f"{ident}: {why}" for ident, why in warnings_map.items())
                    if isinstance(warnings_map, dict) else "")
        note = f"Capture all {manifest.get('started', '')}"
        if captured:
            note += f" - captured {captured}"
        if skipped:
            note += f" - skipped {skipped}"
        if warnings:
            note += f" - warnings {warnings}"
        return note

    def _fill_captures(self, recs: list) -> None:
        keep = self._selected()
        self._filling = True
        t = self.captures_table
        t.setSortingEnabled(False)                  # rows move while sorting is on: fill, then sort
        try:
            t.setRowCount(len(recs))
            for r, rec in enumerate(recs):
                n = sum(isinstance(e, dict) for e in rec.analyses)
                tb = _timebase(rec.settings)
                group = display_group(rec)
                # Time sorts by the group key too: that is what keeps a Capture all's members side by side in
                # the default (newest first) order, with each row still showing its own capture time.
                cells = ((rec.created_label, _group_key(rec)),
                         (rec.name, rec.name.lower()),
                         ("" if rec.error else points(rec.points), rec.points),
                         (", ".join(short_channel_label(c, rec.settings) for c in rec.channels),
                          len(rec.channels)),
                         (eng(tb, "s") + "/div" if tb else "", tb or 0.0),
                         ("" if rec.error else str(n), n),
                         (group_mark(group), _group_key(rec)),
                         ("Settings file damaged" if rec.damaged else rec.notes, rec.notes.lower()))
                for c, (text, key) in enumerate(cells):
                    it = _Item(text)
                    it.setData(SORT_ROLE, key)
                    flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
                    if c in (NAME_COL, NOTES_COL) and not rec.error and not rec.damaged:
                        flags |= Qt.ItemIsEditable
                    it.setFlags(flags)
                    if rec.error:
                        it.setForeground(GREY)
                        it.setToolTip(rec.error)
                    elif rec.damaged:
                        it.setToolTip(rec.damaged)
                    elif c in (NAME_COL, NOTES_COL) and text:
                        it.setToolTip(text)                 # the whole text, even when the column is narrow
                    elif c == GROUP_COL and group is not None:
                        it.setForeground(GREY)
                        it.setToolTip(self._group_note(rec))
                    if c == CHANNELS_COL and not rec.error:
                        it.setIcon(channels_icon(rec.channels, self._dark))
                    it.setData(Qt.UserRole, rec)
                    t.setItem(r, c, it)
            for c in range(NOTES_COL):
                t.resizeColumnToContents(c)
            if t.columnWidth(NAME_COL) > NAME_MAX:          # very long names: capped, the tooltip has the rest
                t.setColumnWidth(NAME_COL, NAME_MAX)
        finally:
            t.setSortingEnabled(True)
            self._filling = False
        if keep is not None:
            row = next((r for r in range(t.rowCount()) if t.item(r, 0).data(Qt.UserRole).npz == keep.npz), -1)
            if row >= 0:
                t.selectRow(row)
        self._apply_filter()
        self.empty_label.setVisible(not recs)
        self._update_buttons()

    def _apply_filter(self, *_a) -> None:
        q = self.filter_edit.text().strip().lower()
        t = self.captures_table
        for r in range(t.rowCount()):
            name, notes = t.item(r, NAME_COL), t.item(r, NOTES_COL)
            hit = not q or q in (name.text() if name else "").lower() or q in (notes.text() if notes else "").lower()
            t.setRowHidden(r, not hit)

    def _fill_reports(self) -> None:
        rd = Path(self.config.reports_dir)
        try:
            folders = sorted((p for p in rd.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        except OSError:
            folders = []
        t = self.reports_table
        t.setRowCount(len(folders))
        for r, p in enumerate(folders):
            for c, text in enumerate((report_time(p.name), report_label(p.name))):
                it = QTableWidgetItem(text)
                it.setData(Qt.UserRole, str(p))
                t.setItem(r, c, it)

    def _fill_logs(self) -> None:
        """Every log in the configured log folder, newest first - written by the Log tab, by
        `metrideck log` or by a TrendPlot download. A log's sidecar is its own account of itself, and
        it is a few hundred bytes, so this reads it here rather than through the capture listing; a log
        that never reached a row is listed too, because the person who stopped it wants to see that it is
        there."""
        found: list[tuple[str, dict, Path]] = []
        try:
            sidecars = list(Path(self.config.logs_dir).glob("*.json"))
        except (OSError, TypeError):                        # a logs folder that cannot be looked in
            sidecars = []
        for sidecar in sidecars:
            data = log_sidecar(sidecar)
            if data is None:
                continue                                    # not a log's sidecar, or not one we can list
            found.append((data["started"], data, sidecar))
        found.sort(key=lambda entry: log_sort_key(entry[0]), reverse=True)
        t = self.logs_table
        t.setRowCount(len(found))
        for r, (_started, data, sidecar) in enumerate(found):
            csv = sidecar.with_suffix(".csv")
            instruments = data.get("instruments")
            readings = (data.get("definition") or {}).get("readings")
            refs = [str(ref) for ref in readings] if isinstance(readings, list) else []
            note = f"{csv.name}\n{data.get('rows', 0)} rows"
            if refs:
                note += f"\n{', '.join(refs)}"
            if data.get("kind"):
                note += f"\n{data['kind']} downloaded from the meter"
            cells = (log_time_label(data.get("started")), str(data.get("name") or sidecar.stem),
                     str(data.get("rows") or 0), log_instruments(instruments, refs),
                     str(data.get("stop_reason") or "running"))
            for c, text in enumerate(cells):
                it = QTableWidgetItem(text)
                it.setData(Qt.UserRole, str(csv))
                if c in (0, 1):
                    it.setToolTip(note)
                if data.get("stop_reason") is None:
                    it.setForeground(GREY)                  # still being written: the Log tab is logging it
                t.setItem(r, c, it)
        for c in range(len(LOG_HEADERS) - 1):
            t.resizeColumnToContents(c)

    def selected_log(self) -> str | None:
        """The CSV of the log the person has selected (None: nothing selected)."""
        sel = self.logs_table.selectedItems()
        if not sel:
            return None
        item = self.logs_table.item(sel[0].row(), LOG_PATH_COL)
        return None if item is None else str(item.data(Qt.UserRole))

    def show_selected_log(self) -> None:
        path = self.selected_log()
        if path is not None:
            self._show_in_folder(path)

    def _show_in_folder(self, path: Path | str) -> None:
        try:
            show_in_folder(path)
        except OSError as e:
            self.message.emit(f"Could not open the folder: {e}")

    # ---- LCR sweeps and batches ----------------------------------------------------------------
    def _fill_lcr(self) -> None:
        """Every saved sweep and batch of an OpenLCR, newest first."""
        found = sorted([*self.library.list_lcr_sweeps(), *self.library.list_lcr_batches()],
                       key=lambda r: (r.created_epoch_seconds, r.path.name), reverse=True)
        t = self.lcr_table
        chosen = self._selected_lcr()
        t.setRowCount(len(found))
        for r, rec in enumerate(found):
            if isinstance(rec, LcrSweepRecord):
                kind, result = "Sweep", f"{rec.points} points, {rec.func}/{rec.sec}"
            else:
                kind, result = "Batch", f"{rec.total} part{'' if rec.total == 1 else 's'}: {rec.pass_count} PASS, {rec.fail_count} FAIL"
                result += f", {rec.open_count} OPEN" if rec.open_count else ""
            for c, text in enumerate((rec.created_label, rec.name, kind, "Damaged" if rec.error else result, rec.notes)):
                it = QTableWidgetItem(text)
                it.setData(Qt.UserRole, rec)
                it.setToolTip(rec.error or (text if c in (NAME_COL, len(LCR_HEADERS) - 1) else rec.path.name))
                if rec.error:
                    it.setForeground(GREY)
                t.setItem(r, c, it)
            if chosen is not None and rec.path == chosen.path:
                t.selectRow(r)
        for c in range(len(LCR_HEADERS) - 1):
            t.resizeColumnToContents(c)
        t.setColumnWidth(NAME_COL, min(t.columnWidth(NAME_COL), NAME_MAX))
        self.lcr_label.setVisible(bool(found))
        t.setVisible(bool(found))

    def _selected_lcr(self) -> LcrSweepRecord | LcrBatchRecord | None:
        sel = self.lcr_table.selectedItems()
        return sel[0].data(Qt.UserRole) if sel else None

    def show_selected_lcr(self) -> None:
        rec = self._selected_lcr()
        if rec is not None:                 # the table of values, which other programs open, if it is there
            self._show_in_folder(rec.csv_path if rec.csv_path.exists() else rec.path)

    def _lcr_menu(self, pos) -> None:
        if self.lcr_table.itemAt(pos) is None:
            return
        m = QMenu(self)
        m.addAction("Show in folder").triggered.connect(self.show_selected_lcr)
        m.exec(self.lcr_table.viewport().mapToGlobal(pos))

    def _log_menu(self, pos) -> None:
        if self.logs_table.itemAt(pos) is None:
            return
        m = QMenu(self)
        action = m.addAction("Show in folder")
        action.triggered.connect(self.show_selected_log)
        m.exec(self.logs_table.viewport().mapToGlobal(pos))

    def on_capture_saved(self, _rec=None) -> None:
        self.refresh()

    def on_lcr_saved(self, _rec=None) -> None:
        self._fill_lcr()

    def showEvent(self, event) -> None:
        self.refresh()
        super().showEvent(event)

    def activated(self) -> None:
        self.refresh()

    def _selected(self) -> CaptureRecord | None:
        sel = self.captures_table.selectedItems()
        if not sel:
            return None
        return self.captures_table.item(sel[0].row(), 0).data(Qt.UserRole)

    def _update_buttons(self) -> None:
        rec = self._selected()
        self.delete_button.setEnabled(rec is not None)
        usable = rec is not None and not rec.error
        for b in (self.analyse_button, self.report_button):
            b.setEnabled(usable)
        self.show_button.setEnabled(rec is not None)

    # ---- actions on the selected capture -------------------------------------------------------
    def analyse_selected(self) -> None:
        rec = self._selected()
        if rec is not None and not rec.error:
            self.open_requested.emit(rec)

    def _on_report(self) -> None:
        rec = self._selected()
        if rec is not None and not rec.error:
            self.report_requested.emit(rec)

    def _on_show(self) -> None:
        rec = self._selected()
        if rec is not None:
            self._show_in_folder(rec.npz)

    def _rename(self) -> None:
        sel = self.captures_table.selectedItems()
        if sel:
            self.captures_table.editItem(self.captures_table.item(sel[0].row(), NAME_COL))

    def _menu(self, pos) -> None:
        if self.captures_table.itemAt(pos) is None:
            return
        m = QMenu(self)
        for text, fn, ok in (("Analyse", self.analyse_selected, self.analyse_button.isEnabled()),
                             ("Add to report", self._on_report, self.report_button.isEnabled()),
                             ("Show in folder", self._on_show, True),
                             ("Rename (F2)", self._rename, self.analyse_button.isEnabled()),
                             ("Delete…", self._on_delete, True)):
            a = m.addAction(text)
            a.setEnabled(ok)
            a.triggered.connect(fn)
        m.exec(self.captures_table.viewport().mapToGlobal(pos))
    # ---- edits ---------------------------------------------------------------------------------
    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() not in (NAME_COL, NOTES_COL):
            return
        rec: CaptureRecord = item.data(Qt.UserRole)
        is_name = item.column() == NAME_COL
        try:
            if is_name:
                fresh = self.library.rename(rec, item.text().strip() or rec.npz.stem)
            else:
                fresh = self.library.set_notes(rec, item.text())
        except (OSError, ValueError) as e:
            self.message.emit(f"Could not save: {e}")
            self._set_text(item, rec.name if is_name else rec.notes)
            return
        text = fresh.name if is_name else fresh.notes
        self._filling = True
        try:
            for c in range(self.captures_table.columnCount()):
                self.captures_table.item(item.row(), c).setData(Qt.UserRole, fresh)
            item.setText(text)
            item.setData(SORT_ROLE, text.lower())
            item.setToolTip(text)
        finally:
            self._filling = False
        self.record_updated.emit(fresh)

    def _set_text(self, item, text: str) -> None:
        self._filling = True
        try:
            item.setText(text)
        finally:
            self._filling = False

    # ---- buttons -------------------------------------------------------------------------------
    def _on_open(self) -> None:
        path, _f = QFileDialog.getOpenFileName(
            self,
            "Open capture",
            str(self.library.dir),
            "Captures (*.npz *.parquet *.pq *.h5 *.hdf5);;All files (*)",
        )
        if not path:
            return
        # the file is decompressed in full: not on the GUI thread (it would freeze the window)
        self.open_button.setEnabled(False)
        task = _OpenTask(self.library, Path(path))
        self._open_tasks.add(task)
        task.signals.done.connect(self._on_open_done, Qt.QueuedConnection)
        self._open_pool.start(task)

    @Slot(object, object, object)
    def _on_open_done(self, record, error, task) -> None:
        self._open_tasks.discard(task)
        self.open_button.setEnabled(True)
        if error is not None:
            self.message.emit(f"Could not open the capture: {error}")
            return
        self.open_requested.emit(record)

    def _on_import(self) -> None:
        if not self.import_button.isEnabled():
            return
        path, _f = QFileDialog.getOpenFileName(
            self,
            "Import oscilloscope capture",
            str(self.library.dir),
            "Oscilloscope Captures (*.csv *.wfm *.bin *.trc);;CSV (*.csv);;Tektronix WFM (*.wfm);;Rigol, Siglent, LeCroy Binary (*.bin *.trc);;All files (*)",
        )
        if not path:
            return
        self.import_path(Path(path))

    def import_path(self, path: Path) -> None:
        """Import `path` into the Library off the GUI thread and open it for analysis."""
        self.import_button.setEnabled(False)
        task = _ImportTask(self.library, Path(path))
        self._open_tasks.add(task)
        task.signals.done.connect(self._on_import_done, Qt.QueuedConnection)
        self._open_pool.start(task)

    @Slot(object, object, object)
    def _on_import_done(self, record, error, task) -> None:
        self._open_tasks.discard(task)
        self.import_button.setEnabled(True)
        if error is not None:
            self.message.emit(f"Could not import capture: {error}")
            return
        self.refresh()
        said = f"Imported {record.name} ({record.storage_format})"
        self.message.emit("; ".join((said, *task.notes)))
        self.open_requested.emit(record)

    def shutdown(self) -> None:
        """Let an open in flight finish (the window calls this when it closes)."""
        self._open_pool.waitForDone(30_000)

    def _on_delete(self) -> None:
        rec = self._selected()
        if rec is None:
            return
        Btn = QMessageBox.StandardButton
        answer = QMessageBox.question(self, "Delete capture",
                                      f"Move '{rec.name}' to the Recycle Bin?", Btn.Yes | Btn.No, Btn.No)
        if answer != Btn.Yes:
            return
        try:
            self.library.delete(rec)
        except OSError as e:
            self.message.emit(f"Could not delete: {e}")
            return
        self.refresh()
        self.record_deleted.emit(rec)

    def _on_folders(self) -> None:
        got = FoldersDialog.ask(self, Path(self.config.captures_dir), Path(self.config.reports_dir))
        if got is None:
            return
        caps, reps = got
        self.config.captures_dir, self.config.reports_dir = caps, reps
        self.library.dir = caps             # one Library instance is shared by every tab: repoint it
        try:
            self.config.save()
        except OSError as e:
            self.message.emit(f"Could not save settings: {e}")
        self.refresh()
        self.folders_changed.emit()
    def _open_report(self, row: int, _col: int) -> None:
        it = self.reports_table.item(row, 0)
        if it is None:
            return
        try:
            open_path(it.data(Qt.UserRole))
        except OSError as e:
            QMessageBox.warning(self, "Reports", f"Could not open {it.data(Qt.UserRole)}: {e}")
