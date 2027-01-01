"""MetriDeck's Report tab: pick captures and sections, export an Excel report folder."""
from __future__ import annotations

import html
import os
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QUrl, Signal
from PySide6.QtWidgets import (QCheckBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget)

from .capture_tab import capture_style
from ..config import DeskConfig
from ..records.find import logs_of, report_name
from ..records.library import LcrBatchRecord, LcrSweepRecord, Library, display_group, group_mark, safe_name
from .listing import CaptureLister
from ..records.math_channels import available_math_ids
from ..quantities import points, short_channel_label
from ..records.report import SECTIONS, export_report, selection


class _Done(QObject):
    done = Signal(object, object, object)               # folder | None, error text | None, task


class _Task(QRunnable):
    """`export_report` off the GUI thread (deep captures take seconds)."""

    def __init__(self, records, name: str, sections: dict, reports_dir: Path, *,
                 lcr_sweeps: list | None = None, lcr_batches: list | None = None,
                 log_csvs: list[Path] | None = None) -> None:
        super().__init__()
        self.args = (records, name, sections, reports_dir, list(lcr_sweeps or ()),
                     list(lcr_batches or ()), list(log_csvs or ()))
        self.signals = _Done()

    def run(self) -> None:
        records, name, sections, reports_dir, lcr_sweeps, lcr_batches, log_csvs = self.args
        folder = error = None
        try:
            kwargs: dict = {}
            if lcr_sweeps:
                kwargs["lcr_sweeps"] = lcr_sweeps
            if lcr_batches:
                kwargs["lcr_batches"] = lcr_batches
            if log_csvs:
                kwargs["log_csvs"] = log_csvs
            folder = export_report(records, name=name, sections=sections, reports_dir=reports_dir, **kwargs)
        except OSError as e:                            # PermissionError included: the message has the path
            error = str(e)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        self.signals.done.emit(folder, error, self)


