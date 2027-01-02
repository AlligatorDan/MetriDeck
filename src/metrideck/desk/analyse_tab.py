"""MetriDeck's Analyse tab: pick a capture and channel, run one analysis tool, browse the results."""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QStandardItemModel
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QPushButton, QSpinBox, QSplitter, QStackedWidget,
                               QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from dataclasses import replace

from ..analysis import WINDOWS
import copy

from .. import colours
from ..records import analyses, math_channels as mc
from .. import quantities as qty
from .capture_tab import capture_style
from ..records.library import CaptureRecord, Library, MathChangedError, reload, reload_verified, sidecar_absent, sidecar_current
from .listing import CaptureLister
from .math_keeper import ask_remove, confirm_removal, stored_count
from .plot import NO_LIMIT, WaveformView, trace_colours
from .swatch import channel_icon, swatch_icon

MIN_SAMPLES = 10
SIDECAR_UNVERIFIED = "couldn't read - retrying"


def _is_math_id(ch: object) -> bool:
    return isinstance(ch, str) and ch in mc.MATH_IDS


# event kind -> [(param name, label, unit, required)]; empty optional fields are left out of the call
EVENT_FIELDS = {
    "pulses": [("width_lt", "Narrower than", "s", False), ("width_gt", "Wider than", "s", False),
               ("level", "Level", "V", False)],
    "gaps": [("longer_than", "Longer than", "s", True), ("level", "Level", "V", False)],
    "runts": [("low", "Low threshold", "V", True), ("high", "High threshold", "V", True)],
    "outside": [("lo", "Below", "V", True), ("hi", "Above", "V", True)],
    "period_outliers": [("tol", "Tolerance (fraction)", "", False), ("expected", "Expected period", "s", False)],
}
POLARITY_KINDS = ("pulses", "runts")
SPECTRUM_UNITS = ("dBV", "V", "Vrms")
TAB_TOOLS = ("measurements", "stats", "events", "spectrum")     # tool tab order: the most used first
NO_CAPTURES = "No captures yet. Press Capture in the Waveforms or Meters tab (or open an .npz from the Library)."
# events: what the width and value columns mean for each kind
_EVENT_COLUMNS = {"pulses": ("Width", "Level"), "gaps": ("Length", "Level"), "runts": ("Width", "Peak"),
                  "outside": ("Width", "Peak"), "period_outliers": ("Period", "Level")}


def _clock(when: datetime) -> str:
    """HH:MM:SS: a naive (legacy) time as it was saved, an aware one in local time."""
    if when.tzinfo is not None:
        try:
            when = when.astimezone()
        except (OSError, OverflowError, ValueError):
            pass      # Windows cannot convert some old dates to local time: show the clock time they carry
    return when.strftime("%H:%M:%S")


def _latest_label(rec: CaptureRecord | None) -> str:
    """The picker's first row: the newest saved capture, named with its client and save time."""
    if rec is None:
        return "Latest saved capture"
    when = _clock(rec.created)
    who = f"{rec.client}, {when}" if rec.client else when
    return f"Latest saved capture – {rec.name} ({who})"


def _bare_record(rec: CaptureRecord) -> CaptureRecord:
    """A record whose sidecar is confirmed absent: the capture is the bare .npz, with no math and no
    analyses. A record that still carries metadata - math, analyses or a sidecar stamp, read before
    the sidecar was deleted - is re-read from the .npz alone, so Analyse shows and selects what the
    disk holds, never the stale record's (final review round 2, R-A8); a record already bare is
    returned as it is."""
    if rec.math or rec.analyses or rec._sidecar_version is not None:
        return reload(rec)
    return rec


class _FreqAxis(pg.AxisItem):
    """A log frequency axis labelled '1 kHz', '10 kHz', ... instead of 10^n."""

    def tickStrings(self, values, scale, spacing):
        if not self.logMode:
            return super().tickStrings(values, scale, spacing)
        return [qty.eng(10 ** v, "Hz") for v in values]


class _Done(QObject):
    done = Signal(str, object, object, object)          # kind, value, error text | None, task


class _Task(QRunnable):
    """`fn()` off the GUI thread (loading and analysing a deep capture take seconds)."""

    def __init__(self, kind: str, fn, rec, gen: int) -> None:
        super().__init__()
        self.kind, self.fn, self.rec, self.gen = kind, fn, rec, gen
        self.signals = _Done()

    def run(self) -> None:
        value = error = None
        try:
            value = self.fn()
        except Exception as e:  # noqa: BLE001
            error = str(e) or type(e).__name__
        self.signals.done.emit(self.kind, value, error, self)


