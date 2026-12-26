"""The Waveforms tab's left-hand oscilloscope list, and the page it switches between.

Per ADR-001 (Option B: Data-Model Split), Waveforms owns bench oscilloscopes (starting with the Hantek
`CaptureTab`) plus the bench-wide "All instruments" (`BenchView`) overview. Fluke ScopeMeters and OpenLCR
meters live exclusively in `MetersPage` (`Meters` tab), supplies and loads in `SuppliesPage`, with zero duplication.

A ScopeMeter row (or its lane in "All instruments") opens that meter here, in its Waveform view: the page
borrows the one panel `MetersPage` owns (`set_meter_lender`) and gives it back when Waveforms stops showing,
so there is still one panel and one worker per meter. An OpenLCR or a supply has no waveform: its row emits
`meter_selected(ident)` and the window jumps to it in the tab it belongs to.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QCoreApplication, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..instruments.fluke.profiles import PROFILES
from ..instruments.models import MODELS, get_model
from ..instruments.registry import HANTEK, InstrumentConfig, load_instruments, normalize_port
from . import colours
from .add_instrument import AddInstrumentDialog
from .bench_view import BenchView
from .scpi_scope_panel import ScpiScopePanel
from .status import StatusView, instrument_view, view
from .supplies_page import is_supply

BENCH = "*bench*"                 # the selection that means "show every instrument"; no registry id has a *
BENCH_LABEL = "All instruments"
ADD_LABEL = "+ Add instrument…"
LIST_WIDTH = 205                  # default width: fits "Fluke 199C · COM6" and "+ Add instrument…"
LIST_MIN_WIDTH = 110              # floor when dragging the splitter so the list cannot vanish
WORKER_WAIT_S = 2.0               # one try at stopping a meter thread before trying again
WORKER_TRIES = 4                  # then the window closes anyway: a stuck thread is logged, not waited on


def _dot_pixmap(colour: str, dark: bool) -> QPixmap:
    """The list's status dot, in the same colours the status bar uses."""
    pm = QPixmap(14, 14)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(colours.trace(colour, dark)))
    p.setPen(Qt.NoPen)
    p.drawEllipse(1, 1, 12, 12)
    p.end()
    return pm


class _StripItemShim:
    """Lightweight item wrapper preserving `QListWidgetItem`-style `.text()`, `.data()`, `.toolTip()`, `.icon()`."""

    def __init__(self, button: QPushButton, ident: str | None, label: str) -> None:
        self._btn = button
        self._ident = ident
        self._label = label

    def text(self) -> str:
        return self._label

    def data(self, role: int = Qt.UserRole) -> str | None:
        return self._ident if role == Qt.UserRole else None

    def toolTip(self) -> str:  # noqa: N802 - Qt naming parity
        return self._btn.toolTip()

    def icon(self) -> QIcon:
        return self._btn.icon()


