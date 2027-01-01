"""The Meters workspace tab: configurable live watch deck, active meter bar, and meter panels.

Holds every configured meter (`FlukePanel` for Fluke 120 / 190C / 190 ScopeMeters, `OpenLcrPanel` for OpenLCR
bridges, `ScpiInstrumentPanel` for multimeters and `HandheldMeterPanel` for the one in a handheld scope) with zero duplication of USB bench oscilloscopes. Supplies and loads
have a tab of their own (`supplies_page.py`); the watch deck here can show what they measure.
"""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Q_ARG, QCoreApplication, QMetaObject, QObject, QSignalBlocker, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..instruments.fluke.profiles import PROFILES
from ..instruments.fluke.setup_map_190 import parse_dmm_function_190, parse_reading_spec_190
from ..instruments.fluke.setup_map_199c import parse_reading_spec_199c
from ..instruments.models import MODELS, get_model
from ..instruments.registry import HANTEK, InstrumentConfig, load_instruments, normalize_port
from ..quantities import points
from .. import colours
from .add_instrument import AddInstrumentDialog
from ..config import DeskConfig
from .fluke_panel import FlukePanel
from .handheld_meter_panel import HandheldMeterPanel
from .hantek_meter_panel import HantekMeterPanel
from ..records.library import Library
from .meter_deck import MeterTileConfig, MeterWatchDeck
from .scpi_panel import ScpiInstrumentPanel
from .status import StatusView, instrument_view, is_me, view as scope_status_view
from .supplies_page import is_supply

# A reading change asked of a ScopeMeter and not yet answered is not asked again (review finding 6): its settings
# only update when it lands. Past this long the request is taken as lost (a job cancelled with no answer).
CONFIGURE_PENDING_S = 120.0
SPLITTER_SAVE_MS = 400       # how long a splitter drag rests before the deck height is saved

log = logging.getLogger(__name__)

WORKER_WAIT_S = 2.0
WORKER_TRIES = 4
FLUKE_POLL_INTERVAL_S = 1.0
OPENLCR_POLL_INTERVAL_S = 0.5


def _dot_pixmap(colour: str, dark: bool) -> QPixmap:
    pm = QPixmap(12, 12)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(colours.trace(colour, dark)))
    p.setPen(Qt.NoPen)
    p.drawEllipse(1, 1, 10, 10)
    p.end()
    return pm


def _call_with_optional_kwargs(fn: Callable[..., object], *args: object, **optional: object) -> object:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_var_kw:
        return fn(*args, **optional)
    filtered = {k: v for k, v in optional.items() if k in sig.parameters}
    return fn(*args, **filtered)


class _FlukeRelay(QObject):
    """Brings one Fluke worker's signals to its MetersPage on the GUI thread.

    A lambda connected to a worker signal runs on the worker's own thread in PySide6 - with a queued
    connection too - and the deck's widgets must never be touched there (rebuilding tiles from it crashed the
    desk). A method of a QObject that lives on the GUI thread is queued to that thread, so the relay is one."""

    def __init__(self, page: MetersPage, ident: str) -> None:
        super().__init__(page)
        self._page, self._ident = page, ident

    @Slot(dict)
    def reading_info(self, info: dict) -> None:
        self._page._on_fluke_reading_info(self._ident, info)

    @Slot(bool)
    def held(self, held: bool) -> None:
        self._page._on_fluke_held(self._ident, held)

    @Slot(dict)
    def readings(self, values: dict) -> None:
        self._page._on_fluke_readings(self._ident, values)

    @Slot()
    def lost(self) -> None:
        """A read failed, paused or went stale: any of the worker's signals that say no new numbers came."""
        self._page.deck.mark_old(self._ident)

    @Slot(object)
    def settings(self, settings: object) -> None:
        self._page._on_fluke_settings(self._ident, settings)

    @Slot(dict)
    def reading_slots(self, slots: dict) -> None:
        self._page._on_fluke_reading_slots(self._ident, slots)

    @Slot(str, str, dict, str)
    def reading_configured(self, slot: str, label: str, settings: dict, _backup: str) -> None:
        self._page._on_fluke_reading_configured(self._ident, slot, label, settings)

    @Slot(str, str)
    def reading_config_failed(self, slot: str, reason: str) -> None:
        self._page._on_fluke_reading_config_failed(self._ident, slot, reason)

    @Slot()
    def setup_replaced(self) -> None:
        self._page._on_fluke_setup_replaced(self._ident)