class ReportTab(QWidget):
    def __init__(self, library: Library, config: DeskConfig, current_record,
                 lister: CaptureLister | None = None) -> None:
        super().__init__()
        self.library, self.config, self._current = library, config, current_record
        self.lister = lister if lister is not None else CaptureLister(library, self)
        self.lister.listed.connect(self._fill)
        self._precheck: set = set()                     # npz paths to tick when the next listing arrives
        self._pool = QThreadPool(self)                  # one thread: exports finish in order
        self._pool.setMaxThreadCount(1)
        self._tasks: set = set()                        # kept alive until they report
        self._export_waits = False                      # Ctrl+E while the list is read: export when it is there
        self._prechecked: Path | None = None            # the current capture last ticked on a show
        self._folder: Path | None = None
        self._xlsx: Path | None = None
        self._exported_name = ""

        self.capture_list = QListWidget()
        self.capture_list.itemChanged.connect(self._update_buttons)
        self.capture_list.currentItemChanged.connect(self._update_buttons)
        self.lcr_box = QGroupBox("OpenLCR sweeps & component batches")
        self.lcr_list = QListWidget()
        self.lcr_list.setMaximumHeight(130)
        self.lcr_list.itemChanged.connect(self._update_buttons)
        lcr_lay = QVBoxLayout(self.lcr_box)
        lcr_lay.setContentsMargins(6, 6, 6, 6)
        lcr_lay.addWidget(self.lcr_list)
        self.lcr_box.hide()
        self.all_button = QPushButton("Select all")
        self.none_button = QPushButton("Select none")
        self.group_button = QPushButton("Add whole group")
        self.group_button.setToolTip("Tick this capture and every other one taken in the same Capture all")
        self.all_button.clicked.connect(lambda: self._tick_all(True))
        self.none_button.clicked.connect(lambda: self._tick_all(False))
        self.group_button.clicked.connect(self._add_whole_group)
        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        self._name_auto = True                          # the name follows the ticked captures until edited
        self.section_boxes: dict[str, QCheckBox] = {}
        sel = selection(config.report_sections)
        sections = QGroupBox("Include")
        sl = QVBoxLayout(sections)
        for key, (label, _default) in SECTIONS.items():
            box = QCheckBox(label)
            box.setChecked(sel[key])
            box.toggled.connect(self._save_sections)
            box.toggled.connect(self._update_buttons)
            sl.addWidget(box)
            self.section_boxes[key] = box
        sl.addStretch(1)
        self.name_edit = QLineEdit("report")
        self.name_edit.textChanged.connect(self._name_edited)     # my own changes are signal-blocked
        self.name_edit.textChanged.connect(self._update_buttons)
        self.export_button = QPushButton("Export")
        self.export_button.setStyleSheet(capture_style(True))
        self.export_button.setToolTip("Write the report folder (Ctrl+E)")
        self.export_button.clicked.connect(self._on_export)
        self.open_button = QPushButton("Open in Excel")
        self.folder_button = QPushButton("Show folder")
        self.open_button.clicked.connect(lambda: self._start_file(self._xlsx))
        self.folder_button.clicked.connect(lambda: self._start_file(self._folder))
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)                    # indeterminate
        self.progress.hide()
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.RichText)
        self.status_label.setOpenExternalLinks(True)

        self.empty_label = QLabel("No captures yet. Captures you take in the Waveforms or Meters tabs are listed "
                                  "here; tick the ones to put in the report.")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()
        left = QVBoxLayout()
        left.addWidget(QLabel("Captures (newest first) – tick the ones to include"))
        left.addWidget(self.empty_label)
        left.addWidget(self.capture_list, 1)
        left.addWidget(self.lcr_box)
        sel = QHBoxLayout()
        sel.addWidget(self.all_button)
        sel.addWidget(self.none_button)
        sel.addWidget(self.group_button)
        sel.addStretch(1)
        left.addLayout(sel)
        left.addWidget(self.summary_label)
        right = QVBoxLayout()
        right.addWidget(sections)
        right.addWidget(QLabel("Report name"))
        right.addWidget(self.name_edit)
        buttons = QHBoxLayout()
        for b in (self.export_button, self.open_button, self.folder_button):
            buttons.addWidget(b)
        right.addLayout(buttons)
        right.addWidget(self.progress)
        right.addWidget(self.status_label)
        right.addStretch(1)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(10)
        lay.addLayout(left, 3)
        lay.addLayout(right, 2)
        self._set_files(None)
        self._update_buttons()
        self.refresh()

    def apply_theme(self, dark: bool) -> None:
        self.export_button.setStyleSheet(capture_style(dark))

    # ---- captures ------------------------------------------------------------------------------
    def refresh(self, precheck=None) -> None:
        """Rebuild the checklist from the library (newest first, listed in the background), keeping the ticks."""
        if precheck is not None:
            self._precheck.add(precheck.npz)
        self.lister.refresh()

    def _fill(self, recs: list) -> None:
        keep = {r.npz for r in self._checked()} | self._precheck
        self._precheck = set()
        self.capture_list.blockSignals(True)
        self.capture_list.clear()
        for rec in recs:
            n = sum(isinstance(e, dict) for e in rec.analyses)
            group = display_group(rec)
            ch_names = [short_channel_label(c, rec.settings) for c in rec.channels] + available_math_ids(
                rec.math, rec.channels)
            item = QListWidgetItem(f"{rec.created_label}  {rec.name}  ({points(rec.points)} points, "
                                   f"{', '.join(ch_names)}, "
                                   f"{n} {'analysis' if n == 1 else 'analyses'})"
                                   + (f"  ({group_mark(group)})" if group else "")
                                   + ("  [Settings file damaged]" if rec.damaged else ""))
            item.setData(Qt.UserRole, rec)
            item.setToolTip(rec.damaged)
            if rec.error:
                item.setFlags(Qt.NoItemFlags)
                item.setToolTip(rec.error)
                item.setCheckState(Qt.Unchecked)
            else:
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if rec.npz in keep else Qt.Unchecked)
            self.capture_list.addItem(item)
        self.capture_list.blockSignals(False)
        self._fill_lcr()
        self.empty_label.setVisible(not recs and self.lcr_list.count() == 0)
        self._update_buttons()
        if self._export_waits:                          # Ctrl+E was pressed while this list was read
            self._export_waits = False
            self.status_label.setText("")
            self.export()

    def _fill_lcr(self) -> None:
        """Populate the OpenLCR sweeps & component batches checklist, keeping checked selections."""
        keep = {rec.path for rec in self._checked_lcr()}
        sweeps = self.library.list_lcr_sweeps() if hasattr(self.library, "list_lcr_sweeps") else []
        batches = self.library.list_lcr_batches() if hasattr(self.library, "list_lcr_batches") else []
        combined = sorted([*sweeps, *batches], key=lambda r: (r.created_epoch_seconds, r.path.name), reverse=True)
        self.lcr_list.blockSignals(True)
        self.lcr_list.clear()
        for rec in combined:
            if rec.error:
                label = f"{rec.created_label}  [Damaged] {rec.name}  ({rec.error})"
            elif isinstance(rec, LcrSweepRecord):
                label = (f"{rec.created_label}  [Sweep] {rec.name}  "
                         f"({rec.points} pts, {rec.func}/{rec.sec})")
            else:
                label = (f"{rec.created_label}  [Batch] {rec.name}  "
                         f"({rec.total} parts: {rec.pass_count} PASS / {rec.fail_count} FAIL)")
            if isinstance(rec.group, dict) and rec.group.get("id"):
                label += f"  ({group_mark(rec.group)})"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, rec)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if rec.path in keep else Qt.Unchecked)
            self.lcr_list.addItem(item)
        self.lcr_list.blockSignals(False)
        self.lcr_box.setVisible(bool(combined))

    def _checked_lcr(self) -> list[LcrSweepRecord | LcrBatchRecord]:
        items = (self.lcr_list.item(i) for i in range(self.lcr_list.count()))
        return [it.data(Qt.UserRole) for it in items if it.checkState() == Qt.Checked]

    def on_capture_saved(self, _rec) -> None:
        self.refresh()

    def on_lcr_saved(self, _rec=None) -> None:
        self._fill_lcr()
        self.empty_label.setVisible(self.capture_list.count() == 0 and self.lcr_list.count() == 0)
        self._update_buttons()

    def showEvent(self, event) -> None:
        self.activated()
        super().showEvent(event)

    def activated(self) -> None:
        """The tab came to the front (the window also calls this: Qt doesn't always send showEvent on a switch)."""
        cur = self._current()                           # tick a new current capture once, not on every show
        new = cur is not None and cur.npz != self._prechecked
        if new:
            self._prechecked = cur.npz
        self.refresh(cur if new else None)

    def _checked(self) -> list:
        items = (self.capture_list.item(i) for i in range(self.capture_list.count()))
        return [it.data(Qt.UserRole) for it in items if it.checkState() == Qt.Checked]

    def add_group(self, record) -> None:
        """Tick this capture and every other one taken in the same Capture all: one instrument's record is
        not the run the user was looking at. A capture of its own is its whole group, so it is simply ticked."""
        group = getattr(record, "group", None)
        ident = None if group is None else str(group.get("id"))
        self.capture_list.blockSignals(True)
        try:
            for row in range(self.capture_list.count()):
                it = self.capture_list.item(row)
                if not (it.flags() & Qt.ItemIsUserCheckable):
                    continue
                rec = it.data(Qt.UserRole)
                rec_group = getattr(rec, "group", None)
                same = rec.npz == record.npz if ident is None else (
                    rec_group is not None and str(rec_group.get("id")) == ident)
                if same:
                    it.setCheckState(Qt.Checked)
        finally:
            self.capture_list.blockSignals(False)
        if ident is not None:
            self.lcr_list.blockSignals(True)
            try:
                for row in range(self.lcr_list.count()):
                    it = self.lcr_list.item(row)
                    rec = it.data(Qt.UserRole)
                    rec_group = getattr(rec, "group", None)
                    if isinstance(rec_group, dict) and str(rec_group.get("id")) == ident:
                        it.setCheckState(Qt.Checked)
            finally:
                self.lcr_list.blockSignals(False)
        self._update_buttons()

    def _add_whole_group(self) -> None:
        item = self.capture_list.currentItem()
        if item is not None:
            self.add_group(item.data(Qt.UserRole))

    # ---- sections / buttons --------------------------------------------------------------------
    def _save_sections(self, *_a) -> None:
        self.config.report_sections = {k: b.isChecked() for k, b in self.section_boxes.items()}
        try:
            self.config.save()
        except OSError:
            pass

    def _update_buttons(self, *_a) -> None:
        checked = self._checked()
        checked_lcr = self._checked_lcr()
        any_selected = bool(checked or checked_lcr)
        ok = not self._tasks and any_selected and bool(self.name_edit.text().strip())
        self.export_button.setEnabled(ok)
        current = self.capture_list.currentItem()
        record = None if current is None else current.data(Qt.UserRole)
        self.group_button.setEnabled(record is not None and record.error is None
                                     and getattr(record, "group", None) is not None)
        self._summarise(checked, checked_lcr)
        if self._name_auto and any_selected:            # the newest ticked item's name
            pool = [*checked, *checked_lcr]
            self.name_edit.blockSignals(True)
            self.name_edit.setText(report_name(pool))
            self.name_edit.blockSignals(False)
            self.export_button.setEnabled(not self._tasks)

    def _name_edited(self, _text: str) -> None:
        self._name_auto = False

    def _summarise(self, checked: list, checked_lcr: list | None = None) -> None:
        lcr_items = list(checked_lcr or ())
        if not checked and not lcr_items:
            self.summary_label.setText("Tick the captures to put in the report.")
            return
        sec = {k: b.isChecked() for k, b in self.section_boxes.items()}
        n_an = sum(sum(isinstance(e, dict) for e in r.analyses) for r in checked) if sec.get("analyses") else 0
        charts = 0
        for r in checked:
            n_traces = len(r.channels) + len(available_math_ids(r.math, r.channels))
            if sec.get("waveform_chart"):
                charts += n_traces
            if sec.get("waveform_overlay") and n_traces > 1:
                charts += 1
            for e in r.analyses if sec.get("analyses") else []:
                if isinstance(e, dict) and ((e.get("tool") == "spectrum" and sec.get("spectrum_chart")) or
                                            ((e.get("params") or {}).get("kind") == "histogram"
                                             and sec.get("histogram_chart"))):
                    charts += 1
        sweeps = [item for item in lcr_items if isinstance(item, LcrSweepRecord)]
        batches = [item for item in lcr_items if isinstance(item, LcrBatchRecord)]
        charts += len(sweeps)
        logs = logs_of(checked)

        def n(k, one, many):
            return f"{k} {one if k == 1 else many}"

        if not lcr_items and not logs:
            self.summary_label.setText(f"Will include {n(len(checked), 'capture', 'captures')}, "
                                       f"{n(n_an, 'analysis', 'analyses')} and {n(charts, 'chart', 'charts')}.")
            return
        parts = []
        if checked:
            parts.append(n(len(checked), "capture", "captures"))
        if sweeps:
            parts.append(n(len(sweeps), "LCR sweep", "LCR sweeps"))
        if batches:
            parts.append(n(len(batches), "LCR batch", "LCR batches"))
        if logs:
            parts.append(n(len(logs), "correlated log", "correlated logs"))
        if n_an:
            parts.append(n(n_an, "analysis", "analyses"))
        parts.append(n(charts, "chart", "charts"))
        self.summary_label.setText("Will include " + ", ".join(parts[:-1]) + f" and {parts[-1]}.")

    def _tick_all(self, on: bool) -> None:
        self.capture_list.blockSignals(True)
        for i in range(self.capture_list.count()):
            it = self.capture_list.item(i)
            if it.flags() & Qt.ItemIsUserCheckable:
                it.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.capture_list.blockSignals(False)
        self.lcr_list.blockSignals(True)
        for i in range(self.lcr_list.count()):
            it = self.lcr_list.item(i)
            if it.flags() & Qt.ItemIsUserCheckable:
                it.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.lcr_list.blockSignals(False)
        self._update_buttons()

    def include(self, record) -> None:
        """Tick `record` (from the Library's Add to report)."""
        self.refresh(record)

    def export(self) -> None:
        """Export, if possible (Ctrl+E). While the list is being read this waits for it, so the report holds
        what the list then shows as ticked: coming from another tab, a new capture is about to be ticked."""
        if self.lister.busy():
            self._export_waits = True
            self.status_label.setText("Reading the captures before the export…")
        elif self.export_button.isEnabled():
            self._on_export()

    def _set_files(self, folder: Path | None, name: str = "") -> None:
        self._folder = folder
        self._xlsx = folder / f"{safe_name(name)}.xlsx" if folder else None
        self.open_button.setEnabled(folder is not None)
        self.folder_button.setEnabled(folder is not None)

    def _start_file(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            os.startfile(str(path))                     # Windows only
        except (OSError, AttributeError) as e:
            QMessageBox.warning(self, "Report", f"Could not open {path}: {e}")

    # ---- export --------------------------------------------------------------------------------
    def _on_export(self) -> None:
        records = self._checked()
        checked_lcr = self._checked_lcr()
        name = self.name_edit.text().strip()
        if self._tasks or not (records or checked_lcr) or not name:
            return
        sweeps = [item for item in checked_lcr if isinstance(item, LcrSweepRecord)]
        batches = [item for item in checked_lcr if isinstance(item, LcrBatchRecord)]
        logs = logs_of(records)
        self._set_files(None)
        self._exported_name = name
        task = _Task(records, name, {k: b.isChecked() for k, b in self.section_boxes.items()},
                     self.config.reports_dir, lcr_sweeps=sweeps, lcr_batches=batches, log_csvs=logs)
        self._tasks.add(task)
        task.signals.done.connect(self._on_done)
        self.progress.show()
        self.status_label.setText("Exporting…")
        self._update_buttons()
        self._pool.start(task)

    def _on_done(self, folder, error, task) -> None:
        self._tasks.discard(task)
        self.progress.hide()
        if error is not None:
            self.status_label.setText("")
            QMessageBox.warning(self, "Report", error)
        else:
            url = QUrl.fromLocalFile(str(folder)).toString()
            self.status_label.setText(f'Report saved to <a href="{url}">{html.escape(str(folder))}</a>')
            self._set_files(Path(folder), self._exported_name)
        self._update_buttons()

    def shutdown(self) -> None:
        """Let an export in flight finish (the window calls this when it closes)."""
        self._pool.waitForDone(120_000)