class InstrumentList(QFrame):
    """Option B horizontal top instrument switcher strip: All instruments, each configured instrument, and + Add."""

    add_requested = Signal()
    selected = Signal(str)
    meter_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("instrumentStrip")
        self.setFrameShape(QFrame.NoFrame)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._views: dict[str, StatusView] = {}
        self._meter_ids: set[str] = set()
        self._scope_meter_ids: set[str] = set()
        self._supply_ids: set[str] = set()
        self._opens_here = False
        self._dark = True
        self._ident = HANTEK.id
        self._entries: list[tuple[str | None, str, QPushButton, _StripItemShim]] = []
        self._current_row = -1

        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setFixedHeight(42)

        self._inner = QWidget()
        self._row_layout = QHBoxLayout(self._inner)
        self._row_layout.setContentsMargins(10, 5, 10, 5)
        self._row_layout.setSpacing(6)
        self._row_layout.addStretch(1)
        self._scroll.setWidget(self._inner)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)
        self._apply_strip_style()

    def count(self) -> int:
        return len(self._entries)

    def item(self, row: int) -> _StripItemShim:
        return self._entries[row][3]

    def currentRow(self) -> int:  # noqa: N802 - Qt naming parity
        return self._current_row

    def setCurrentRow(self, row: int) -> None:  # noqa: N802 - Qt naming parity
        if 0 <= row < len(self._entries):
            self._activate_row(row)

    def labels(self) -> list[str]:
        return [label for _ident, label, _btn, _shim in self._entries]

    def ids(self) -> list[str | None]:
        """What each chip is: an instrument id, `BENCH`, or None for the 'Add instrument' button."""
        return [ident for ident, _label, _btn, _shim in self._entries]

    def current_id(self) -> str | None:
        return None if not (0 <= self._current_row < len(self._entries)) else self._entries[self._current_row][0]

    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        """Rebuild the Waveforms top strip chips: 'All instruments', every configured instrument, and '+ Add instrument…'."""
        wanted: dict[str, str] = {BENCH: BENCH_LABEL, HANTEK.id: MODELS[HANTEK.model].display_name}
        meter_ids: set[str] = set()
        scope_meter_ids: set[str] = set()
        for config in items:
            if config.id != HANTEK.id:
                desc = get_model(config.model)
                label = desc.display_name if desc is not None else config.model
                ep = config.endpoint
                wanted[config.id] = f"{label} · {ep}" if ep else label
                if InstrumentsPage._is_meter(config.model):
                    meter_ids.add(config.id)
                    if config.model in PROFILES:
                        scope_meter_ids.add(config.id)
        self._meter_ids = meter_ids
        self._scope_meter_ids = scope_meter_ids
        self._supply_ids = {config.id for config in items if is_supply(config.model)}
        jumping_ids = {ident for ident in meter_ids if self._jumps(ident)}
        was = self._ident

        while self._row_layout.count():
            child = self._row_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._entries.clear()

        entries_spec: list[tuple[str | None, str]] = list(wanted.items()) + [(None, ADD_LABEL)]
        for row_idx, (ident, label) in enumerate(entries_spec):
            if ident == HANTEK.id and self._row_layout.count() > 0:
                sep = QFrame()
                sep.setObjectName("stripSep")
                sep.setFixedSize(1, 20)
                self._row_layout.addWidget(sep)
            btn = QPushButton(label)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setCheckable(ident is not None and not self._jumps(ident))
            btn.setFocusPolicy(Qt.StrongFocus)
            btn.clicked.connect(lambda _=False, r=row_idx: self._activate_row(r))
            self._row_layout.addWidget(btn)
            shim = _StripItemShim(btn, ident, label)
            self._entries.append((ident, label, btn, shim))
        self._row_layout.addStretch(1)

        target = was if (was in wanted and was not in jumping_ids) else HANTEK.id
        self._select_row(target, emit=False)
        self._repaint_rows()

    def select(self, ident: str) -> None:
        """Show `ident` (the same thing a click on its chip does)."""
        self._select_row(ident, emit=True)

    def set_opens_here(self, opens_here: bool) -> None:
        """Whether a ScopeMeter chip opens its meter on this page (True) or jumps to the Meters tab."""
        self._opens_here = bool(opens_here)
        for ident, _label, btn, _shim in self._entries:
            btn.setCheckable(ident is not None and not self._jumps(ident))
        self._repaint_rows()

    def _jumps(self, ident: str | None) -> bool:
        """A chip that jumps to another tab: an OpenLCR, a supply, or any meter when nothing can open it here."""
        return ident in self._meter_ids and not (self._opens_here and ident in self._scope_meter_ids)

    def set_status(self, status: dict | None, me_pid: int) -> None:
        """The dots and tooltips: the Hantek from `view`, every meter from its own slot in the service status."""
        self._views = {HANTEK.id: view(status, me_pid)}
        instruments = (status or {}).get("instruments") or {}
        for ident in self.ids():
            if ident not in (BENCH, HANTEK.id, None):
                self._views[ident] = instrument_view(instruments.get(ident), me_pid)
        self._repaint_rows()

    def ids_in_order(self) -> list[str]:
        """The instrument ids left to right: the Hantek first, then the rest in the strip's order."""
        ids = [ident for ident in self.ids() if ident not in (BENCH, None)]
        return [HANTEK.id] + [ident for ident in ids if ident != HANTEK.id]

    def state_of(self, ident: str) -> str:
        return self._views[ident].color if ident in self._views else "green"

    def tooltip_of(self, ident: str) -> str:
        return self._views[ident].text if ident in self._views else ""

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self._apply_strip_style()
        self._repaint_rows()

    # ---- internals ---------------------------------------------------------------------------------
    def _apply_strip_style(self) -> None:
        if self._dark:
            strip_bg = "#15171c"
            border = "#282c36"
            sep_bg = "#323744"
        else:
            strip_bg = "#e6e9ef"
            border = "#cfd5df"
            sep_bg = "#c2c9d6"
        self.setStyleSheet(
            f"#instrumentStrip {{ background-color: {strip_bg}; border-bottom: 1px solid {border}; }}"
            f"#instrumentStrip QScrollArea, #instrumentStrip QScrollArea > QWidget > QWidget {{ background: transparent; }}"
            f"#stripSep {{ background-color: {sep_bg}; }}"
        )

    def _chip_style(self, ident: str | None, active: bool) -> str:
        if self._dark:
            if ident is None:
                return (
                    "QPushButton { background: transparent; color: #949cab; border: 1px dashed #3d4352; "
                    "border-radius: 6px; padding: 4px 10px; font-weight: 500; }"
                    "QPushButton:hover { background: #232730; color: #e6e9ef; }"
                )
            if active:
                return (
                    "QPushButton { background: #242d3e; color: #ffffff; border: 1px solid #3b82f6; "
                    "border-radius: 6px; padding: 4px 11px; font-weight: 600; }"
                )
            return (
                "QPushButton { background: #1e2128; color: #c4cad6; border: 1px solid #2e3340; "
                "border-radius: 6px; padding: 4px 11px; font-weight: 500; }"
                "QPushButton:hover { background: #262b35; color: #ffffff; }"
            )
        if ident is None:
            return (
                "QPushButton { background: transparent; color: #5c6474; border: 1px dashed #aeb6c4; "
                "border-radius: 6px; padding: 4px 10px; font-weight: 500; }"
                "QPushButton:hover { background: #ffffff; color: #181c24; }"
            )
        if active:
            return (
                "QPushButton { background: #e8f1fc; color: #0f3d7a; border: 1px solid #1f6fbf; "
                "border-radius: 6px; padding: 4px 11px; font-weight: 600; }"
            )
        return (
            "QPushButton { background: #ffffff; color: #2b3240; border: 1px solid #cfd5df; "
            "border-radius: 6px; padding: 4px 11px; font-weight: 500; }"
            "QPushButton:hover { background: #f4f6fa; color: #11151d; }"
        )

    def _repaint_rows(self) -> None:
        for row, (ident, label, btn, _shim) in enumerate(self._entries):
            active = row == self._current_row and ident is not None and not self._jumps(ident)
            btn.setChecked(active)
            btn.setStyleSheet(self._chip_style(ident, active))
            if ident is None:
                btn.setIcon(QIcon())
                btn.setText(label)
                btn.setToolTip("Add a meter to the instrument list")
                continue
            if ident == BENCH:
                btn.setIcon(QIcon())
                btn.setText(label)
                btn.setToolTip("Every instrument at once")
                continue
            shown = self._views.get(ident)
            jumps = self._jumps(ident)
            btn.setText(f"{label} ↗" if jumps else label)
            tab = "Supplies & Loads" if ident in self._supply_ids else "Meters"
            suffix = f" ({tab} tab)" if jumps else ""
            if shown is None:
                btn.setIcon(QIcon(_dot_pixmap("green", self._dark)))
                btn.setToolTip(f"{label}{suffix}")
                continue
            btn.setIcon(QIcon(_dot_pixmap(shown.color, self._dark)))
            btn.setToolTip(f"{label}{suffix}: {shown.text}")

    def _select_row(self, ident: str, *, emit: bool = False) -> None:
        for row, (row_ident, _label, _btn, _shim) in enumerate(self._entries):
            if row_ident == ident:
                if emit:
                    self._activate_row(row)
                else:
                    self._current_row = row
                    self._ident = ident
                    self._repaint_rows()
                return

    def _activate_row(self, row: int) -> None:
        if not (0 <= row < len(self._entries)):
            return
        ident = self._entries[row][0]
        if ident is None:
            self._repaint_rows()
            self.add_requested.emit()
            return
        if self._jumps(ident):
            self._repaint_rows()
            self.meter_selected.emit(ident)
            return
        if row == self._current_row and ident == self._ident:
            self._repaint_rows()
            return
        self._current_row = row
        self._ident = ident
        self._repaint_rows()
        self.selected.emit(ident)