class AnalyseTab(QWidget):
    message = Signal(str)
    record_updated = Signal(object)                     # the fresh CaptureRecord after a sidecar write
    analysed = Signal(object)                           # AnalysisResult

    def __init__(self, library: Library, current_record, lister: CaptureLister | None = None) -> None:
        super().__init__()
        self.library, self._current = library, current_record
        self._pinned = False          # the person picked a Library record: a new save does not move the picker
        self._opened: CaptureRecord | None = None   # a record opened from outside the Library listing (its own row)
        self._want: str | None = None               # the .npz the next rebuild must select (set by show_record)
        self.lister = lister if lister is not None else CaptureLister(library, self)
        self.lister.listed.connect(self._rebuild)
        self._pool = QThreadPool(self)                  # one thread: loads and runs finish in order
        self._pool.setMaxThreadCount(1)
        self._tasks: set = set()                        # kept alive until they report
        self._cap = None
        self._math_gen = 0                              # bumped when the shown math definitions change
        self._edit_anchor: tuple | None = None          # (npz, _gen, _math_gen) when the math editor opened
        self._math_last: list[dict] = []                # the shown capture's math, as last saved
        self.confirm = lambda text: ask_remove(self, text)   # overridable: the removal question
        self._gen = 0                                   # bumped on every picker change
        self._srate = None                              # sample rate of the shown result's channel
        self._rec: CaptureRecord | None = None
        self._record_verified = False
        self.last_result: analyses.AnalysisResult | None = None
        self._events: list = []
        self._aux_channel = 1                           # the channel of the spectrum/histogram shown

        self.capture_combo = QComboBox()
        self.capture_combo.setModel(QStandardItemModel(self.capture_combo))
        self.channel_combo = QComboBox()
        self.run_button = QPushButton("Run")
        self.run_button.setEnabled(False)
        self.message_label = QLabel()
        self._dark = True                       # the theme (apply_theme)
        self.message_label.setStyleSheet(colours.style("red", self._dark))
        self.message_label.setWordWrap(True)
        self.message_label.hide()

        self.tool_tabs = QTabWidget()                   # one page per TAB_TOOLS entry, same order
        self.fields: dict[str, dict[str, QLineEdit]] = {}
        measurements = QLabel("Frequency, period, peak-to-peak, minimum, maximum, mean, RMS, duty cycle and "
                              "rise time of the channel, from the captured samples.")
        measurements.setWordWrap(True)
        measurements.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        measurements.setContentsMargins(8, 10, 8, 8)
        pages = {"measurements": (measurements, "Measurements"), "stats": (self._stats_page(), "Statistics"),
                 "events": (self._events_page(), "Find events"), "spectrum": (self._spectrum_page(), "Spectrum")}
        for tool in TAB_TOOLS:
            self.tool_tabs.addTab(*pages[tool])
        self.hint_label = QLabel(NO_CAPTURES)
        self.hint_label.setWordWrap(True)
        self.hint_label.hide()
        self.envelope_note = QLabel("This record holds min/max pairs, so the numbers here are computed on "
                                    "the envelope midpoint; the plot shows the band around it.")
        self.envelope_note.setWordWrap(True)
        self.envelope_note.hide()
        self.stored_list = QListWidget()
        self.stored_list.setToolTip("Analyses stored with this capture. Reports re-run each of them.")
        self.remove_button = QPushButton("Remove from capture")
        self.remove_button.setToolTip("Remove the selected stored analysis (it will no longer be in reports)")
        self.remove_button.setEnabled(False)
        self.stored_list.currentRowChanged.connect(lambda r: self.remove_button.setEnabled(r >= 0))
        self.remove_button.clicked.connect(self._on_remove)

        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.cellClicked.connect(self._on_cell)
        self.table.currentCellChanged.connect(lambda row, col, _old_row, _old_col: self._on_cell(row, col))
        self.table.setToolTip("Select an event to center the waveform on it.")
        self.view = WaveformView()
        self.aux_plot = pg.PlotWidget(axisItems={"bottom": _FreqAxis("bottom")})
        for name in ("left", "bottom"):
            self.aux_plot.getAxis(name).enableAutoSIPrefix(False)
        self.aux_plot.hide()
        self.view.set_empty_text("Pick a capture above to see it here.")
        self._results: dict[tuple[object, int | None, str], analyses.AnalysisResult] = {}  # last result per (npz, ch, tool)

        form = QFormLayout()
        form.addRow("Capture", self.capture_combo)
        form.addRow("Channel", self.channel_combo)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.addWidget(self.hint_label)
        ll.addWidget(self.envelope_note)
        ll.addLayout(form)
        ll.addWidget(self.tool_tabs)
        ll.addWidget(self.run_button)
        ll.addWidget(self.message_label)
        stored = QWidget()
        sl = QVBoxLayout(stored)
        sl.setContentsMargins(0, 0, 0, 0)
        self.stored_title = QLabel("Stored with this capture (these go into reports)")
        sl.addWidget(self.stored_title)
        sl.addWidget(self.stored_list, 1)
        sl.addWidget(self.remove_button)
        self.results_split = QSplitter(Qt.Vertical)      # drag to give the results or the stored list room
        self.results_split.addWidget(self.table)
        self.results_split.addWidget(stored)
        self.results_split.setStretchFactor(0, 3)
        self.results_split.setStretchFactor(1, 1)
        self.results_split.setSizes([360, 110])
        ll.addWidget(self.results_split, 1)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.plot_split = QSplitter(Qt.Vertical)         # the spectrum / histogram height can be dragged
        self.plot_split.addWidget(self.view)
        self.plot_split.addWidget(self.aux_plot)
        self.plot_split.setSizes([480, 240])
        rl.addWidget(self.plot_split, 1)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([420, 780])
        QHBoxLayout(self).addWidget(split)

        self.run_button.clicked.connect(self._on_run)
        self.view.math_changed.connect(self._on_math_changed)
        self.view.math_bar.edit_started.connect(self._on_edit_started)
        self.view.math_bar.edit_rejected.connect(self._on_edit_rejected)
        self.capture_combo.currentIndexChanged.connect(self._on_pick)
        self.capture_combo.activated.connect(self._on_activated)
        self.channel_combo.currentIndexChanged.connect(self._on_channel)
        self.tool_tabs.currentChanged.connect(self._on_tool)
        self.apply_theme(True)
        self.refresh()

    # ---- tool panels ---------------------------------------------------------------------------
    def _events_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        form = QFormLayout()
        self.kind_combo = QComboBox()
        for kind in analyses.EVENT_KINDS:
            self.kind_combo.addItem(qty.KIND_LABELS.get(kind, kind), kind)
        form.addRow("Kind", self.kind_combo)
        self.polarity_combo = QComboBox()
        self.polarity_combo.addItems(("positive", "negative"))
        form.addRow("Polarity", self.polarity_combo)
        lay.addLayout(form)
        self.kind_stack = QStackedWidget()
        self.field_caps: dict[tuple[str, str], QLabel] = {}     # the field captions, to follow the trace's unit
        for kind in analyses.EVENT_KINDS:
            w, f = QWidget(), QFormLayout()
            w.setLayout(f)
            self.fields[kind] = {}
            for name, label, unit, required in EVENT_FIELDS[kind]:
                e = QLineEdit()
                e.setPlaceholderText((unit or "number") + ("" if required else " (optional)"))
                cap = QLabel(label + (" *" if required else ""))
                f.addRow(cap, e)
                self.fields[kind][name] = e
                self.field_caps[(kind, name)] = cap
            self.kind_stack.addWidget(w)
        lay.addWidget(self.kind_stack)
        self.kind_combo.currentIndexChanged.connect(self._on_kind)
        self._on_kind()
        return page

    def _on_kind(self, *_a) -> None:
        kind = self.kind_combo.currentData()
        self.kind_stack.setCurrentIndex(self.kind_combo.currentIndex())
        enabled = kind in POLARITY_KINDS
        self.polarity_combo.setEnabled(enabled)
        if enabled:
            options = ("positive", "negative", "either") if kind == "pulses" else ("positive", "negative")
            cur = self.polarity_combo.currentText()
            if [self.polarity_combo.itemText(i) for i in range(self.polarity_combo.count())] != list(options):
                self.polarity_combo.clear()
                self.polarity_combo.addItems(options)
                self.polarity_combo.setCurrentText(cur if cur in options else options[0])

    def _stats_page(self) -> QWidget:
        page = QWidget()
        form = self.stats_form = QFormLayout(page)
        self.stat_kind_combo = QComboBox()
        for kind in analyses.STAT_KINDS:
            self.stat_kind_combo.addItem(qty.KIND_LABELS.get(kind, kind), kind)
        self.stat_polarity_combo = QComboBox()
        self.stat_polarity_combo.addItems(("positive", "negative"))
        form.addRow("Kind", self.stat_kind_combo)
        form.addRow("Polarity (widths)", self.stat_polarity_combo)
        self.level_edit, self.bins_edit = QLineEdit(), QLineEdit()
        self.level_edit.setPlaceholderText("V (optional)")
        self.bins_edit.setPlaceholderText("count (optional)")
        self.level_cap = QLabel("Level")
        form.addRow(self.level_cap, self.level_edit)
        form.addRow("Bins", self.bins_edit)
        self.stat_kind_combo.currentIndexChanged.connect(self._on_stat_kind)
        self._on_stat_kind()
        return page

    def _on_stat_kind(self, *_a) -> None:
        kind = self.stat_kind_combo.currentData()
        self.stats_form.setRowVisible(self.bins_edit, kind == "histogram")
        self.stats_form.setRowVisible(self.level_edit, kind != "histogram")
        self.stats_form.setRowVisible(self.stat_polarity_combo, kind == "widths")

    def _spectrum_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        self.window_combo = QComboBox()
        self.window_combo.addItems(WINDOWS)
        self.window_combo.setCurrentText(analyses.DEFAULT_SPECTRUM["window"])
        self.unit_combo = QComboBox()
        self.unit_combo.addItems(SPECTRUM_UNITS)
        self.peaks_spin, self.harmonics_spin = QSpinBox(), QSpinBox()
        self.peaks_spin.setRange(1, 50)
        self.peaks_spin.setValue(analyses.DEFAULT_SPECTRUM["peaks"])
        self.harmonics_spin.setRange(1, 50)
        self.harmonics_spin.setValue(analyses.DEFAULT_SPECTRUM["harmonics"])
        for label, w in (("Window", self.window_combo), ("Unit", self.unit_combo), ("Peaks", self.peaks_spin),
                         ("Harmonics above the fundamental", self.harmonics_spin)):
            form.addRow(label, w)
        help_label = QLabel("THD uses the strongest spectral peak as the fundamental. "
                            "Harmonics above Nyquist are excluded.")
        help_label.setWordWrap(True)
        form.addRow(help_label)
        return page

    def _params(self, tool: str) -> dict:
        """The parameters for `tool`; ValueError (with a readable message) on a bad number."""
        if tool == "events":
            kind = self.kind_combo.currentData()
            p: dict = {"kind": kind}
            if kind in POLARITY_KINDS:
                p["polarity"] = self.polarity_combo.currentText()
            for name, label, field_unit, required in EVENT_FIELDS[kind]:
                text = self.fields[kind][name].text().strip()
                if text:
                    try:
                        p[name] = qty.parse_typed(text, self._field_unit(field_unit))
                    except ValueError as e:
                        raise ValueError(f"{label}: {e}") from e
                elif required:
                    raise ValueError(f"{label}: a value is required")
            return p
        if tool == "stats":
            kind = self.stat_kind_combo.currentData()
            p = {"kind": kind}
            if kind == "widths":
                p["polarity"] = self.stat_polarity_combo.currentText()
            try:
                if kind != "histogram" and self.level_edit.text().strip():
                    p["level"] = qty.parse_typed(self.level_edit.text(), self._unit())
                if kind == "histogram" and self.bins_edit.text().strip():
                    p["bins"] = int(self.bins_edit.text().strip())
            except ValueError as e:
                raise ValueError(f"Level/Bins: {e}") from e
            return p
        if tool == "spectrum":
            return {"window": self.window_combo.currentText(), "unit": self.unit_combo.currentText(),
                    "peaks": self.peaks_spin.value(), "harmonics": self.harmonics_spin.value()}
        return {}

    # ---- the unit of the channel being analysed -----------------------------------------------------
    def _unit(self, ch=None) -> str:
        """What this channel is measured in: 'V' on the scope, 'A' or '°C' on a meter."""
        if ch is None:
            ch = self.channel_combo.currentData()
        if _is_math_id(ch):
            tr = self.view.math_traces().get(ch)
            return tr.unit if tr is not None else "V"
        if self._cap is None or not isinstance(ch, int) or isinstance(ch, bool) or ch not in self._cap.traces:
            return "V"
        return self._cap.traces[ch].unit

    def _trace_for(self, ch: int | str):
        """The trace of an input channel (int) or of an available math channel ("M1")."""
        if _is_math_id(ch):
            return self.view.math_traces()[ch]
        return self._cap.channel(int(ch))

    def _icon(self, ch):
        if _is_math_id(ch):
            return swatch_icon([colours.math_colour(ch, self._dark)])
        return channel_icon(ch, self._dark)

    def _math_name(self, mid: str, defs: list[dict]) -> str | None:
        """'CH1 − CH2': the name of `mid` among `defs` (None: not defined)."""
        for d in mc.parse_defs(list(defs)):
            if d.id == mid:
                return mc.display_name(d, self.view._name_of)
        return None

    def _fill_channels(self, keep=None) -> None:
        """The picker: the capture's inputs, then each available math channel; `keep` stays picked if listed."""
        rec = self._rec
        combo = self.channel_combo
        combo.blockSignals(True)
        combo.clear()
        if rec is not None:
            for ch in rec.channels:
                name = qty.short_channel_label(ch, rec.settings)
                combo.addItem(self._icon(ch), name, ch)
                if name != f"CH{ch}":
                    combo.setItemData(combo.count() - 1, f"Channel {ch} of this capture", Qt.ToolTipRole)
            for mid in self.view.math_traces():
                name = self._math_name(mid, self.view.math())
                combo.addItem(self._icon(mid), f"{mid}  {name}" if name else mid, mid)
                combo.setItemData(combo.count() - 1, f"Math channel {mid} of this capture", Qt.ToolTipRole)
        i = combo.findData(keep) if keep is not None else -1
        combo.setCurrentIndex(i if i >= 0 else (0 if combo.count() else -1))
        combo.blockSignals(False)

    def _field_unit(self, field_unit: str) -> str:
        """A field's unit: the ones written for volts mean whatever the channel is measured in."""
        return self._unit() if field_unit == "V" else field_unit

    def _apply_units(self) -> None:
        """Put the channel's unit on the fields, and grey out the tools that only work on volts."""
        u = self._unit()
        for kind, specs in EVENT_FIELDS.items():
            for name, label, field_unit, required in specs:
                shown = u if field_unit == "V" else field_unit
                self.field_caps[(kind, name)].setText(label + (f" ({u})" if shown != "V" and field_unit == "V" and u
                                                               else "") + (" *" if required else ""))
                self.fields[kind][name].setPlaceholderText((shown or "number")
                                                           + ("" if required else " (optional)"))
        self.level_cap.setText("Level" if u in ("V", "") else f"Level ({u})")
        self.level_edit.setPlaceholderText("V (optional)" if u == "V" else (f"{u} (optional)" if u else "number (optional)"))
        self._update_spectrum_tab()

    def _update_spectrum_tab(self) -> None:
        """A spectrum is dBV, Vrms or V: no use for a channel that is not in volts."""
        u = self._unit()
        index = TAB_TOOLS.index("spectrum")
        bar = self.tool_tabs.tabBar()
        bar.setTabEnabled(index, u == "V")
        what = "dimensionless" if not u else f"in {u}"
        bar.setTabToolTip(index, "" if u == "V" else f"A spectrum (dBV, Vrms or V) is only for voltage traces "
                                                     f"(this input is {what})")

    # ---- picker --------------------------------------------------------------------------------
    def refresh(self) -> None:
        """Rebuild the picker now (with the last listing) and again when a fresh background listing arrives."""
        self._rebuild(self.lister.records or [], retry_latest=True)
        self.lister.refresh()

    def _rebuild(self, recs: list, *, retry_latest: bool = False) -> None:
        """The picker: the latest saved capture, an opened record from outside the Library (if any), then the
        library newest first, keeping the selection."""
        shown = self._rec.npz if self._rec else None
        keep = self._want if self._want is not None else shown
        self._want = None
        combo, model = self.capture_combo, self.capture_combo.model()
        combo.blockSignals(True)
        combo.clear()
        cur = self._current()
        if cur is not None and not cur.error:
            listed = next((r for r in recs if r.npz == cur.npz), None)
            # Use the listing's read result for both rows. Only a new read can replace an
            # unverified listing, even if the cached record still matches the file stamp.
            if not sidecar_current(cur) or (retry_latest and listed is not None and not sidecar_current(listed)):
                cur = reload_verified(cur) or listed or cur
            else:
                cur = listed or cur
        entries = [(_latest_label(cur), cur)]
        opened = self._opened
        if opened is not None and not opened.npz.exists():
            self._opened = opened = None     # deleted: its Opened row goes with it
        if opened is not None and all(r.npz != opened.npz for r in recs):
            if not opened.error and not sidecar_current(opened):
                self._opened = opened = reload_verified(opened) or opened
            entries.append((f"Opened – {opened.name}", opened))
        n_header = len(entries)
        entries += [(f"{r.name}  ({r.created_label})", r) for r in recs]
        # a run on the capture shown may be writing its sidecar right now: that it cannot be read then says nothing
        # against it, and the next listing comes when the run is through
        running = any(t.kind == "run" and t.rec is not None and t.rec.npz == shown for t in self._tasks)
        for i, (text, rec) in enumerate(entries):
            # A record whose sidecar is confirmed absent (no sidecar file, the .npz readable) is
            # usable like a verified one (final review I1, R-A4); only an unreadable sidecar
            # disables the row. Absence is checked now, on the file system. A stale record whose
            # sidecar is gone is shown as the bare .npz read, never with metadata the disk no
            # longer holds (final review round 2, R-A8).
            if rec is not None and not rec.error and not sidecar_current(rec):
                if running and rec.npz == shown:
                    rec = reload_verified(rec) or self._rec
                elif sidecar_absent(rec):
                    rec = _bare_record(rec)
                elif i >= n_header and rec._sidecar_version is not None:
                    # A verified listing record whose sidecar has since advanced on disk (e.g. a
                    # concurrent analysis save): re-read it once instead of marking it unverified.
                    rec = reload_verified(rec) or replace(rec, error=SIDECAR_UNVERIFIED)
                else:
                    rec = replace(rec, error=SIDECAR_UNVERIFIED)
            combo.addItem(text, rec)
            model.item(i).setEnabled(rec is not None and not rec.error)
            if rec is not None and rec.error:
                combo.setItemData(i, rec.error, Qt.ToolTipRole)

        def usable(i: int) -> bool:
            return model.item(i).isEnabled() and combo.itemData(i).npz == keep

        # a pinned pick is a Library row, even when row 0 is the same capture
        pick = next((i for i in (range(1, len(entries)) if self._pinned else range(len(entries))) if usable(i)), -1)
        if pick < 0:
            self._pinned = False          # the picked record is gone or unusable: follow saves again
            pick = next((i for i in range(combo.count()) if model.item(i).isEnabled()), -1)
        combo.setCurrentIndex(pick)
        combo.blockSignals(False)
        self.hint_label.setVisible(pick < 0)
        rec = combo.currentData() if pick >= 0 else None
        if rec is None or rec.npz != shown:
            self._select(rec)
        elif not self._record_verified or rec.math != self._math_last or rec.analyses != self._rec.analyses:
            self._apply_verified_record(rec)

    def on_capture_saved(self, _rec) -> None:
        self.refresh()
        if not self._pinned:
            self._select_latest()

    def show_latest(self, _rec) -> None:
        """Show the first entry and follow new saves again (drops a Library pick and an opened record's row)."""
        self._pinned = False
        self._opened = None
        self.on_capture_saved(_rec)

    def show_record(self, rec: CaptureRecord) -> None:
        """A record opened from the Library or from outside it: shown and pinned, as a pick in the picker is, so
        a later save does not move the picker off it. The Library's own row is selected; a record the Library
        does not list gets a row of its own, right after the latest saved capture."""
        listed = any(r.npz == rec.npz for r in (self.lister.records or []))
        self._opened = None if listed else rec
        self._pinned = True
        self._want = rec.npz
        self.refresh()

    def _select_latest(self) -> None:
        if self.capture_combo.model().item(0).isEnabled():
            self.capture_combo.setCurrentIndex(0)

    def _on_pick(self, i: int) -> None:
        combo = self.capture_combo
        if i < 0:
            self._select(None)
            return
        rec = combo.itemData(i) if combo.model().item(i).isEnabled() else None
        # A record with no sidecar (confirmed absent, R-A4) is selected as it is: there is nothing
        # to verify against, and its writes compare-and-swap from here. A stale record whose
        # sidecar is gone is selected as the bare .npz read instead (final review round 2, R-A8).
        if rec is not None and not sidecar_current(rec):
            rec = _bare_record(rec) if sidecar_absent(rec) else reload_verified(rec)
        if rec is None:
            combo.setCurrentIndex(-1)
            return
        self._select(rec)

    def _set_record_verified(self, verified: bool) -> None:
        self._record_verified = verified
        self.view.set_math_editable(verified)

    def _on_activated(self, i: int) -> None:
        """Only a person's click pins: a Library row stays put when a capture is saved; row 0 follows saves."""
        self._pinned = i > 0

    def _select(self, rec: CaptureRecord | None) -> None:
        self._gen += 1
        self._rec, self._cap, self._srate = rec, None, None
        self.view.clear()
        self.view.set_info()
        self._math_last = copy.deepcopy(list(rec.math)) if rec is not None else []
        self.view.set_math(self._math_last)          # this capture's own math: never the device's setup
        self._fill_channels()
        self.envelope_note.hide()
        self._clear_results()
        if rec is not None:
            self._start("load", rec.load_capture)
        self._apply_units()
        self._fill_stored()
        self._update_run()
        self._set_record_verified(rec is not None)

    def _on_channel(self, _i: int) -> None:
        self.view.set_emphasis(self.channel_combo.currentData())
        self._apply_units()
        if self._cap is not None:
            self.view.reset_view()                  # a zoom on the other channel's event no longer applies
        self._on_tool()

    def _on_tool(self, *_a) -> None:
        """Show this tool's last result for this capture and channel, or nothing (never another tool's)."""
        self._clear_results()
        if self._cap is None:
            return
        key = (self._rec.npz if self._rec else None, self.channel_combo.currentData(),
               TAB_TOOLS[self.tool_tabs.currentIndex()])
        res = self._results.get(key)
        if res is not None:
            self.last_result = res
            if res.error:
                self._show_error(res.error)
            else:
                self._show_result(res)

    def run(self) -> None:
        """Run the current tool (Ctrl+R)."""
        if self.run_button.isEnabled():
            self._on_run()

    def select_tool(self, tool: str) -> None:
        """Show the page of `tool` (one of analyses.TOOLS)."""
        self.tool_tabs.setCurrentIndex(TAB_TOOLS.index(tool))

    # ---- analyses stored with the capture --------------------------------------------------------
    def _fill_stored(self) -> None:
        self.stored_list.clear()
        settings = self._rec.settings if self._rec is not None else None
        for e in (self._rec.analyses if self._rec is not None else []):
            if not isinstance(e, dict):
                continue
            raw_ch = e.get("channel")
            ch = qty.normalize_channel(raw_ch)
            is_int_ch = ch is not None
            label = qty.short_channel_label(ch, settings) if is_int_ch else None
            if _is_math_id(raw_ch):
                name = self._math_name(raw_ch, self._rec.math) or (
                    self._math_name(raw_ch, [e["math"]]) if isinstance(e.get("math"), dict) else None)
                label = f"{raw_ch} ({name})" if name else raw_ch
            tool = e.get("tool")
            tool_name = tool if isinstance(tool, str) else str(tool or "unknown")
            params = e.get("params") if isinstance(e.get("params"), dict) else None
            item = QListWidgetItem(qty.describe(tool_name, params, ch if is_int_ch else raw_ch, label=label))
            detail = qty.describe_params(params, self._unit(ch if is_int_ch else raw_ch))
            if detail:
                item.setText(f"{item.text()} ({detail})")
            item.setData(Qt.UserRole, e)
            item.setIcon(self._icon(raw_ch) if _is_math_id(raw_ch) else channel_icon(ch if is_int_ch else None, self._dark))
            self.stored_list.addItem(item)
        self.remove_button.setEnabled(False)

    def _on_remove(self) -> None:
        item = self.stored_list.currentItem()
        if item is None or self._rec is None:
            return
        try:
            fresh = self.library.remove_analysis(self._rec, item.data(Qt.UserRole))
        except Exception as e:  # noqa: BLE001
            self._show_error(f"Could not remove the analysis: {e}")
            return
        self._rec = fresh
        self._fill_stored()
        self.record_updated.emit(fresh)

    # ---- background work -------------------------------------------------------------------------
    def _start(self, kind: str, fn, *, tool=None, channel=None) -> None:
        task = _Task(kind, fn, self._rec, self._gen)
        task.math_gen = self._math_gen
        task.tool, task.channel = tool, channel
        self._tasks.add(task)
        task.signals.done.connect(self._on_done)
        self._update_run()
        self._pool.start(task)

    def _update_run(self) -> None:
        self.run_button.setEnabled(not self._tasks and self._cap is not None)

    def _on_done(self, kind: str, value, error, task) -> None:
        self._tasks.discard(task)
        shown = task.gen == self._gen                   # else the user has moved on to another capture
        if kind == "run":
            self._on_result(task, value, error, shown)
        elif shown:
            if error is not None:
                self._show_error(f"Could not load the capture: {error}")
            else:
                self._cap = value
                rec = task.rec
                self.view.set_capture_info(rec.name if rec else None, value, rec.settings if rec else None)
                self.view.show_capture(value)
                self._fill_channels(self.channel_combo.currentData())     # the math channels exist now
                self.view.set_emphasis(self.channel_combo.currentData())
                self.envelope_note.setVisible(any(t.envelope is not None for t in value.traces.values()))
                self._apply_units()
                self._fill_stored()
                self._on_tool()
        self._update_run()

    def shutdown(self) -> None:
        """Let a load or run in flight finish (the window calls this when it closes)."""
        self._pool.waitForDone(60_000)

    # ---- run -------------------------------------------------------------------------------------
    def _on_run(self) -> None:
        if self._cap is None or self._tasks:
            return
        tool = TAB_TOOLS[self.tool_tabs.currentIndex()]
        ch = self.channel_combo.currentData()
        if ch is None:
            self._show_error("This capture has no channels")
            return
        if tool == "spectrum" and self._unit(ch) != "V":
            u = self._unit(ch)
            what = "dimensionless" if not u else f"in {u}"
            self._show_error(f"A spectrum (dBV, Vrms or V) is only for voltage traces "
                             f"(this input is {what}).")
            return
        try:
            params = self._params(tool)
        except ValueError as e:
            self._show_error(str(e))
            return
        self._clear_results()
        try:
            trace = self._trace_for(ch)
        except KeyError:
            self._show_error(f"{ch} is not available in this capture")
            return
        rec, library = self._rec, self.library
        math_def = math_inputs = None
        if _is_math_id(ch):
            defs = self.view.math()
            math_def = next((d for d in defs if isinstance(d, dict) and d.get("id") == ch), None)
            math_inputs = analyses.math_inputs_for(ch, defs)

        def run():
            result = analyses.run(trace, tool, params)
            if math_def is not None:
                analyses.name_math(result, ch)
            if result.error:                # nothing useful to put in a report: not recorded
                return result, trace.srate, None, None
            entry = analyses.entry(result, channel=ch if math_def is not None else None,
                                   math=math_def, math_inputs=math_inputs)
            valid = ((lambda r: analyses.math_entry_current(entry, r.math)) if math_def is not None else None)
            try:        # recorded here, off the GUI thread: a run that ends while the window closes still counts
                fresh, error = (library.add_analysis(rec, entry, still_valid=valid) if valid is not None
                              else library.add_analysis(rec, entry)), None
            except Exception as e:  # noqa: BLE001
                fresh, error = None, str(e) or type(e).__name__
            return result, trace.srate, fresh, error
        self._start("run", run, tool=tool, channel=ch)

    def _on_result(self, task, value, error, shown: bool) -> None:
        same_view = (shown and self._cap is not None
                     and task.channel == self.channel_combo.currentData()
                     and task.tool == TAB_TOOLS[self.tool_tabs.currentIndex()])
        stale = task.math_gen != self._math_gen         # the math was edited while it ran
        if stale and _is_math_id(task.channel):
            if (value is not None and value[2] is not None and self._rec is not None
                    and self._rec.npz == value[2].npz):
                self._refresh_after_run()              # the run's record predates the edit
            return                                      # a result (or failure) of the old definition: dropped
        if error is not None:                           # a bad parameter: nothing ran
            if same_view:
                self._show_error(error)
            return
        result, srate, fresh, record_error = value      # always saved to the record it was run on
        if stale:
            if fresh is not None and self._rec is not None and self._rec.npz == fresh.npz:
                self._refresh_after_run()
            fresh = None
        if fresh is not None:
            if self._rec is not None and self._rec.npz == fresh.npz:
                self._rec = fresh
                self._fill_stored()
            self.record_updated.emit(fresh)
        elif record_error is not None:
            self.message.emit(f"Could not record the analysis in the library: {record_error}")
        if not shown:
            return
        key = (task.rec.npz if task.rec else None, result.channel, result.tool)
        self._results[key] = result
        if same_view:
            self.last_result, self._srate = result, srate
            if result.error:
                self._show_error(result.error)
            else:
                self._show_result(result)
        else:
            self._on_tool()
        self.analysed.emit(result)

    def _refresh_after_run(self) -> None:
        fresh = reload_verified(self._rec)
        if fresh is not None:
            self._apply_verified_record(fresh)
            self.record_updated.emit(fresh)
        else:
            self._set_record_verified(False)

    # ---- results ---------------------------------------------------------------------------------
    def _clear_table(self) -> None:
        self.table.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)

    def _clear_results(self, keep: bool = False) -> None:
        """`keep`: only what is on screen goes, not the result it belongs to."""
        self.message_label.hide()
        self._clear_table()
        self.aux_plot.clear()
        self._limit_aux_x(None)
        self.aux_plot.hide()
        self._events = []
        if not keep:
            self.last_result, self._srate = None, None

    def _limit_aux_x(self, span: tuple[float, float] | None) -> None:
        """Keep the spectrum's zoom and pan within its frequencies and show them all (None: no limits)."""
        vb = self.aux_plot.getPlotItem().vb
        if span is None or not span[1] > span[0]:
            vb.setLimits(xMin=-NO_LIMIT, xMax=NO_LIMIT, maxXRange=None)
            return
        lo, hi = span
        vb.setLimits(xMin=lo, xMax=hi, maxXRange=hi - lo)
        self.aux_plot.setXRange(lo, hi, padding=0)

    def _show_error(self, text: str) -> None:
        self._clear_results(keep=True)                  # the plot and the events of the run before go too
        self.message_label.setText(text)
        self.message_label.show()

    def _fill(self, headers, rows) -> None:
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                self.table.setItem(r, c, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()

    def _show_result(self, res) -> None:
        self._aux_channel = res.channel
        self.message_label.setText(res.warning or "")
        self.message_label.setVisible(bool(res.warning))
        unit = self._unit(res.channel)
        if res.events is not None:
            self._events = res.events
            width_name, value_name = _EVENT_COLUMNS.get(res.params.get("kind"), ("Width", "Value"))
            self._fill(["#", "Time", width_name, value_name],
                       [(str(i), qty.eng(e.time, "s"), qty.eng(e.width, "s"), qty.eng(e.value, unit))
                        for i, e in enumerate(res.events, 1)])
            return
        colour = self._colour(res.channel)
        if res.spectrum is not None:
            sp = res.spectrum
            self._fill(list(qty.SPECTRUM_HEADERS), qty.spectrum_rows(res.summary, sp.unit))
            self.aux_plot.setLogMode(x=True, y=False)
            self.aux_plot.setLabel("bottom", "Frequency")
            self.aux_plot.setLabel("left", f"Level ({sp.unit})")
            self.aux_plot.plot(sp.freq[1:], sp.amplitude[1:], pen=pg.mkPen(colour, width=1))
            if len(sp.freq) > 2 and sp.freq[1] > 0:     # the axis is log10(Hz): the lowest bin to the highest
                self._limit_aux_x((math.log10(sp.freq[1]), math.log10(sp.freq[-1])))
            self.aux_plot.show()
            return
        self._fill(["Quantity", "Value"],
                   [(qty.label(k), qty.fmt_result(res.tool, res.params, k, v, res.summary, trace_unit=unit))
                    for k, v in res.summary.items()])
        if res.histogram is not None:
            edges, counts = res.histogram
            self.aux_plot.setLogMode(x=False, y=False)
            self._limit_aux_x(None)
            self.aux_plot.setLabel("bottom", "Voltage (V)" if unit == "V" else qty.axis_title(unit))
            self.aux_plot.setLabel("left", "Samples")
            self.aux_plot.addItem(pg.BarGraphItem(x=(edges[:-1] + edges[1:]) / 2, height=counts,
                                                  width=float(np.min(np.diff(edges))) * 0.9, brush=colour))
            self.aux_plot.show()

    def _on_cell(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._events):
            self._zoom_event(self._events[row])

    def _zoom_event(self, ev) -> None:
        t0, t1 = ev.time - 2 * ev.width, ev.time + 3 * ev.width
        srate = self._srate                             # the analysed channel's, fixed when the run started
        if srate is None and self._cap is not None and self.channel_combo.currentData() is not None:
            srate = self._trace_for(self.channel_combo.currentData()).srate
        if srate and t1 - t0 < MIN_SAMPLES / srate:
            t0, t1 = ev.time - MIN_SAMPLES / srate / 2, ev.time + MIN_SAMPLES / srate / 2
        self.view.zoom_to(t0, t1)
        self.view.set_cursors(ev.time, ev.time + ev.width)      # A and B on the event's edges

    def _colour(self, ch) -> str:
        return colours.math_colour(ch, self._dark) if _is_math_id(ch) else self._colours.get(ch, "#888888")

    def _on_edit_started(self) -> None:
        self._edit_anchor = (self._rec.npz if self._rec else None, self._gen, self._math_gen)

    def _on_edit_rejected(self) -> None:
        self._edit_anchor = None

    def on_record_changed(self, rec: CaptureRecord) -> None:
        """A page rewrote `rec`'s math: keep Analyse in sync when it shows that capture."""
        opened = self._opened is not None and self._opened.npz == rec.npz
        shown = self._rec is not None and self._rec.npz == rec.npz
        if not (opened or shown):
            return
        verified = rec if not rec.error and sidecar_current(rec) else reload_verified(rec)
        if verified is not None:
            self._apply_verified_record(verified)
        elif shown:
            self._set_record_verified(False)

    def _apply_verified_record(self, rec: CaptureRecord) -> None:
        if self._opened is not None and self._opened.npz == rec.npz:
            self._opened = rec
        if self._rec is None or self._rec.npz != rec.npz:
            return
        self._rec = rec
        if rec.math != self._math_last:
            self._math_last = copy.deepcopy(list(rec.math))
            self.view.set_math(self._math_last)
            self._math_gen += 1
            self._results = {k: v for k, v in self._results.items() if not (k[0] == rec.npz and _is_math_id(k[1]))}
            self._fill_channels(self.channel_combo.currentData())
            self.view.set_emphasis(self.channel_combo.currentData())
            self._apply_units()
        self._set_record_verified(True)
        self._fill_stored()
        self._on_tool()

    # ---- editing this capture's math -------------------------------------------------------------
    def _on_math_changed(self, new: list) -> None:
        """An edit in the math bar: saved with this capture only (never the device's setup), with its stored
        analyses re-run. A removal that would drop stored analyses is confirmed first; No puts the old math back."""
        anchor = self._edit_anchor
        self._edit_anchor = None
        new, old = copy.deepcopy(list(new)), self._math_last
        rec, cap = self._rec, self._cap
        if anchor is not None and (rec.npz if rec else None, self._gen, self._math_gen) != anchor:
            self.view.set_math(old)
            self._show_error("The capture changed while the math editor was open; nothing was changed.")
            return
        if not self._record_verified or rec is None or cap is None:
            self.view.set_math(old)
            return
        snap = (rec.npz, self._gen, self._math_gen)
        if not confirm_removal(old, new, lambda mid: stored_count(rec, mid), self.confirm):
            if (self._rec.npz if self._rec else None, self._gen, self._math_gen) == snap:
                self.view.set_math(old)            # does not emit: nothing is written
            # the shown capture changed while the question was open: the No belongs to the capture it
            # was asked for; the view now shows another capture's math and is left as it is
            return
        if not self._record_verified or (self._rec.npz if self._rec else None, self._gen, self._math_gen) != snap:
            self.view.set_math(self._math_last)
            self._show_error("The capture changed while the math editor was open; nothing was changed.")
            return
        try:
            name_of = lambda ch: qty.short_channel_label(ch, rec.settings)
            fresh = self.library.set_math(rec, new,
                                          refresh=lambda es: analyses.refresh_math_entries(es, new, cap,
                                                                                           name_of=name_of),
                                          expected_math=old)   # edited from this list, or nothing is written
        except MathChangedError as e:
            # The disk's math changed after this edit was made (a pending save's report, a page
            # edit, another program): nothing was written. Show what the capture holds now - from
            # a verified read only - and say the edit was not saved: never silently, never
            # auto-merged, never empty math as if it came from disk (math F1, reviews C1/I1).
            verified = reload_verified(rec)
            if verified is not None:
                self._apply_verified_record(verified)
                self._show_error(f"Math not saved to {rec.name}: {e}. The math on disk is shown.")
            else:
                # Nothing verified to show: the unsaved edit is not shown as if it landed, and the
                # view stays read-only until a re-read succeeds (review New-A).
                self.view.set_math(old)
                self._set_record_verified(False)
                self._show_error(f"Math not saved to {rec.name}: {e}. Couldn't re-read the capture; try again.")
            return
        except Exception as e:  # noqa: BLE001
            self.view.set_math(old)
            self._show_error(f"Math not saved to {rec.name}: {e}")
            return
        self._apply_verified_record(fresh)
        self.record_updated.emit(fresh)

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self.view.apply_theme(dark)
        self.run_button.setStyleSheet(capture_style(dark))
        self.message_label.setStyleSheet(colours.style("red", dark))
        for i in range(self.channel_combo.count()):
            self.channel_combo.setItemIcon(i, self._icon(self.channel_combo.itemData(i)))
        for i in range(self.stored_list.count()):
            item = self.stored_list.item(i)
            item.setIcon(self._icon((item.data(Qt.UserRole) or {}).get("channel")))
        bg, fg = ("#1e1e1e", "#c8c8c8") if dark else ("#ffffff", "#202020")
        self.aux_plot.setBackground(bg)
        for name in ("left", "bottom"):
            ax = self.aux_plot.getAxis(name)
            ax.setPen(fg)
            ax.setTextPen(fg)
        self._colours = trace_colours(dark)
        colour = self._colour(self._aux_channel)   # the analysed channel's colour
        for item in self.aux_plot.listDataItems():          # a spectrum already shown
            if isinstance(item, pg.PlotDataItem):
                item.setPen(pg.mkPen(colour, width=1))
        for item in self.aux_plot.getPlotItem().items:      # a histogram already shown
            if isinstance(item, pg.BarGraphItem):
                item.setOpts(brush=colour)