class MetersPage(QWidget):
    """The Meters tab: top watch deck, slim active meter bar, and per-meter workbench stack."""

    capture_saved = Signal(object)
    record_changed = Signal(object)
    group_finished = Signal(object)
    message = Signal(str)
    trend_log_saved = Signal(str)
    sweep_saved = Signal(object)
    batch_saved = Signal(object)
    selected = Signal(str)
    scope_selected = Signal()
    scope_live_requested = Signal(bool)
    add_requested = Signal()
    capture_all_requested = Signal()
    instruments_changed = Signal()
    settings_changed = Signal()
    panel_leaving = Signal(str)
    panel_closing = Signal(str)
    scope_stops = Signal(str)               # a handheld scope is about to become a multimeter
    supply_selected = Signal(str)           # a tile of a supply or load was clicked
    supplies_watched = Signal(object)       # the supplies and loads whose tiles are live now, a set of ids

    def __init__(
        self,
        library: Library,
        config: DeskConfig,
        make_fluke_worker: Callable[[InstrumentConfig], object],
        make_openlcr_worker: Callable[[InstrumentConfig], object] | None = None,
        *,
        make_openlcr_panel: Callable[..., QWidget] | None = None,
        logs_dir: Path | str | None = None,
        device_math=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.library = library
        self.config = config
        self._make_fluke_worker = make_fluke_worker
        self._make_openlcr_worker = make_openlcr_worker
        self._make_openlcr_panel = make_openlcr_panel
        self._logs_dir = logs_dir
        self._device_math = device_math

        self.panels: dict[str, QWidget] = {}
        self._configs: dict[str, InstrumentConfig] = {}
        self._supplies: dict[str, InstrumentConfig] = {}    # on the deck too, with their panels on their own page
        self._ordered: list[str] = []
        self._selected: str | None = None
        self._lent: tuple[str, bool] | None = None     # a ScopeMeter panel Waveforms is showing, and its view here
        self._stopped: set[object] = set()
        self._closing: list[QWidget] = []
        self._dark = getattr(config, "theme", "dark") != "light"
        self._service: dict | None = None
        self._me_pid = 0
        self._views: dict[str, StatusView] = {}
        self._fluke_info: dict[str, dict[str, tuple[str | None, str | None]]] = {}
        self._fluke_held: dict[str, bool] = {}
        self._fluke_settings: dict[str, dict[str, str]] = {}
        self._fluke_slots: dict[str, dict[str, tuple[str, str] | None]] = {}
        # ident -> slot -> (measurement, source, monotonic time asked): reading changes sent and not yet answered
        self._configuring: dict[str, dict[str, tuple[str, str, float]]] = {}
        self._fluke_relays: dict[str, _FlukeRelay] = {}
        self._conflicted: set[str] = set()
        self._resolved_pending: set[str] = set()
        self._last_hantek: tuple[object, dict | None] | None = None
        self._last_openlcr: dict[str, object] = {}
        self._live_all = False
        self._user_paused = False
        self._tab_active = False
        self._polling_fluke: set[str] = set()
        self._polling_openlcr: set[str] = set()
        self._polling_scpi: set[str] = set()
        self._watching: set[str] = set()                    # what `supplies_watched` said last
        self._polling_scope = False

        self._refresh_pending = False
        self._refresh_guard = 0
        self._last_assignment_snapshot: tuple[bool, dict[str, tuple[object, object, bool]]] | None = None
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(0)
        self._refresh_timer.timeout.connect(self._apply_service_refresh)
        # A splitter drag moves many times a second: its height is saved once the drag rests, not on every
        # move (review finding 13)
        self._splitter_save_timer = QTimer(self)
        self._splitter_save_timer.setSingleShot(True)
        self._splitter_save_timer.setInterval(SPLITTER_SAVE_MS)
        self._splitter_save_timer.timeout.connect(self._save_splitter_height)

        self.demo = False
        self.add_dialog: AddInstrumentDialog | None = None

        self.deck = MeterWatchDeck(parent=self)
        self.deck.load_state(config.meter_deck)
        self.deck.apply_theme(self._dark)

        self._meter_bar = QWidget(self)
        self._meter_bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._meter_bar_layout = QHBoxLayout(self._meter_bar)
        self._meter_bar_layout.setContentsMargins(0, 0, 0, 0)
        self._meter_bar_layout.setSpacing(6)
        self._meter_bar_layout.addStretch(1)
        self._meter_buttons: dict[str, QPushButton] = {}

        self.stack = QStackedWidget(self)
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.empty_widget = QLabel(
            'No meters configured yet. Click "+ Add meter" to add a Fluke ScopeMeter or OpenLCR.'
        )
        self.empty_widget.setAlignment(Qt.AlignCenter)
        self.empty_widget.setWordWrap(True)
        self.empty_widget.setStyleSheet(colours.style("muted", self._dark))
        self.stack.addWidget(self.empty_widget)
        # The Hantek's Meter / Waveform view (a monitor of the frames Live All streams for its tiles; the
        # scope's controls stay in Waveforms, ADR-001). Never one of `panels`: those are the meters this page
        # owns a worker for, and the bench, Capture all and shutdown go through them.
        self.hantek_panel = HantekMeterPanel(self)
        self.hantek_panel.apply_theme(self._dark)
        self.hantek_panel.open_waveforms_requested.connect(self.scope_selected)
        self.stack.addWidget(self.hantek_panel)

        self._workbench_pane = QWidget(self)
        self._workbench_pane.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)
        self._workbench_pane.setMinimumHeight(140)
        wb_layout = QVBoxLayout(self._workbench_pane)
        wb_layout.setContentsMargins(0, 0, 0, 0)
        wb_layout.setSpacing(6)
        wb_layout.addWidget(self._meter_bar)
        wb_layout.addWidget(self.stack, 1)

        self.splitter = QSplitter(Qt.Vertical, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)
        self.splitter.addWidget(self.deck)
        self.splitter.addWidget(self._workbench_pane)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self._applying_splitter = False
        self._initial_splitter_applied = False

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(0)
        root.addWidget(self.splitter, 1)

        self.deck.instrument_selected.connect(self._on_deck_instrument_selected)
        self.deck.tile_selected.connect(self._on_deck_tile_selected)
        self.deck.live_all_toggled.connect(self._on_live_all_toggled)
        self.deck.add_meter_requested.connect(self.add_requested)
        self.deck.capture_all_requested.connect(self.capture_all_requested)
        self.deck.collapsed_changed.connect(self._on_deck_collapsed_changed)
        self.deck.layout_recalled.connect(self._on_layout_recalled)
        self.deck.layout_changed.connect(self._on_deck_layout_changed)
        self.deck.tile_measurement_selected.connect(self._on_tile_measurement_selected)
        self.deck.conflicts_changed.connect(self._on_deck_conflicts_changed)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)

        self.reload()
        self._apply_deck_splitter_height()

    # ---- queries & selection ---------------------------------------------------------------------
    @staticmethod
    def _is_followed(model: object) -> bool:
        """Something for the watch deck: a meter, or a supply or load, which have their panels on another page."""
        if not isinstance(model, str):
            return False
        if model in PROFILES or model == "openlcr":
            return True
        desc = get_model(model)
        if desc is None or "waveform_source" in desc.capabilities and not desc.has_multimeter:
            return False
        return bool(desc.capabilities & {"scalar_meter", "power_stimulus", "electronic_load"})

    def current(self) -> str | None:
        return self._selected

    def followed(self) -> list[InstrumentConfig]:
        """Every meter, supply and load, as the instrument list and the service last named them, in that order."""
        return list(self.deck.instruments())

    def ordered_ids(self) -> list[str]:
        return list(self._ordered)

    def panel_for(self, ident: str) -> QWidget | None:
        return self.panels.get(ident)

    def workers(self) -> list[object]:
        out: list[object] = []
        for panel in self.panels.values():
            worker = getattr(panel, "worker", None)
            if worker is not None:
                out.append(worker)
        return out

    def display_name(self, ident: str) -> str:
        config = self._configs.get(ident)
        if config is not None:
            desc = get_model(config.model)
            if desc is not None:
                return desc.display_name
        return ident

    def visible_plot(self):
        if self._selected == HANTEK.id:
            return self.hantek_panel.view if self.hantek_panel.is_waveform_visible() else None
        panel = self.panels.get(self._selected) if self._selected is not None else None
        return getattr(panel, "view", None) if panel is not None else None

    def capture_in_progress(self) -> bool:
        return any(
            bool(getattr(panel, "capture_in_progress", lambda: False)())
            for panel in self.panels.values()
        )

    def _on_deck_instrument_selected(self, ident: str) -> None:
        if ident in self._supplies:
            self.supply_selected.emit(ident)
        else:
            self.select(ident)

    def _on_deck_tile_selected(self, tile: MeterTileConfig) -> None:
        if tile.instrument == HANTEK.id:
            self.hantek_panel.set_focus(tile.reading)

    def update_hantek_capture(self, capture: object, settings: dict | None = None) -> None:
        """Feed a Hantek oscilloscope capture into any Hantek scalar watch-deck tiles and the Hantek view."""
        self._last_hantek = (capture, dict(settings) if isinstance(settings, dict) else settings)
        if capture is not None:
            self.deck.set_runtime_notice(HANTEK.id, None)   # the scope answers again: a failed poll's notice goes
        self.deck.update_hantek_capture(capture, settings)
        self.hantek_panel.update_capture(capture, settings)

    @Slot(str)
    def on_hantek_poll_failed(self, message: str) -> None:
        """A frame for the Hantek tiles failed (the scope worker says each problem once): the deck's notice says
        so, named as the Hantek's, until the next good frame or until this tab stops polling the scope. The tiles
        keep the last good frame's values, marked as old."""
        if not self._polling_scope:
            return                          # a poll that was running when polling stopped: nobody asked for it
        text = f"{MODELS[HANTEK.model].display_name}: {message}"
        self.deck.set_runtime_notice(HANTEK.id, text)
        self.deck.mark_old(HANTEK.id)
        self.message.emit(text)

    @Slot(int)
    def on_hantek_poll_skipped(self, depth: int) -> None:
        """The scope's memory is too deep to read for the tiles (the worker says so on every poll): the tiles
        are marked as old and the deck's notice says why, until the next frame or until polling stops."""
        if not self._polling_scope:
            return
        why = f"{points(depth)} MEMORY"
        text = (f"{MODELS[HANTEK.model].display_name}: no new readings for the tiles while the memory depth is "
                f"{points(depth)} points. Set it to {points(4_000)} in Waveforms to read them again.")
        if self.deck.runtime_notice(HANTEK.id) != text:
            self.message.emit(text)
        self.deck.set_runtime_notice(HANTEK.id, text)
        self.deck.mark_old(HANTEK.id, why)                  # on every poll: a tile added since needs it too

    def _stop_scope_polling(self) -> None:
        self._polling_scope = False
        self.scope_live_requested.emit(False)
        self.deck.set_runtime_notice(HANTEK.id, None)   # about polling that stopped (a restart says it again)

    def hantek_on_deck(self) -> bool:
        """Whether any watch tile reads the Hantek: then it has a view (and a pill) in this tab's workbench."""
        return any(tile.instrument == HANTEK.id for tile in self.deck.tiles())

    def _show_hantek_panel(self) -> None:
        self._selected = HANTEK.id
        self.stack.setCurrentWidget(self.hantek_panel)
        self.deck.set_active_instrument(HANTEK.id)
        self._sync_meter_bar()
        self.selected.emit(HANTEK.id)

    def select(self, ident: str) -> None:
        if ident == HANTEK.id and self.hantek_on_deck():
            self._show_hantek_panel()
            return
        panel = self.panels.get(ident)
        if panel is None:
            if not self._ordered and self.hantek_on_deck():
                self._show_hantek_panel()
                return
            if not self._ordered:
                self._selected = None
                self.stack.setCurrentWidget(self.empty_widget)
                self.deck.set_active_instrument(None)
                self._sync_meter_bar()
                return
            ident = self._ordered[0]
            panel = self.panels[ident]
        self._selected = ident
        self._show_in_stack(panel)
        self.deck.set_active_instrument(ident)
        self._sync_meter_bar()
        self.selected.emit(ident)

    def _show_in_stack(self, panel: QWidget) -> None:
        """Show a meter's panel in the workbench, unless Waveforms has it (`lend_panel`): it shows there."""
        if self.stack.indexOf(panel) >= 0:
            self.stack.setCurrentWidget(panel)

    # ---- a ScopeMeter shown in Waveforms ---------------------------------------------------------
    def lend_panel(self, ident: str) -> QWidget | None:
        """A ScopeMeter's panel, taken out of this page's workbench for the Waveforms tab to show, switched to
        its Waveform view. One panel and one worker per meter still (ADR-001): Waveforms shows the very panel
        this page owns, and gives it back with `reclaim_panel` when it stops showing, which puts it back in the
        view it had here. None for an OpenLCR (no waveform) or an instrument this page does not have."""
        panel = self.panels.get(ident)
        if not isinstance(panel, FlukePanel):
            return None
        if self._lent is not None and self._lent[0] != ident:
            self.reclaim_panel()
        if self._lent is None:
            self._lent = (ident, panel.is_waveform_visible())
            self.stack.removeWidget(panel)
        panel.set_waveform_visible(True)
        return panel

    def reclaim_panel(self) -> None:
        """Put the panel Waveforms borrowed back in the workbench, in the view it had here."""
        if self._lent is None:
            return
        ident, was_waveform = self._lent
        self._lent = None
        panel = self.panels.get(ident)
        if panel is None:
            return
        self.stack.addWidget(panel)
        panel.set_waveform_visible(was_waveform)
        if self._selected == ident:
            self.stack.setCurrentWidget(panel)

    # ---- instruments lifecycle -------------------------------------------------------------------
    def reload(self) -> None:
        self._refresh_guard += 1
        try:
            self.set_instruments(self._wanted_instruments())
        finally:
            self._refresh_guard -= 1
        if self._refresh_guard == 0 and self._refresh_pending:
            self._drain_pending_refresh()

    def _wanted_instruments(self) -> list[InstrumentConfig]:
        configured = load_instruments()
        known = {config.id for config in configured}
        extra = [config for config in self._service_instruments() if config.id not in known]
        return configured + sorted(extra, key=lambda config: config.id)

    def _service_instruments(self) -> list[InstrumentConfig]:
        instruments = (self._service or {}).get("instruments")
        if not isinstance(instruments, dict):
            return []
        found: list[InstrumentConfig] = []
        for ident, slot in instruments.items():
            if ident == HANTEK.id or not isinstance(slot, dict) or slot.get("retiring"):
                continue
            model = slot.get("model")
            desc = get_model(model) if isinstance(model, str) else None
            if not isinstance(model, str) or desc is None or not self._is_followed(model):
                continue
            port = slot.get("port")
            if desc.connection in ("tcp", "visa"):
                found.append(InstrumentConfig(ident, model, port=None, address=port if isinstance(port, str) else None))
            else:
                found.append(InstrumentConfig(ident, model, normalize_port(port) if isinstance(port, str) else None))
        return found

    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        followed = [
            config for config in items
            if config.id != HANTEK.id and get_model(config.model) is not None and self._is_followed(config.model)
        ]
        meters = [config for config in followed if not is_supply(config.model)]
        wanted = {config.id: config for config in meters}

        stale: set[str] = set()
        for ident, panel in self.panels.items():
            config = wanted.get(ident)
            panel_cfg = getattr(panel, "config", None)
            if (
                config is None
                or panel_cfg is None
                or (panel_cfg.model, panel_cfg.endpoint) != (config.model, config.endpoint)
            ):
                stale.add(ident)

        for ident in sorted(stale):
            self._close_panel(ident)
        for config in meters:
            if config.id not in self.panels:
                self._add_panel(config)

        self._configs = wanted
        self._supplies = {config.id: config for config in followed if is_supply(config.model)}
        self._ordered = [config.id for config in meters]
        self.deck.set_instruments(followed)
        self._rebuild_meter_bar()
        self._apply_current_status()
        self._apply_deck_splitter_height()

        if self._selected in self.panels:
            self._show_in_stack(self.panels[self._selected])
            self.deck.set_active_instrument(self._selected)
            self._sync_meter_bar()
            if self._selected in stale:
                self.selected.emit(self._selected)
        elif self._selected == HANTEK.id and self.hantek_on_deck():
            self.stack.setCurrentWidget(self.hantek_panel)
            self.deck.set_active_instrument(HANTEK.id)
            self._sync_meter_bar()
        elif self._ordered:
            self.select(self._ordered[0])
        elif self.hantek_on_deck():
            self._show_hantek_panel()
        else:
            self._selected = None
            self.stack.setCurrentWidget(self.empty_widget)
            self.deck.set_active_instrument(None)
            self._sync_meter_bar()

        if self._live_all:
            self._apply_live_all_polling()
        elif self._tab_active and not self._user_paused and (self.panels or self.deck.tiles()):
            self.start_live_all()
        self.instruments_changed.emit()

    def _add_panel(self, config: InstrumentConfig) -> None:
        ident = config.id
        if config.model == "openlcr":
            worker = self._build_openlcr_worker(config)
            panel = self._build_openlcr_panel(config, worker)
            self._wire_openlcr_panel(ident, panel, worker)
        elif config.model in PROFILES:
            worker = self._make_fluke_worker(config)
            panel = FlukePanel(
                config,
                self.library,
                worker,
                logs_dir=self._logs_dir,
                device_math=self._device_math,
                show_waveform=False,
            )
            self._wire_fluke_panel(ident, panel, worker)
        else:
            if get_model(config.model).has_multimeter:
                panel = HandheldMeterPanel(config, fake=self.demo)
                panel.scope_stops.connect(lambda i=ident: self.scope_stops.emit(i))
            else:
                panel = ScpiInstrumentPanel(config, fake=self.demo)
            panel.readings_updated.connect(lambda vals, i=ident: self.deck.update_scpi_readings(i, vals))
            panel.message.connect(self.message)

        if hasattr(panel, "apply_theme"):
            panel.apply_theme(self._dark)
        if hasattr(panel, "set_status"):
            slot = ((self._service or {}).get("instruments") or {}).get(ident)
            panel.set_status(slot, self._me_pid)

        self.panels[ident] = panel
        self.stack.addWidget(panel)

    def _build_openlcr_worker(self, config: InstrumentConfig) -> object:
        factory = self._make_openlcr_worker
        if factory is None:
            from .openlcr_worker import OpenLcrWorker

            return OpenLcrWorker(config).start()
        return _call_with_optional_kwargs(factory, config)

    def _build_openlcr_panel(self, config: InstrumentConfig, worker: object) -> QWidget:
        factory = self._make_openlcr_panel
        if factory is None:
            from .openlcr_panel import OpenLcrPanel

            factory = OpenLcrPanel
        return _call_with_optional_kwargs(
            factory,
            config,
            self.library,
            worker,
            logs_dir=self._logs_dir,
            reports_dir=getattr(self.config, "reports_dir", None),
            device_math=self._device_math,
        )

    def _wire_fluke_panel(self, ident: str, panel: FlukePanel, worker: object) -> None:
        if hasattr(worker, "trend_log_saved"):
            worker.trend_log_saved.connect(self.trend_log_saved)
        # never lambdas: those would run on the worker's thread (see _FlukeRelay)
        old = self._fluke_relays.pop(ident, None)
        if old is not None:
            old.deleteLater()
        relay = self._fluke_relays[ident] = _FlukeRelay(self, ident)
        for name in ("reading_info", "held", "readings", "settings", "reading_slots", "reading_configured",
                     "reading_config_failed"):
            signal = getattr(worker, name, None)
            if signal is not None:
                signal.connect(getattr(relay, name))
        # `settings_write_failed` too: it reports a lost connection that `failed` then does not repeat
        for name in ("readings_failed", "readings_stale", "readings_paused", "failed", "settings_write_failed"):
            signal = getattr(worker, name, None)
            if signal is not None:
                signal.connect(relay.lost)

        panel.capture_saved.connect(self.capture_saved)
        panel.record_changed.connect(self.record_changed)
        panel.settings_changed.connect(self.settings_changed)
        panel.message.connect(self.message)
        if hasattr(panel, "setup_replaced"):
            panel.setup_replaced.connect(relay.setup_replaced)

    def _wire_openlcr_panel(self, ident: str, panel: QWidget, _worker: object) -> None:
        if hasattr(panel, "reading_updated"):
            panel.reading_updated.connect(lambda reading, i=ident: self._on_openlcr_reading(i, reading))
            panel.reading_updated.connect(lambda _reading: self.settings_changed.emit())
        if hasattr(panel, "reading_lost"):          # the panel's signal: a lambda on a worker's runs on its thread
            panel.reading_lost.connect(lambda i=ident: self.deck.mark_old(i))
        if hasattr(panel, "sweep_saved"):
            panel.sweep_saved.connect(self.sweep_saved)
        if hasattr(panel, "batch_saved"):
            panel.batch_saved.connect(self.batch_saved)
        if hasattr(panel, "capture_saved"):
            panel.capture_saved.connect(self.capture_saved)
        if hasattr(panel, "message"):
            panel.message.connect(self.message)

    def _close_panel(self, ident: str) -> None:
        panel = self.panels.get(ident)
        if panel is None:
            return
        self._refresh_guard += 1
        try:
            in_waveforms = isinstance(panel, HandheldMeterPanel)    # that page has a panel of its own for it
            if not in_waveforms:
                self.panel_leaving.emit(ident)
            self._stop_panel_polling(panel, ident)
            self._stop_worker(panel)
            QCoreApplication.sendPostedEvents()
            if hasattr(panel, "shutdown"):
                panel.shutdown()
            QCoreApplication.sendPostedEvents()
            if not in_waveforms:
                self.panel_closing.emit(ident)     # Waveforms gives it back here if it had it
            if self._lent is not None and self._lent[0] == ident:
                self._lent = None
            self.panels.pop(ident)
            self._fluke_info.pop(ident, None)
            self._fluke_held.pop(ident, None)
            self._fluke_settings.pop(ident, None)
            self._fluke_slots.pop(ident, None)
            self._configuring.pop(ident, None)
            relay = self._fluke_relays.pop(ident, None)
            if relay is not None:                  # what the worker still had queued goes with it
                relay.deleteLater()
            self._last_openlcr.pop(ident, None)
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

    def _panel_ready_to_dispose(self, panel: QWidget) -> bool:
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

    def _try_dispose(self, panel: QWidget) -> None:
        if panel not in self._closing or not self._panel_ready_to_dispose(panel):
            return
        self._closing.remove(panel)
        worker = getattr(panel, "worker", None)
        if worker is not None:
            self._stopped.discard(worker)
        if hasattr(panel, "_last_capture"):
            panel._last_capture = None
        if hasattr(panel, "_last_capture_record"):
            panel._last_capture_record = None
        if hasattr(panel, "_last_capture_name"):
            panel._last_capture_name = None
        if hasattr(panel, "_last_capture_settings"):
            panel._last_capture_settings = None
        panel.deleteLater()

    def _stop_worker(self, panel: QWidget) -> bool:
        worker = getattr(panel, "worker", None)
        if worker is None or not hasattr(worker, "shutdown"):
            return True
        if worker in self._stopped:
            return True
        for _ in range(WORKER_TRIES):
            if worker.shutdown(WORKER_WAIT_S):
                self._stopped.add(worker)
                return True
        ident = getattr(panel, "instrument_id", getattr(getattr(panel, "config", None), "id", "meter"))
        self.message.emit(f"{ident}: its meter is still answering; MetriDeck is waiting for it")
        return False

    # ---- live readings & polling -----------------------------------------------------------------
    def _on_fluke_reading_info(self, ident: str, info: dict) -> None:
        self._fluke_info[ident] = {
            str(k): (
                None if v[0] is None else str(v[0]),
                None if v[1] is None else str(v[1]),
            )
            for k, v in dict(info).items()
            if isinstance(v, (tuple, list)) and len(v) >= 2
        }

    def _on_fluke_held(self, ident: str, held: bool) -> None:
        self._fluke_held[ident] = bool(held)

    def _on_fluke_readings(self, ident: str, values: dict) -> None:
        self.deck.update_fluke_readings(
            ident,
            values,
            self._fluke_info.get(ident),
            held=self._fluke_held.get(ident, False),
        )

    def _on_fluke_settings(self, ident: str, settings: dict) -> None:
        merged = dict(self._fluke_settings.get(ident, {}))
        merged.update({str(k): str(v) for k, v in dict(settings).items()})
        self._fluke_settings[ident] = merged
        self.deck.update_fluke_settings(ident, merged)

    def _on_fluke_reading_slots(self, ident: str, slots: dict) -> None:
        merged = dict(self._fluke_slots.get(ident, {}))
        merged.update(dict(slots))
        self._fluke_slots[ident] = merged
        self.deck.update_fluke_settings(ident, reading_slots=merged)

    def _on_fluke_reading_configured(self, ident: str, slot: str, label: str, settings: dict) -> None:
        self._configuring.get(ident, {}).pop(slot, None)
        self._on_fluke_settings(ident, settings)
        self.deck.set_runtime_notice(ident, None)
        self.message.emit(f"{self.display_name(ident)}: configured {slot} to {label}")

    def _on_fluke_setup_replaced(self, ident: str) -> None:
        """The person gave this meter another whole setup from its panel: a refusal the deck still shows is
        about the setup it had, so it goes (a refusal of what comes next says so again)."""
        self.deck.set_runtime_notice(ident, None)

    def _on_fluke_reading_config_failed(self, ident: str, slot: str, reason: str) -> None:
        self._configuring.get(ident, {}).pop(slot, None)
        text = f"{self.display_name(ident)} ({slot}): {reason}"
        self.deck.revert_reading(ident, slot)       # its tiles say what the slot shows, not what was asked
        self.deck.set_runtime_notice(ident, text)
        self.message.emit(text)
        if not self._applying_splitter and self.deck.saved_height() is None:
            self._apply_deck_splitter_height()

    def _on_openlcr_reading(self, ident: str, reading: object) -> None:
        self._last_openlcr[ident] = reading
        self.deck.update_openlcr_reading(ident, reading)

    def _on_deck_conflicts_changed(self, messages: list[str]) -> None:
        if messages:
            self.message.emit(messages[0])
        if not self._applying_splitter and self.deck.saved_height() is None:
            self._apply_deck_splitter_height()
        conflicted = {ident for ident in self._configs if self.deck.has_conflict_for(ident)}
        resolved = self._conflicted - conflicted
        self._conflicted = conflicted
        if resolved:
            # A conflict blocks every write to its meter, so once it clears (a tile removed, or one switched
            # to a reading the meter can show alongside the rest) the meter still needs setting up. A tile
            # pick or layout recall that cleared it sets the meter up itself, dropping it from this set first.
            self._resolved_pending |= resolved
            QTimer.singleShot(0, self, self._configure_resolved)

    def _configure_resolved(self) -> None:
        pending, self._resolved_pending = self._resolved_pending, set()
        for ident in sorted(pending):
            if ident in self._configs and not self.deck.has_conflict_for(ident):
                self._configure_scope_meter_tiles_for(ident)

    def _on_tile_measurement_selected(self, tile_cfg: MeterTileConfig) -> None:
        ident = tile_cfg.instrument
        if ident == HANTEK.id:
            if self._last_hantek is not None:
                self.deck.update_hantek_capture(*self._last_hantek)
            return
        cfg = self._configs.get(ident)
        if cfg is None:
            return
        if cfg.model == "openlcr":
            if ident in self._last_openlcr:
                self.deck.update_openlcr_reading(ident, self._last_openlcr[ident])
            return
        if cfg.model not in PROFILES:
            return
        if self.deck.has_conflict_for(ident):
            return
        # Configure every non-conflicting tile for this ScopeMeter with an explicit measurement
        # (including any previously conflict-blocked slot that is now valid).
        self._configure_scope_meter_tiles_for(ident, focus=tile_cfg)

    def _on_layout_recalled(self) -> None:
        self._apply_deck_splitter_height()
        seen: set[str] = set()
        for tile in self.deck.tiles():
            if tile.measurement and tile.instrument not in seen and tile.instrument in self._configs:
                seen.add(tile.instrument)
                if not self.deck.has_conflict_for(tile.instrument):
                    self._configure_scope_meter_tiles_for(tile.instrument)

    def _configure_scope_meter_tiles_for(self, ident: str, *, focus: MeterTileConfig | None = None) -> None:
        self._resolved_pending.discard(ident)       # set up here, so not again when a cleared conflict is
        cfg = self._configs.get(ident)
        panel = self.panels.get(ident)
        if cfg is None or panel is None or cfg.model not in PROFILES:
            return
        profile = PROFILES[cfg.model]
        if profile.setup_map is None:
            if focus is not None and focus.measurement:
                msg = (
                    f"{self.display_name(ident)}: remote measurement configuration is not mapped for this model; "
                    "select the measurement on the meter front panel."
                )
                self.deck.set_runtime_notice(ident, msg)
                self.message.emit(msg)
            return

        # Deduplicate by slot so two identical tiles on the same slot only write once.
        by_slot: dict[str, MeterTileConfig] = {}
        for tile in self.deck.tiles():
            if tile.instrument == ident and tile.measurement:
                by_slot[tile.reading] = tile
        if focus is not None and focus.instrument == ident and focus.measurement:
            by_slot[focus.reading] = focus

        for slot, tile in by_slot.items():
            meas = tile.measurement
            if not meas:
                continue
            if profile.setup_map == "123":
                if slot not in ("A.main", "B.main"):
                    continue
                cur_settings = self._fluke_settings.get(ident) or {}
                setting_key = "A reading" if slot == "A.main" else "B reading"
                b_ok = slot != "B.main" or cur_settings.get("B") == "on"
                if cur_settings.get(setting_key) == meas and b_ok:
                    continue
                if self._ask_configure(ident, slot, meas, ""):
                    self._invoke_configure_reading(panel, slot, meas, "")
            elif profile.setup_map in ("199c", "190-2ch"):
                if profile.setup_map == "190-2ch" and slot == "DMM":
                    tail = meas
                    for prefix in ("DMM · ", "DMM·", "DMM:", "DMM "):
                        if tail.upper().startswith(prefix.upper()):
                            tail = tail[len(prefix):].strip()
                            break
                    try:
                        fn = parse_dmm_function_190(tail)
                    except ValueError as exc:
                        self._on_fluke_reading_config_failed(ident, "DMM", str(exc))
                        continue
                    cur_settings = self._fluke_settings.get(ident) or {}
                    if cur_settings.get("View") == "DMM" and cur_settings.get("DMM function") == fn:
                        continue
                    if self._ask_configure(ident, "DMM", fn, ""):
                        self._invoke_set_dmm(panel, fn)
                    continue
                allowed_slots = ("R1", "R2") if profile.setup_map == "199c" else ("R1", "R2", "R3", "R4")
                if slot not in allowed_slots:
                    continue
                parser = parse_reading_spec_199c if profile.setup_map == "199c" else parse_reading_spec_190
                try:
                    src, kind = parser(meas)
                except ValueError as exc:
                    self._on_fluke_reading_config_failed(ident, slot, str(exc))
                    continue
                cur_slot = (self._fluke_slots.get(ident) or {}).get(slot)
                cur_settings = self._fluke_settings.get(ident) or {}
                in_dmm = profile.setup_map == "190-2ch" and cur_settings.get("View") == "DMM"
                if kind == "off":
                    if cur_slot is None and not in_dmm:
                        continue
                    if self._ask_configure(ident, slot, "off", ""):
                        self._invoke_configure_reading(panel, slot, "off", "")
                    continue
                b_ok = src != "B" or cur_settings.get("B") == "on"
                if cur_slot == (src, kind) and b_ok and not in_dmm:
                    continue
                if self._ask_configure(ident, slot, kind, src or ""):
                    self._invoke_configure_reading(panel, slot, kind, src or "")

    def _ask_configure(self, ident: str, slot: str, measurement: str, source: str) -> bool:
        """Whether to send this reading change: not when the same one is already on its way (a tile pick, a
        layout recall and a cleared conflict can each ask for it before the first answer lands)."""
        pending = self._configuring.setdefault(ident, {})
        now = time.monotonic()
        asked = pending.get(slot)
        if asked is not None and asked[:2] == (measurement, source) and now - asked[2] < CONFIGURE_PENDING_S:
            return False
        pending[slot] = (measurement, source, now)
        return True

    @staticmethod
    def _invoke_configure_reading(panel: QWidget, slot: str, measurement: str, source: str) -> None:
        worker = getattr(panel, "worker", None)
        if worker is None or not hasattr(worker, "configure_reading"):
            return
        if (
            isinstance(worker, QObject)
            and getattr(worker, "qthread", None) is not None
            and worker.thread() is not QThread.currentThread()
        ):
            QMetaObject.invokeMethod(
                worker,
                "configure_reading",
                Qt.QueuedConnection,
                Q_ARG(str, slot),
                Q_ARG(str, measurement),
                Q_ARG(str, source),
            )
        else:
            worker.configure_reading(slot, measurement, source)

    @staticmethod
    def _invoke_set_dmm(panel: QWidget, function: str, relative: bool = False, probe: str = "") -> None:
        worker = getattr(panel, "worker", None)
        if worker is None or not hasattr(worker, "set_dmm"):
            return
        if (
            isinstance(worker, QObject)
            and getattr(worker, "qthread", None) is not None
            and worker.thread() is not QThread.currentThread()
        ):
            QMetaObject.invokeMethod(
                worker,
                "set_dmm",
                Qt.QueuedConnection,
                Q_ARG(str, function),
                Q_ARG(bool, bool(relative)),
                Q_ARG(str, probe),
            )
        else:
            worker.set_dmm(function, bool(relative), probe)

    def is_live_all(self) -> bool:
        return self._live_all

    def is_user_paused(self) -> bool:
        return self._user_paused

    def on_tab_entered(self) -> None:
        """Called by MainWindow when entering the Meters tab: auto-start Live All unless manually paused."""
        self._tab_active = True
        if not self._user_paused and not self._live_all and (self.panels or self.deck.tiles()):
            self.start_live_all()

    def on_tab_left(self) -> None:
        """Called by MainWindow when leaving the Meters tab: suspend polling cleanly without setting manual pause."""
        self._tab_active = False
        if self._live_all:
            self.stop_live_all()

    def start_live_all(self) -> None:
        self._live_all = True
        self._user_paused = False
        self.deck.set_live_state("live")
        self._apply_live_all_polling()

    def pause_live_all(self) -> None:
        """User-initiated Pause: stops live polling and remembers the pause across tab switches."""
        self._user_paused = True
        self.stop_live_all()

    def stop_live_all(self) -> None:
        self._live_all = False
        self.deck.set_live_state("paused" if self._user_paused else "idle")
        for ident, panel in self.panels.items():
            self._stop_panel_polling(panel, ident)
        self._polling_fluke.clear()
        self._polling_openlcr.clear()
        self._polling_scpi.clear()
        self._watch_supplies(set())
        if self._polling_scope:
            self._stop_scope_polling()
        self.hantek_panel.set_live(False)

    def _on_live_all_toggled(self, checked: bool) -> None:
        if checked:
            self.start_live_all()
        else:
            self.pause_live_all()

    def _held_by_other(self, ident: str) -> bool:
        sv = self._views.get(ident)
        return sv is not None and sv.holder is not None and not is_me(sv.holder, self._me_pid)

    def _apply_live_all_polling(self) -> None:
        deck_tiles = self.deck.tiles()
        tile_ids = {tile.instrument for tile in deck_tiles}
        targets = (
            {ident for ident in tile_ids if ident in self.panels}
            if deck_tiles
            else set(self.panels)
        )
        want_scope = HANTEK.id in tile_ids
        if want_scope and not self._polling_scope:
            self._polling_scope = True
            self.scope_live_requested.emit(True)
        elif not want_scope and self._polling_scope:
            self._stop_scope_polling()
        self.hantek_panel.set_live(self._polling_scope)
        self._watch_supplies(tile_ids & set(self._supplies))
        for ident, panel in self.panels.items():
            cfg = self._configs.get(ident)
            should_poll = ident in targets and not self._held_by_other(ident)
            if cfg is not None and cfg.model == "openlcr":
                if should_poll:
                    if ident not in self._polling_openlcr and hasattr(panel, "start_polling"):
                        panel.start_polling(OPENLCR_POLL_INTERVAL_S)
                        self._polling_openlcr.add(ident)
                elif ident in self._polling_openlcr:
                    self._stop_panel_polling(panel, ident)
            elif isinstance(panel, ScpiInstrumentPanel):
                if should_poll:
                    if ident not in self._polling_scpi:
                        panel.start_polling(FLUKE_POLL_INTERVAL_S)
                        self._polling_scpi.add(ident)
                elif ident in self._polling_scpi:
                    self._stop_panel_polling(panel, ident)
            elif should_poll:
                if ident not in self._polling_fluke:
                    self._start_fluke_polling(panel, FLUKE_POLL_INTERVAL_S)
                    self._polling_fluke.add(ident)
            else:
                if ident in self._polling_fluke:
                    self._stop_panel_polling(panel, ident)

    def _watch_supplies(self, idents: set[str]) -> None:
        if idents != self._watching:
            self._watching = idents
            self.supplies_watched.emit(set(idents))

    @staticmethod
    def _start_fluke_polling(panel: QWidget, interval_s: float) -> None:
        worker = getattr(panel, "worker", None)
        if worker is None or not hasattr(worker, "poll_readings"):
            return
        if (
            isinstance(worker, QObject)
            and getattr(worker, "qthread", None) is not None
            and worker.thread() is not QThread.currentThread()
        ):
            QMetaObject.invokeMethod(worker, "poll_readings", Qt.QueuedConnection, Q_ARG(float, interval_s))
        else:
            worker.poll_readings(interval_s)

    def _stop_panel_polling(self, panel: QWidget, ident: str | None = None) -> None:
        if ident is not None:
            self._polling_fluke.discard(ident)
            self._polling_openlcr.discard(ident)
            self._polling_scpi.discard(ident)
        if hasattr(panel, "stop_polling"):
            panel.stop_polling()
        worker = getattr(panel, "worker", None)
        if worker is not None and hasattr(worker, "stop_polling"):
            if (
                isinstance(worker, QObject)
                and getattr(worker, "qthread", None) is not None
                and worker.thread() is not QThread.currentThread()
            ):
                QMetaObject.invokeMethod(worker, "stop_polling", Qt.QueuedConnection)
            else:
                worker.stop_polling()

    # ---- active meter bar ------------------------------------------------------------------------
    def _rebuild_meter_bar(self) -> None:
        for btn in self._meter_buttons.values():
            self._meter_bar_layout.removeWidget(btn)
            btn.hide()
            btn.deleteLater()
        self._meter_buttons.clear()

        pills: list[tuple[str, str]] = []
        for ident in self._ordered:
            config = self._configs[ident]
            desc = get_model(config.model)
            name = desc.display_name if desc is not None else config.model
            ep = config.endpoint
            pills.append((ident, f"{name} · {ep}" if ep else name))
        if self.hantek_on_deck():
            pills.append((HANTEK.id, f"{MODELS[HANTEK.model].display_name} · USB"))
        for pos, (ident, text) in enumerate(pills):
            btn = QPushButton(text, self._meter_bar)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, i=ident: self.select(i))
            self._meter_buttons[ident] = btn
            self._meter_bar_layout.insertWidget(pos, btn)

        self._meter_bar.setVisible(bool(self._meter_buttons))
        self._paint_meter_bar()

    def _sync_meter_bar(self) -> None:
        for ident, btn in self._meter_buttons.items():
            with QSignalBlocker(btn):
                btn.setChecked(ident == self._selected)
        self._paint_meter_bar()

    def _paint_meter_bar(self) -> None:
        for ident, btn in self._meter_buttons.items():
            config = HANTEK if ident == HANTEK.id else self._configs.get(ident)
            desc = get_model(config.model) if config is not None else None
            sv = scope_status_view(self._service, self._me_pid) if ident == HANTEK.id else self._views.get(ident)
            color = sv.color if sv is not None else ("green" if self._service is None else "red")
            btn.setIcon(QIcon(_dot_pixmap(color, self._dark)))

            tip_parts: list[str] = [btn.text()]
            if desc is not None and desc.tested_firmware is None:
                tip_parts.append("(protocol-compatible)")
            if sv is not None and sv.text:
                tip_parts.append(sv.text)
            btn.setToolTip(" — ".join(tip_parts))

            active = ident == self._selected
            if active:
                bg = colours.blend(colours.CAPTURE_FILL, colours.WINDOW[self._dark], 0.28)
                fg = "#ffffff" if self._dark else "#111111"
                btn.setStyleSheet(
                    f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {colours.CAPTURE_FILL}; "
                    f"border-radius: 11px; padding: 3px 10px; font-weight: bold; }}"
                )
            else:
                bg = "#35353a" if self._dark else "#e6e6eb"
                fg = "#dcdcdc" if self._dark else "#202020"
                border = "#4a4a52" if self._dark else "#c4c4cc"
                btn.setStyleSheet(
                    f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {border}; "
                    f"border-radius: 11px; padding: 3px 10px; }}"
                )

    # ---- add-instrument dialog & deck persistence ------------------------------------------------
    def set_demo(self, demo: bool) -> None:
        self.demo = bool(demo)
        if self.add_dialog is not None:
            self.add_dialog.set_demo(self.demo)

    def open_add_dialog(self) -> None:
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
        dialog = self.add_dialog
        if dialog is None or dialog.isVisible() or dialog.busy():
            return
        self.add_dialog = None
        dialog.deleteLater()

    def _on_instruments_changed(self, note: str) -> None:
        if note:
            self.message.emit(note)
        self.reload()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if not self._initial_splitter_applied:
            self._initial_splitter_applied = True
            self._apply_deck_splitter_height()

    def _apply_deck_splitter_height(self) -> None:
        if self._applying_splitter:
            return
        self._applying_splitter = True
        try:
            total = self.splitter.height()
            if total <= 0:
                total = max(self.height() - 12, 600)
            if self.deck.is_collapsed():
                top_h = self.deck.toolbar_height()
            else:
                saved = self.deck.saved_height()
                if saved is not None:
                    top_h = max(self.deck.minimumHeight(), min(saved, max(self.deck.minimumHeight(), total - 140)))
                else:
                    pref = self.deck.preferred_height()
                    # Give multi-row decks enough room to show multiple rows while keeping the workbench usable.
                    frac = 0.56 if self.deck.row_count() > 1 else 0.48
                    max_auto = max(self.deck.minimumHeight(), int(total * frac))
                    top_h = min(pref, max_auto)
            bottom_h = max(120, total - top_h)
            self.splitter.setSizes([top_h, bottom_h])
        finally:
            self._applying_splitter = False

    @Slot(bool)
    def _on_deck_collapsed_changed(self, _collapsed: bool) -> None:
        self._apply_deck_splitter_height()

    @Slot(int, int)
    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        if self._applying_splitter or self.deck.is_collapsed():
            return
        sizes = self.splitter.sizes()
        if sizes and sizes[0] >= 60 and sizes[0] != self.deck.saved_height():
            self.deck.set_saved_height(sizes[0])
            self._splitter_save_timer.start()

    @Slot()
    def _save_splitter_height(self) -> None:
        """The drag has rested (or the page is closing): the deck's height goes into the saved layout."""
        self._splitter_save_timer.stop()
        self.deck.layout_changed.emit(self.deck.export_state())

    @Slot(dict)
    def _on_deck_layout_changed(self, state: dict) -> None:
        self.config.meter_deck = dict(state)
        try:
            self.config.save()
        except OSError as exc:
            log.warning("could not save meter deck layout: %s", exc)
        if not self._applying_splitter and self.deck.saved_height() is None:
            self._apply_deck_splitter_height()
        self._sync_hantek_view()
        if self._live_all:
            self._apply_live_all_polling()

    def _sync_hantek_view(self) -> None:
        """Hantek tiles came or went: its pill follows them, and a Hantek view left with no tile to feed it
        hands the workbench back to the first meter."""
        on_deck = self.hantek_on_deck()
        if on_deck != (HANTEK.id in self._meter_buttons):
            self._rebuild_meter_bar()
        if not on_deck and self._selected == HANTEK.id:
            self._selected = None
            self.select(self._ordered[0] if self._ordered else "")

    # ---- service status, theme, and shutdown -----------------------------------------------------
    def _assignment_snapshot(
        self,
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
            model = slot.get("model")
            if not self._is_followed(model):
                continue
            port = slot.get("port")
            if isinstance(port, str):
                port = normalize_port(port)
            snapshot[ident] = (model, port, bool(slot.get("retiring")))
        return ("usb" in status, snapshot)

    def _service_assignments_differ(self, status: dict | None) -> bool:
        if not isinstance(status, dict):
            return False
        instruments = status.get("instruments")
        if not isinstance(instruments, dict):
            return False
        full_status = "usb" in status
        followed = {**{ident: getattr(panel, "config", None) for ident, panel in self.panels.items()},
                    **self._supplies}
        for ident, config in followed.items():
            slot = instruments.get(ident)
            if slot is None:
                if full_status:
                    return True
                continue
            if not isinstance(slot, dict) or slot.get("retiring"):
                return True
            model = slot.get("model")
            if not self._is_followed(model):
                return True
            slot_port = slot.get("port")
            desc = get_model(model) if isinstance(model, str) else None
            if isinstance(slot_port, str) and (desc is None or desc.connection == "serial"):
                slot_port = normalize_port(slot_port)
            if config is None or (config.model, config.endpoint) != (model, slot_port):
                return True
        for ident, slot in instruments.items():
            if (
                ident != HANTEK.id
                and isinstance(slot, dict)
                and not slot.get("retiring")
                and self._is_followed(slot.get("model"))
                and ident not in followed
            ):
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

    def _apply_current_status(self) -> None:
        status, me_pid = self._service, self._me_pid
        instruments = (status or {}).get("instruments") or {}
        self._views = {
            ident: instrument_view(instruments.get(ident), me_pid)
            for ident in self._ordered
        }
        self.deck.set_status(status, me_pid)
        for ident in self._ordered:     # not polled while another program has it, not readable while it is gone
            slot = instruments.get(ident) or {}
            if self._held_by_other(ident) or slot.get("state") == "error" or slot.get("retiring"):
                self.deck.mark_old(ident)
        self._paint_meter_bar()
        for ident, panel in self.panels.items():
            if hasattr(panel, "set_status"):
                panel.set_status(instruments.get(ident), me_pid)
        if self._live_all:
            self._apply_live_all_polling()

    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._service, self._me_pid = status, me_pid
        if self._needs_service_refresh(status):
            self._schedule_service_refresh()
        self._apply_current_status()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.deck.apply_theme(self._dark)
        self.hantek_panel.apply_theme(self._dark)
        self._paint_meter_bar()
        self.empty_widget.setStyleSheet(colours.style("muted", self._dark))
        for panel in self.panels.values():
            if hasattr(panel, "apply_theme"):
                panel.apply_theme(self._dark)

    def stop_workers(self) -> bool:
        self.stop_live_all()
        panels = [panel for _ident, panel in sorted(self.panels.items())]
        panels += list(self._closing)
        results = [self._stop_worker(panel) for panel in panels]
        for panel in list(self._closing):
            self._try_dispose(panel)
        return all(results)

    def shutdown(self) -> bool:
        self._refresh_pending = False
        self._refresh_timer.stop()
        if self._splitter_save_timer.isActive():     # a drag that had not rested yet is still saved
            self._save_splitter_height()
        if self.add_dialog is not None:
            self.add_dialog.close()
        self.stop_workers()
        QCoreApplication.sendPostedEvents()
        draining = [
            panel.shutdown() if hasattr(panel, "shutdown") else True
            for panel in list(self.panels.values()) + list(self._closing)
        ]
        QCoreApplication.sendPostedEvents()
        for panel in list(self._closing):
            self._try_dispose(panel)
        return all(result is not False for result in draining)