class InstrumentsPage(QWidget):
    """The Waveforms tab: oscilloscope list, scope pages, and the bench-wide "All instruments" view."""

    capture_saved = Signal(object)          # whatever the visible page saved
    record_changed = Signal(object)         # a page rewrote the shown capture's math
    group_finished = Signal(object)         # Capture all manifest was written
    message = Signal(str)
    trend_log_saved = Signal(str)           # kept for signal parity; meter downloads emit from MetersPage
    selected = Signal(str)
    meter_selected = Signal(str)            # one that does not open here was picked: show it in its own tab
    instruments_changed = Signal()          # Add/Remove dialog updated the instrument registry
    add_requested = Signal()

    def __init__(self, capture_tab, library, make_fluke_worker: Callable[[InstrumentConfig], object] | None = None,
                 logs_dir: Path | str | None = None, parent: QWidget | None = None,
                 device_math=None, *, meter_panels: dict[str, object] | None = None) -> None:
        super().__init__(parent)
        self.capture_tab = capture_tab
        self._device_math = device_math
        self.library = library
        self._make_worker = make_fluke_worker
        self._logs_dir = logs_dir
        self.panels: dict[str, QWidget] = {HANTEK.id: capture_tab}
        self._configs: dict[str, InstrumentConfig] = {}
        self._bench_order: list[str] = [HANTEK.id]
        self._selected = HANTEK.id
        self._stopped: set[object] = set()
        self._closing: list[QWidget] = []
        self._dark = True
        self._service: dict | None = None
        self._me_pid = 0
        self._refresh_pending = False
        self._refresh_guard = 0
        self._last_assignment_snapshot: tuple[bool, dict[str, tuple[object, object, bool]]] | None = None
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(0)
        self._refresh_timer.timeout.connect(self._apply_service_refresh)
        self.demo = False
        self.add_dialog: AddInstrumentDialog | None = None
        self._lender = None                         # the Meters page, which lends a ScopeMeter's panel here
        self._lent: tuple[str, QWidget] | None = None   # the ScopeMeter panel borrowed and showing now
        self._active = True                         # Waveforms is the tab showing (the window says when not)

        self.instrument_list = InstrumentList()
        self.stack = QStackedWidget()
        self.bench_page = BenchView(library, self.panels, meter_panels=meter_panels)
        self.stack.addWidget(self.bench_page)
        self.stack.addWidget(capture_tab)
        self.splitter = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.instrument_list)
        layout.addWidget(self.stack, 1)

        self.instrument_list.selected.connect(self.select)
        self.instrument_list.meter_selected.connect(self.meter_selected)
        self.instrument_list.add_requested.connect(self.add_requested)
        self.bench_page.selected.connect(self._on_bench_selected)
        self.bench_page.message.connect(self.message)
        self.bench_page.group_finished.connect(self.group_finished)
        capture_tab.capture_saved.connect(lambda _rec: self.refresh_bench())
        capture_tab.controls_changed.connect(self.refresh_bench)
        capture_tab.capture_saved.connect(self.capture_saved)
        if hasattr(capture_tab, "record_changed"):
            capture_tab.record_changed.connect(self._on_record_changed)
        capture_tab.message.connect(self.message)
        self.reload()
        self.select(HANTEK.id)

    # ---- what is showing ---------------------------------------------------------------------------
    def current(self) -> str:
        return self._selected

    def ordered_ids(self) -> list[str]:
        """The bench instrument ids top to bottom, Hantek first; no bench or add rows."""
        return list(self._bench_order)

    def _on_bench_selected(self, ident: str) -> None:
        if ident == BENCH or ident in self.panels or self._opens_here(ident):
            self.select(ident)
        else:
            self.meter_selected.emit(ident)

    # ---- a ScopeMeter opened here ------------------------------------------------------------------
    def set_meter_lender(self, lender) -> None:
        """Open ScopeMeters on this page. `lender` is the Meters page: `lend_panel(ident)` hands over the panel
        it owns for that meter (None for one it cannot lend) and `reclaim_panel()` takes it back. A panel it
        closes while lent here (its instrument removed or changed) is given back first, through its
        `panel_closing` signal."""
        self._lender = lender
        self.instrument_list.set_opens_here(lender is not None)
        closing = getattr(lender, "panel_closing", None)
        if closing is not None:
            closing.connect(self._on_meter_closing)

    def shown_meter(self) -> str | None:
        """The ScopeMeter whose panel this page is showing, or None."""
        return self._lent[0] if self._lent is not None else None

    def _opens_here(self, ident: str | None) -> bool:
        config = self._configs.get(ident) if ident is not None else None
        return self._lender is not None and config is not None and config.model in PROFILES

    def _borrow(self, ident: str) -> QWidget | None:
        if self._lent is not None and self._lent[0] == ident:
            return self._lent[1]
        self.give_back_meter()
        panel = self._lender.lend_panel(ident)
        if panel is None:
            return None
        self.stack.addWidget(panel)
        self._lent = (ident, panel)
        return panel

    def give_back_meter(self) -> None:
        """Hand a borrowed ScopeMeter panel back to the Meters page. Its row stays selected, so Waveforms
        opens it again the next time it shows."""
        if self._lent is None:
            return
        _ident, panel = self._lent
        self._lent = None
        self.stack.removeWidget(panel)
        self._lender.reclaim_panel()

    def on_tab_entered(self) -> None:
        """Waveforms is showing again: a ScopeMeter that was selected here is borrowed back."""
        self._active = True
        if self._lent is None and self._opens_here(self._selected):
            self.select(self._selected)

    def on_tab_left(self) -> None:
        """Waveforms stopped showing: the Meters page has its panel back before anything else can show it."""
        self._active = False
        self.give_back_meter()

    def _on_meter_closing(self, ident: str) -> None:
        if self._lent is not None and self._lent[0] == ident:
            self.give_back_meter()
            if self._active:
                self.select(HANTEK.id)

    def set_meter_panels(self, meter_panels: dict[str, object] | None) -> None:
        """Bind `MetersPage.panels` into the bench view so All instruments & Capture all include meters."""
        self.bench_page.set_meter_panels(meter_panels)
        self.sync_bench()

    def sync_bench(self) -> None:
        """Synchronize the sidebar, BenchView lanes, and status dots with the latest instrument list."""
        items = self._wanted_instruments()
        self._configs = {config.id: config for config in items}
        self._bench_order = [HANTEK.id] + [c.id for c in items if c.id != HANTEK.id]
        self.instrument_list.set_instruments(items)
        self.instrument_list.select(self._selected)
        self.bench_page.set_instruments(items)
        self.instrument_list.set_status(self._service, self._me_pid)
        self.bench_page.set_status(self._service, self._me_pid)
        self.bench_page.refresh()

    def select(self, ident: str) -> None:
        page = self.bench_page if ident == BENCH else self.panels.get(ident)
        if page is None and self._opens_here(ident):
            if not self._active:                    # the Meters tab may be showing it: borrowed on coming back
                self._selected = ident
                self.instrument_list.select(ident)
                self.selected.emit(ident)
                return
            page = self._borrow(ident)
        if page is None:                            # its instrument went away: the Hantek is always there
            ident, page = HANTEK.id, self.panels[HANTEK.id]
        if self._lent is not None and self._lent[0] != ident:
            self.give_back_meter()
        self._selected = ident
        self.stack.setCurrentWidget(page)
        self.instrument_list.select(ident)
        if ident == BENCH:
            self.refresh_bench()                    # showing every instrument shows what each one says now
        self.selected.emit(ident)

    def visible_plot(self):
        """The plot the View menu's Fit and Scope view work on."""
        if self._lent is not None and self._lent[0] == self._selected:
            return self._lent[1].view
        page = self.panels.get(self._selected)
        return getattr(page, "view", None) or self.capture_tab.view

    def workers(self) -> list[object]:
        return [
            panel.worker
            for ident, panel in self.panels.items()
            if ident != HANTEK.id and getattr(panel, "worker", None) is not None
        ]

    def display_name(self, ident: str) -> str:
        """What an instrument is called in a sentence: "Fluke 123", not its id or its port."""
        config = self._configs.get(ident)
        if config is None:
            return ident
        desc = get_model(config.model)
        return desc.display_name if desc is not None else config.model

    def capture_in_progress(self) -> bool:
        """A meter is mid-transfer or mid-save: the window asks before it closes."""
        return any(panel.capture_in_progress() for ident, panel in self.panels.items() if ident != HANTEK.id)

    # ---- the instruments themselves ----------------------------------------------------------------
    def reload(self) -> None:
        """Reread the instrument list: a new meter gets a panel, one that went away or changed its model or
        port is shut down and rebuilt, and one that is untouched keeps its panel, its worker and its plot."""
        self._refresh_guard += 1
        try:
            self.set_instruments(self._wanted_instruments())
        finally:
            self._refresh_guard -= 1
        if self._refresh_guard == 0 and self._refresh_pending:
            self._drain_pending_refresh()

    def _wanted_instruments(self) -> list[InstrumentConfig]:
        """The instrument list, and after it the meters the running service has that the list does not name.

        A model the list refuses to hold - the Fluke 190 is `addable=False`, so before the bench the only one
        there is a simulated slot of a fake service - has nowhere else its id, model and port are written
        down, and this page's panel is how the desk reaches it. What the service says is already in hand from
        its status, and nothing is ever written back: the list on disk stays exactly as it was."""
        configured = load_instruments()
        known = {config.id for config in configured}
        extra = [config for config in self._service_instruments() if config.id not in known]
        return configured + sorted(extra, key=lambda config: config.id)

    def _service_instruments(self) -> list[InstrumentConfig]:
        """The meter slots of the last service status, as configs. A slot that is retiring, a slot with no
        model, and a model this program does not know are not instruments the desk can open."""
        instruments = (self._service or {}).get("instruments")
        if not isinstance(instruments, dict):
            return []
        found: list[InstrumentConfig] = []
        for ident, slot in instruments.items():
            if ident == HANTEK.id or not isinstance(slot, dict) or slot.get("retiring"):
                continue
            model = slot.get("model")
            desc = get_model(model) if isinstance(model, str) else None
            if not isinstance(model, str) or desc is None or not (self._is_meter(model) or self._is_lan_scope(model)):
                continue
            port = slot.get("port")
            if desc.connection in ("tcp", "visa"):
                found.append(InstrumentConfig(ident, model, port=None, address=port if isinstance(port, str) else None))
            else:
                found.append(InstrumentConfig(ident, model, normalize_port(port) if isinstance(port, str) else None))
        return found

    def set_demo(self, demo: bool) -> None:
        """`metrideck --demo` has meters of its own, so the Add dialog must not go looking for real ones."""
        changed = self.demo != bool(demo)
        self.demo = bool(demo)
        if self.add_dialog is not None:
            self.add_dialog.set_demo(self.demo)
        if changed:
            for ident, panel in list(self.panels.items()):
                if ident != HANTEK.id and isinstance(panel, ScpiScopePanel):
                    self._close_panel(ident)
            if self._configs:
                self.set_instruments(list(self._configs.values()))

    def open_add_dialog(self) -> None:
        """The "+ Add instrument…" row. One dialog at a time: it changes the instrument list itself (off the
        GUI thread) and tells us when it has, which is where a new meter gets its panel and a removed one
        loses it - its meter thread stopped and its saves drained before the page goes.

        A dialog closed while one of its jobs is still running keeps that job (the job reports back into it,
        and the wait for the instrument list's lock can be a minute), so the row shows that dialog again
        rather than opening a second one whose buttons would invite a second change."""
        if self.add_dialog is not None:
            self.add_dialog.show()
            self.add_dialog.raise_()
            self.add_dialog.activateWindow()
            return
        dialog = AddInstrumentDialog(demo=self.demo, parent=self)
        dialog.message.connect(self.message)
        dialog.change_finished.connect(self._on_instruments_changed)
        dialog.finished.connect(self._retire_add_dialog)
        dialog.job_finished.connect(self._retire_add_dialog)
        self.add_dialog = dialog
        dialog.show()

    def _retire_add_dialog(self) -> None:
        """The dialog closed, or one of its jobs landed. It can only go once it is both closed and idle:
        while a job runs it is that job's way back to the GUI, and the Add row has to find it again."""
        dialog = self.add_dialog
        if dialog is None or dialog.isVisible() or dialog.busy():
            return
        self.add_dialog = None
        dialog.deleteLater()

    def _on_instruments_changed(self, note: str) -> None:
        if note:
            self.message.emit(note)
        self.reload()
        self.instruments_changed.emit()

    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        """Update the Waveforms sidebar (oscilloscopes only), reconcile LAN scope panels, and refresh BenchView.

        Per ADR-001 Invariant #2, meter panels (`FlukePanel`, `OpenLcrPanel`, `ScpiInstrumentPanel`) are never
        created inside `InstrumentsPage`; they live exclusively in `MetersPage`. LAN oscilloscopes
        (`ScpiScopePanel`) live exclusively here.
        """
        lan_scopes = [
            config for config in items
            if config.id != HANTEK.id and self._is_lan_scope(config.model)
        ]
        wanted_scopes = {config.id: config for config in lan_scopes}

        stale: list[str] = []
        for ident, panel in list(self.panels.items()):
            if ident == HANTEK.id:
                continue
            cfg = wanted_scopes.get(ident)
            panel_cfg = getattr(panel, "config", None)
            if (
                cfg is None
                or panel_cfg is None
                or (panel_cfg.model, panel_cfg.endpoint, panel_cfg.options_dict)
                != (cfg.model, cfg.endpoint, cfg.options_dict)
            ):
                stale.append(ident)
        for ident in sorted(stale):
            self._close_panel(ident)

        instruments_status = (self._service or {}).get("instruments") or {}
        for config in lan_scopes:
            if config.id not in self.panels:
                panel = ScpiScopePanel(config, self.library, fake=self.demo)
                panel.capture_saved.connect(lambda _rec: self.refresh_bench())
                panel.capture_saved.connect(self.capture_saved)
                panel.controls_changed.connect(self.refresh_bench)
                panel.record_changed.connect(self._on_record_changed)
                panel.message.connect(self.message)
                panel.apply_theme(self._dark)
                panel.set_status(instruments_status.get(config.id), self._me_pid)
                self.panels[config.id] = panel
                self.stack.addWidget(panel)

        self._configs = {config.id: config for config in items}
        self._bench_order = [HANTEK.id] + [c.id for c in items if c.id != HANTEK.id]
        self.instrument_list.set_instruments(items)
        self.instrument_list.select(self._selected)
        self.bench_page.set_instruments(items)
        self.instrument_list.set_status(self._service, self._me_pid)
        self.bench_page.set_status(self._service, self._me_pid)
        if self._selected in self.panels:
            self.stack.setCurrentWidget(self.panels[self._selected])
        elif self._opens_here(self._selected):
            if self._active and self._lent is None:
                self.select(self._selected)
        elif self._selected != BENCH:
            self.select(HANTEK.id)

    @staticmethod
    def _is_lan_scope(model: str) -> bool:
        if model == HANTEK.model or model in PROFILES:
            return False
        desc = get_model(model)
        return desc is not None and "waveform_source" in desc.capabilities

    @staticmethod
    def _is_meter(model: str) -> bool:
        if model in PROFILES or model == "openlcr":
            return True
        desc = get_model(model)
        if desc is None or desc.capabilities & {"waveform_source", "aux_io"}:
            return False
        return desc.connection == "serial" or bool(
            desc.capabilities & {"scalar_meter", "power_stimulus", "electronic_load"}
        )

    def _on_record_changed(self, rec) -> None:
        self.refresh_bench()
        self.record_changed.emit(rec)

    def _close_panel(self, ident: str) -> None:
        """Take one instrument's page away, mid-Capture all or not.

        What its panel already sent is still its answer: its worker is stopped, the results that had already
        been sent are delivered, and the panel is left to answer for its part of a run itself. Only then does
        the bench answer for whatever that panel could not answer for. The panel stays in `panels` through
        all of it, so the bench can still ask it whether a record is on its way to the library. Once its
        worker thread has stopped and its last save signal has been handled, the panel is deleted and its
        bookkeeping released."""
        panel = self.panels.get(ident)
        if panel is None:
            return
        self._refresh_guard += 1
        try:
            self.bench_page.instrument_leaving(ident)      # nothing more is to be asked of this one
            self._stop_worker(panel)                       # no capture may arrive after the saves are drained
            QCoreApplication.sendPostedEvents()            # its capture already on its way lands, and is saved
            panel.shutdown()                               # and it answers its part of a Capture all itself
            QCoreApplication.sendPostedEvents()            # deliver any save-done signal from waitForDone()
            self.bench_page.instrument_closing(ident)      # what it still owes is cancelled only now
            self.panels.pop(ident)
            self.stack.removeWidget(panel)
            panel.hide()
            panel.setParent(None)
            self._closing.append(panel)
            worker = getattr(panel, "worker", None)
            for thread in (getattr(worker, "qthread", None), getattr(worker, "_ctrl_thread", None)):
                if thread is not None and hasattr(thread, "finished"):
                    thread.finished.connect(self._on_closing_changed, Qt.QueuedConnection)
            if hasattr(panel, "saves_finished"):
                panel.saves_finished.connect(self._on_closing_changed, Qt.QueuedConnection)
            self._try_dispose(panel)
        finally:
            self._refresh_guard -= 1
        if self._refresh_guard == 0 and self._refresh_pending:
            self._drain_pending_refresh()

    def _panel_ready_to_dispose(self, panel) -> bool:
        worker = getattr(panel, "worker", None)
        threads_done = all(
            thread is None or thread.isFinished()
            for thread in (getattr(worker, "qthread", None), getattr(worker, "_ctrl_thread", None))
        )
        saves_done = not getattr(panel, "saves_pending", lambda: False)()
        return threads_done and saves_done

    @Slot()
    def _on_closing_changed(self) -> None:
        for panel in list(self._closing):
            self._try_dispose(panel)

    def _try_dispose(self, panel) -> None:
        if panel not in self._closing or not self._panel_ready_to_dispose(panel):
            return
        self._closing.remove(panel)
        worker = getattr(panel, "worker", None)
        if worker is not None:
            self._stopped.discard(worker)
        panel._last_capture = None
        panel._last_capture_record = None
        panel._last_capture_name = None
        panel._last_capture_settings = None
        panel.deleteLater()

    def _stop_worker(self, panel) -> bool:
        """Stop one instrument's thread (or live timer for pool-backed LAN scope panels)."""
        worker = getattr(panel, "worker", None)
        if worker is None:
            if hasattr(panel, "stop_live"):
                panel.stop_live()
            return True
        if worker in self._stopped:
            return True
        for _ in range(WORKER_TRIES):
            if worker.shutdown(WORKER_WAIT_S):
                self._stopped.add(worker)
                return True
        self.message.emit(f"{panel.instrument_id}: its meter is still answering; MetriDeck is waiting for it")
        return False

    # ---- status, theme and closing -----------------------------------------------------------------
    @staticmethod
    def _assignment_snapshot(
        status: dict | None,
    ) -> tuple[bool, dict[str, tuple[object, object, bool]]] | None:
        if not isinstance(status, dict):
            return None
        instruments = status.get("instruments")
        if not isinstance(instruments, dict):
            return None
        snapshot: dict[str, tuple[object, object, bool]] = {}
        for ident, slot in instruments.items():
            if ident == HANTEK.id or not isinstance(slot, dict):
                continue
            port = slot.get("port")
            if isinstance(port, str):
                port = normalize_port(port)
            snapshot[ident] = (slot.get("model"), port, bool(slot.get("retiring")))
        return ("usb" in status, snapshot)

    def _service_assignments_differ(self, status: dict | None) -> bool:
        if not isinstance(status, dict):
            return False
        instruments = status.get("instruments")
        if not isinstance(instruments, dict):
            return False
        full_status = "usb" in status
        for ident, config in self._configs.items():
            if ident == HANTEK.id:
                continue
            slot = instruments.get(ident)
            if slot is None:
                if full_status:
                    return True
                continue
            if not isinstance(slot, dict) or slot.get("retiring"):
                return True
            slot_port = slot.get("port")
            desc = get_model(config.model)
            if isinstance(slot_port, str) and (desc is None or desc.connection == "serial"):
                slot_port = normalize_port(slot_port)
            if (config.model, config.endpoint) != (slot.get("model"), slot_port):
                return True
        for ident, slot in instruments.items():
            if (ident != HANTEK.id and isinstance(slot, dict)
                    and not slot.get("retiring") and ident not in self._configs):
                return True
        return False

    def _needs_service_refresh(self, status: dict | None) -> bool:
        snapshot = self._assignment_snapshot(status)
        if snapshot is None or snapshot == self._last_assignment_snapshot:
            return False
        return self._service_assignments_differ(status)

    def _schedule_service_refresh(self) -> None:
        self._refresh_pending = True
        if self._refresh_guard == 0 and not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _drain_pending_refresh(self) -> None:
        if not self._refresh_pending or self._refresh_guard:
            return
        self._refresh_pending = False
        if self._needs_service_refresh(self._service) and not self._refresh_timer.isActive():
            self._refresh_timer.start()

    @Slot()
    def _apply_service_refresh(self) -> None:
        if self._refresh_guard:
            self._refresh_pending = True
            return
        self._refresh_pending = False
        status = self._service
        if not self._needs_service_refresh(status):
            return
        self._last_assignment_snapshot = self._assignment_snapshot(status)
        self.reload()

    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._service, self._me_pid = status, me_pid
        if self._needs_service_refresh(status):
            self._schedule_service_refresh()
        self.instrument_list.set_status(status, me_pid)
        self.bench_page.set_status(status, me_pid)
        instruments = (status or {}).get("instruments") or {}
        for ident, panel in self.panels.items():
            if ident != HANTEK.id:
                panel.set_status(instruments.get(ident), me_pid)

    def refresh_bench(self) -> None:
        """The bench lanes show what their own panels show now: the key settings, and the last capture."""
        self.bench_page.refresh()

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self.instrument_list.apply_theme(dark)
        self.bench_page.apply_theme(dark)
        for ident, panel in self.panels.items():
            if ident != HANTEK.id:
                panel.apply_theme(dark)

    def stop_workers(self) -> bool:
        """Stop every meter thread: the panels that are showing, and the ones a reload parked until their
        thread stopped. Every one of them is asked whatever happened to the others - a worker that will not
        stop must not hide the rest from the window, or their threads outlive it. False: one of them is
        still talking to its meter, and the window asks again later without having drained any saves.

        This is the half of closing that stops *asking*: a Capture all starts nothing more here. What its
        instruments still owe is answered by `shutdown`, once these threads have stopped and the captures
        they had already sent have been delivered."""
        self.bench_page.abort()                 # nothing of a Capture all is to be started any more
        self.give_back_meter()                  # a borrowed ScopeMeter panel is the Meters page's to stop
        panels = [panel for ident, panel in sorted(self.panels.items()) if ident != HANTEK.id]
        panels += list(self._closing)
        results = [self._stop_worker(panel) for panel in panels]
        for panel in list(self._closing):
            self._try_dispose(panel)
        return all(results)

    def shutdown(self) -> bool:
        """Close the page: every meter's thread is stopped first, so no capture can arrive after the saves
        are drained, then every page is left to finish the saves it started - the Hantek's page with them,
        which is why the window does not drain that one a second time itself. Its Add dialog goes with them:
        it is a window of its own, and left open it would be the last window of the program. Closing it does
        not wait for a job it is still running; a job that is still running keeps that hidden dialog alive
        until it has reported, and then it goes (see `_retire_add_dialog`).

        False: a record is still being written somewhere under this page, so its result has nowhere to come
        back to yet. The window keeps itself open, hidden, until it lands: either it is in the library or it
        is not, and the note for the Capture all it was part of has to say which."""
        self._refresh_pending = False
        self._refresh_timer.stop()
        if self.add_dialog is not None:
            self.add_dialog.close()
        self.stop_workers()                         # no capture can arrive after the saves are drained
        QCoreApplication.sendPostedEvents()         # the captures those threads had sent land, and are saved
        draining = [panel.shutdown() for panel in list(self.panels.values()) + list(self._closing)]
        QCoreApplication.sendPostedEvents()
        for panel in list(self._closing):
            self._try_dispose(panel)
        self.bench_page.shutdown()                  # the bench answers for what no panel could answer for
        return all(result is not False for result in draining)
