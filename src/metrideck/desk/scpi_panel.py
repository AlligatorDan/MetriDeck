"""Generic Desk panel for declarative YAML SCPI instruments (DMMs, PSUs, electronic loads).

Follows `docs/design-system.md`:
- Elevated surface cards (`#232730` dark / `#ffffff` light) with 1px hairline borders
- Primary blue CTA (`capture_style(dark)`) for Read / Apply actions
- Prominent danger `All Outputs OFF (Safe State)` button for `power_stimulus` and `electronic_load`
- All transport I/O runs off the GUI thread on `QThreadPool.globalInstance()`, serialized through a
  priority queue so Safe State and user commands are NEVER dropped by background polling, guarded by
  a per-panel lock so `shutdown()` never races or leaks a socket/COM port, and marshaled back to the
  GUI thread via a QObject `@Slot`.
- An output is shown as ON or OFF only as the instrument last said. Until it has, and once it cannot be
  asked any more, it is UNKNOWN; Output OFF and Safe State are one click away in every state.
- One program at a time may change a supply or load. The panel lets go after each change, unless it has left
  something on. If somebody else switched that off meanwhile, only a new click goes on.
"""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..drivers.loader import REGISTRY
from ..drivers.protocols import LoadReading, Measurement, OutputState, PowerReading, SafeStateResult
from ..drivers.scpi_profile import LOAD_INPUT, ScpiProfile, ScpiProfileDriver, make_fake_profile_driver
from ..errors import ControlEnded, SafeStateError
from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig, normal_endpoint
from ..units import format_eng
from . import colours
from .capture_tab import capture_style
from .status import instrument_view

log = logging.getLogger(__name__)

_IN_FLIGHT: set[QRunnable] = set()
_LOAD_UNIT_SUFFIX: dict[str, str] = {"CC": " A", "CV": " V", "CR": " Ω", "CP": " W"}


@dataclasses.dataclass(frozen=True)
class _Output:
    """One output as the panel shows it: what the instrument said, and what was last sent to it."""

    state: OutputState = OutputState()
    sent: bool | None = None
    reported: bool = True       # the instrument can say what it is doing

    @property
    def text(self) -> str:
        if not self.reported and self.sent is not None:
            return "ON sent" if self.sent else "OFF sent"
        if self.state.on is not None:
            return "ON" if self.state.on else "OFF"
        if self.state.confirmed_at is None:
            return "UNKNOWN"
        return f"UNKNOWN (was {'ON' if self.state.last_on else 'OFF'} at {self._clock})"

    @property
    def tip(self) -> str:
        if not self.reported:
            return "This supply has no way to report this output: this is the last command MetriDeck sent it."
        if self.state.on is None:
            return "The instrument has not said what this output is doing. It may be on."
        return f"Reported by the instrument at {self._clock}."

    @property
    def _clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.state.confirmed_at))

    @property
    def left_on(self) -> str | None:
        """"is ON", "may be ON" or None. What was never on as far as anybody knows is not reported."""
        if self.state.on is True or (not self.reported and self.sent):
            return "is ON"
        if self.state.on is None and (self.state.last_on or self.sent or self.state.may_be_on):
            return "may be ON"
        return None


@dataclasses.dataclass(frozen=True)
class _Op:
    """Something to do with the instrument. `kind`: "read" and "change" (both a person's click), "poll" (dropped
    while anything else is going on) or "off" (runs even if the panel is closed meanwhile)."""

    kind: str
    fn: Callable[[], Any]
    on_done: Callable[[Any, str], None]
    switching: dict[str, str] = dataclasses.field(default_factory=dict)     # outputs it may switch on, and how to
                                                                            # show them until it has ended


def _on_edit(spin: QDoubleSpinBox, edited: Callable[[], None]) -> None:
    """`edited` whenever a person sets the box, also to the value it already shows."""
    spin.valueChanged.connect(lambda _v: edited())
    spin.lineEdit().textEdited.connect(lambda _t: edited())


def _format_value(value: float | None, unit: str | None) -> str:
    if value is None:
        return "–"
    u = (unit or "").strip()
    if u in ("V", "A", "W", "Hz", "F", "H", "s", "Ohm", "Ω"):
        return format_eng(float(value), "Ω" if u == "Ohm" else u, 4)
    if u:
        return f"{float(value):.4g} {u}"
    return f"{float(value):.4g}"


def _show_value(spin: QDoubleSpinBox, value: float) -> None:
    """Put the instrument's own value in a box, which is not an edit."""
    spin.blockSignals(True)
    spin.setValue(value)
    spin.blockSignals(False)


class _ScpiTask(QRunnable):
    """Run one SCPI operation off the GUI thread and emit `(token, result, error)` back to the panel."""

    class Reports(QObject):
        done = Signal(object, object, str)

    def __init__(self, token: object, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._token = token
        self._fn = fn
        self.reports = self.Reports()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            res, err = self._fn(), ""
        except Exception as exc:  # noqa: BLE001 - report instrument errors cleanly to GUI
            log.warning("SCPI panel operation failed: %s", exc)
            res, err = None, str(exc)
        self.reports.done.emit(self._token, res, err)


class ScpiInstrumentPanel(QWidget):
    """Workbench panel for any YAML-profile SCPI instrument (`scalar_meter`, `power_stimulus`, `electronic_load`)."""

    readings_updated = Signal(dict)  # {reading_key: (value, unit)}
    message = Signal(str)
    saves_finished = Signal()        # emitted when the last in-flight task finishes (used by MetersPage disposal)

    def __init__(
        self,
        config: InstrumentConfig,
        parent: QWidget | None = None,
        *,
        fake: bool = False,
        driver: ScpiProfileDriver | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.instrument_id = config.id
        self._fake = bool(fake)
        self._driver: ScpiProfileDriver | None = driver
        self._owns_driver = driver is None
        self._driver_lock = threading.Lock()
        self._dark = True
        self._busy = False
        self._in_flight_count = 0
        self._closed = False
        self._status_text = ""
        self._last_summary = "idle"
        self._pending_safe_state = False   # clicked, waiting for the operation in flight
        self._safe_state_running = False   # handed to the thread pool, result not delivered yet
        self._resume_polling_after_safe = False
        self._op_queue: deque[_Op] = deque()
        self._running: _Op | None = None   # with the thread pool (not the safe state)
        self._control_ended = False        # somebody else switched the outputs off: go on only at a new click
        self._outputs: dict[str, _Output] = {}  # replaced as a whole by the thread that talks to the instrument
        self._active_callbacks: dict[object, tuple[_ScpiTask, Callable[[Any, str], None]]] = {}
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._on_poll_tick)

        desc = get_model(config.model)
        reg = REGISTRY.get(config.model)
        self._profile: ScpiProfile | None = reg.profile if reg is not None else None
        self._display_name = desc.display_name if desc is not None else config.model
        self._capabilities: frozenset[str] = (
            desc.capabilities if desc is not None else frozenset({"scalar_meter"})
        )
        self._untested = desc is None or desc.tested_firmware is None

        # Sub-widgets tracked for theming / inspection
        self._cards: list[QFrame] = []
        self._primary_buttons: list[QPushButton] = []
        self._danger_buttons: list[QPushButton] = []
        self._pill_buttons: list[QPushButton] = []

        # Scalar meter widgets
        self._selected_field: str = ""
        self._meter_value_label: QLabel | None = None
        self._meter_field_label: QLabel | None = None
        self._meter_badge_label: QLabel | None = None
        self._field_buttons: dict[str, QPushButton] = {}
        self._func_combo: QComboBox | None = None
        self.read_button: QPushButton | None = None

        # Power supply widgets: ch -> dict of widgets
        self._psu_controls: dict[str, dict[str, Any]] = {}
        self.safe_state_button: QPushButton | None = None

        # Electronic load widgets
        self._load_mode_combo: QComboBox | None = None
        self._load_level_spin: QDoubleSpinBox | None = None
        self._load_readout_label: QLabel | None = None
        self._load_state_label: QLabel | None = None
        self._load_toggle_btn: QPushButton | None = None
        self._load_off_btn: QPushButton | None = None
        self._load_edited: set[str] = set()     # "mode", "level": the person's, not the load's own
        self._load_own: tuple[str, float] | None = None     # the load's own, once they have been read

        if self._profile is not None:
            self._outputs = {ch: _Output() for ch in self._profile.switches}
        self._build_ui()
        self.apply_theme(True)

    # ---- UI construction -------------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(8)
        self._title_label = QLabel(self._display_name)
        self._title_label.setStyleSheet("font-size: 13pt; font-weight: 600;")
        header.addWidget(self._title_label)

        ep_text = "Simulated" if self._fake else (self.config.endpoint or "Not configured")
        self._endpoint_badge = QLabel(ep_text)
        self._endpoint_badge.setObjectName("scpiBadge")
        header.addWidget(self._endpoint_badge)

        if self._untested:
            self._untested_badge = QLabel("protocol-compatible (untested)")
            self._untested_badge.setObjectName("scpiWarnBadge")
            header.addWidget(self._untested_badge)
        else:
            self._untested_badge = None

        header.addStretch(1)
        self._status_label = QLabel("Ready")
        header.addWidget(self._status_label)
        root.addLayout(header)

        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        body_wrap = QWidget()
        body = QVBoxLayout(body_wrap)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)

        if "power_stimulus" in self._capabilities:
            self._build_psu_section(body)
        if "electronic_load" in self._capabilities:
            self._build_load_section(body)
        if (
            "scalar_meter" in self._capabilities
            and "power_stimulus" not in self._capabilities
            and "electronic_load" not in self._capabilities
        ):
            self._build_meter_section(body)

        body.addStretch(1)
        scroll.setWidget(body_wrap)
        root.addWidget(scroll, 1)

    def _make_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("scpiCard")
        card.setFrameShape(QFrame.NoFrame)
        self._cards.append(card)
        return card

    def _build_meter_section(self, parent_layout: QVBoxLayout) -> None:
        card = self._make_card()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        top = QHBoxLayout()
        self._meter_field_label = QLabel("PRIMARY")
        self._meter_badge_label = QLabel("Idle")
        top.addWidget(self._meter_field_label)
        top.addStretch(1)
        top.addWidget(self._meter_badge_label)
        lay.addLayout(top)

        self._meter_value_label = QLabel("–")
        self._meter_value_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._meter_value_label.setStyleSheet(
            "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 26pt; font-weight: 700;"
        )
        lay.addWidget(self._meter_value_label)

        fields = list(self._profile.readings) if (self._profile and self._profile.readings) else ["primary"]
        if self._profile:
            for cmd_name in self._profile.commands:
                if cmd_name.startswith("read_"):
                    fname = cmd_name.removeprefix("read_")
                    if fname not in fields:
                        fields.append(fname)
        self._selected_field = fields[0] if fields else "primary"

        pills_row = QHBoxLayout()
        pills_row.setSpacing(6)
        for field in fields:
            btn = QPushButton(field.upper())
            btn.setCheckable(True)
            btn.setChecked(field == self._selected_field)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, f=field: self._select_meter_field(f))
            self._field_buttons[field] = btn
            self._pill_buttons.append(btn)
            pills_row.addWidget(btn)

        if self._profile and self._profile.functions:
            self._func_combo = QComboBox()
            self._func_combo.addItems(list(self._profile.functions.keys()))
            set_fn_btn = QPushButton("Set Mode")
            set_fn_btn.setCursor(Qt.PointingHandCursor)
            set_fn_btn.clicked.connect(self.request_set_function)
            self._pill_buttons.append(set_fn_btn)
            pills_row.addSpacing(8)
            pills_row.addWidget(self._func_combo)
            pills_row.addWidget(set_fn_btn)

        pills_row.addStretch(1)

        self.read_button = QPushButton("Read")
        self.read_button.setMinimumWidth(96)
        self.read_button.setCursor(Qt.PointingHandCursor)
        self.read_button.clicked.connect(self.request_read)
        self._primary_buttons.append(self.read_button)
        pills_row.addWidget(self.read_button)
        lay.addLayout(pills_row)

        parent_layout.addWidget(card)

    def _build_psu_section(self, parent_layout: QVBoxLayout) -> None:
        channels = self._profile.channels if (self._profile and self._profile.channels) else ("CH1",)
        limits = self._profile.limits if self._profile else {}
        for ch in channels:
            ch_lim = limits.get(ch) or limits.get("default") or {}
            v_max = float(ch_lim.get("v_max", 60.0))
            i_max = float(ch_lim.get("i_max", 10.0))

            card = self._make_card()
            grid = QGridLayout(card)
            grid.setContentsMargins(14, 12, 14, 12)
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(8)

            ch_title = QLabel(ch)
            ch_title.setStyleSheet("font-size: 11pt; font-weight: 600;")
            state_label = QLabel("UNKNOWN")
            readout_label = QLabel("– V   – A   – W")
            readout_label.setStyleSheet(
                "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 14pt; font-weight: 700;"
            )

            grid.addWidget(ch_title, 0, 0)
            grid.addWidget(state_label, 0, 1)
            grid.addWidget(readout_label, 0, 2, 1, 4)

            v_spin = QDoubleSpinBox()
            v_spin.setRange(0.0, v_max)
            v_spin.setDecimals(3)
            v_spin.setSingleStep(0.1)
            v_spin.setSuffix(" V")
            v_spin.setValue(min(5.0, v_max))

            i_spin = QDoubleSpinBox()
            i_spin.setRange(0.0, i_max)
            i_spin.setDecimals(3)
            i_spin.setSingleStep(0.05)
            i_spin.setSuffix(" A")
            i_spin.setValue(min(0.5, i_max))

            apply_btn = QPushButton("Apply")
            apply_btn.setCursor(Qt.PointingHandCursor)
            apply_btn.clicked.connect(lambda _=False, c=ch: self.request_psu_apply(c))
            self._primary_buttons.append(apply_btn)

            toggle_btn = QPushButton("Output ON")
            toggle_btn.setCheckable(True)
            toggle_btn.setCursor(Qt.PointingHandCursor)
            toggle_btn.clicked.connect(lambda _=False, c=ch: self.request_psu_output(c, True))
            self._pill_buttons.append(toggle_btn)

            off_btn = QPushButton("Output OFF")
            off_btn.setCursor(Qt.PointingHandCursor)
            off_btn.clicked.connect(lambda _=False, c=ch: self.request_psu_output(c, False))
            self._pill_buttons.append(off_btn)

            read_btn = QPushButton("Read")
            read_btn.setCursor(Qt.PointingHandCursor)
            read_btn.clicked.connect(lambda _=False, c=ch: self.request_psu_read(c))
            self._pill_buttons.append(read_btn)

            grid.addWidget(QLabel("Voltage"), 1, 0)
            grid.addWidget(v_spin, 1, 1)
            grid.addWidget(QLabel("Current"), 1, 2)
            grid.addWidget(i_spin, 1, 3)
            grid.addWidget(apply_btn, 1, 4)
            grid.addWidget(toggle_btn, 1, 5)
            grid.addWidget(off_btn, 1, 6)
            grid.addWidget(read_btn, 1, 7)

            self._psu_controls[ch] = {
                "state": state_label,
                "readout": readout_label,
                "v_spin": v_spin,
                "i_spin": i_spin,
                "apply": apply_btn,
                "toggle": toggle_btn,
                "off": off_btn,
                "read": read_btn,
                "edited": set(),        # "v_spin", "i_spin": the person's, not the supply's own settings
                "known": False,         # the supply's own have been read
            }
            for name, spin in (("v_spin", v_spin), ("i_spin", i_spin)):
                _on_edit(spin, lambda c=ch, n=name: self._psu_controls[c]["edited"].add(n))
            parent_layout.addWidget(card)

        for ch in self._profile.switch_only_channels if self._profile else ():
            self._build_switch_only_card(ch, parent_layout)

        safe_row = QHBoxLayout()
        safe_row.addStretch(1)
        self.safe_state_button = QPushButton("All Outputs OFF (Safe State)")
        self.safe_state_button.setMinimumHeight(34)
        self.safe_state_button.setCursor(Qt.PointingHandCursor)
        self.safe_state_button.clicked.connect(self.request_safe_state)
        self._danger_buttons.append(self.safe_state_button)
        safe_row.addWidget(self.safe_state_button)
        parent_layout.addLayout(safe_row)

    def _build_switch_only_card(self, ch: str, parent_layout: QVBoxLayout) -> None:
        card = self._make_card()
        row = QHBoxLayout(card)
        row.setContentsMargins(14, 12, 14, 12)
        row.setSpacing(10)
        title = QLabel(ch)
        title.setStyleSheet("font-size: 11pt; font-weight: 600;")
        state = QLabel("UNKNOWN")
        note = QLabel("Can only be switched: the supply does not report it")
        toggle = QPushButton("Output ON")
        toggle.setCheckable(True)
        toggle.clicked.connect(lambda _=False, c=ch: self.request_psu_output(c, True))
        off = QPushButton("Output OFF")
        off.clicked.connect(lambda _=False, c=ch: self.request_psu_output(c, False))
        for widget in (title, state, note):
            row.addWidget(widget)
        row.addStretch(1)
        for button in (toggle, off):
            button.setCursor(Qt.PointingHandCursor)
            self._pill_buttons.append(button)
            row.addWidget(button)
        self._psu_controls[ch] = {"state": state, "toggle": toggle, "off": off}
        parent_layout.addWidget(card)

    def _build_load_section(self, parent_layout: QVBoxLayout) -> None:
        card = self._make_card()
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self._load_state_label = QLabel("INPUT UNKNOWN")
        self._load_readout_label = QLabel("– V   – A   – W")
        self._load_readout_label.setStyleSheet(
            "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 16pt; font-weight: 700;"
        )
        grid.addWidget(QLabel("Electronic Load"), 0, 0)
        grid.addWidget(self._load_state_label, 0, 1)
        grid.addWidget(self._load_readout_label, 0, 2, 1, 4)

        self._load_mode_combo = QComboBox()
        modes = list(self._profile.modes.keys()) if (self._profile and self._profile.modes) else ["CC", "CV", "CR", "CP"]
        self._load_mode_combo.addItems(modes)
        self._load_level_spin = QDoubleSpinBox()
        self._load_level_spin.setDecimals(3)
        self._load_mode_combo.currentTextChanged.connect(self._sync_load_spinbox_limits)
        self._sync_load_spinbox_limits()
        self._load_level_spin.setValue(min(0.5, self._load_level_spin.maximum()))
        _on_edit(self._load_level_spin, lambda: self._load_edited.add("level"))
        self._load_mode_combo.currentTextChanged.connect(self._on_load_mode_chosen)

        apply_btn = QPushButton("Apply")
        apply_btn.setCursor(Qt.PointingHandCursor)
        apply_btn.clicked.connect(self.request_load_apply)
        self._primary_buttons.append(apply_btn)

        self._load_toggle_btn = QPushButton("Input ON")
        self._load_toggle_btn.setCheckable(True)
        self._load_toggle_btn.setCursor(Qt.PointingHandCursor)
        self._load_toggle_btn.clicked.connect(lambda _=False: self.request_load_toggle(True))
        self._pill_buttons.append(self._load_toggle_btn)

        self._load_off_btn = QPushButton("Input OFF")
        self._load_off_btn.setCursor(Qt.PointingHandCursor)
        self._load_off_btn.clicked.connect(lambda _=False: self.request_load_toggle(False))
        self._pill_buttons.append(self._load_off_btn)

        read_btn = QPushButton("Read")
        read_btn.setCursor(Qt.PointingHandCursor)
        read_btn.clicked.connect(self.request_load_read)
        self._pill_buttons.append(read_btn)

        grid.addWidget(QLabel("Mode"), 1, 0)
        grid.addWidget(self._load_mode_combo, 1, 1)
        grid.addWidget(QLabel("Level"), 1, 2)
        grid.addWidget(self._load_level_spin, 1, 3)
        grid.addWidget(apply_btn, 1, 4)
        grid.addWidget(self._load_toggle_btn, 1, 5)
        grid.addWidget(self._load_off_btn, 1, 6)
        grid.addWidget(read_btn, 1, 7)
        parent_layout.addWidget(card)

        safe_row = QHBoxLayout()
        safe_row.addStretch(1)
        self.safe_state_button = QPushButton("Input OFF (Safe State)")
        self.safe_state_button.setMinimumHeight(34)
        self.safe_state_button.setCursor(Qt.PointingHandCursor)
        self.safe_state_button.clicked.connect(self.request_safe_state)
        self._danger_buttons.append(self.safe_state_button)
        safe_row.addWidget(self.safe_state_button)
        parent_layout.addLayout(safe_row)

    @Slot()
    def _sync_load_spinbox_limits(self) -> None:
        if self._load_mode_combo is None or self._load_level_spin is None:
            return
        mode = self._load_mode_combo.currentText().upper()
        limits = (self._profile.limits if self._profile else {}).get(mode) or {}
        max_val = float(limits.get("max", 30.0 if mode == "CC" else 150.0))
        self._load_level_spin.setRange(0.0, max_val)
        self._load_level_spin.setSuffix(_LOAD_UNIT_SUFFIX.get(mode, ""))

    def _on_load_mode_chosen(self, mode: str) -> None:
        """A level belongs to its mode: 2 A is not 2 ohm. Back in the load's own mode its own level is shown."""
        own = self._load_own
        if own is not None and own[0] == mode:
            self._show_load_settings(*own)
            return
        self._load_edited = {"mode"}
        _show_value(self._load_level_spin, 0.0)

    def _show_load_settings(self, mode: str, level: float) -> None:
        self._load_edited = set()
        self._load_mode_combo.blockSignals(True)
        self._load_mode_combo.setCurrentIndex(self._load_mode_combo.findText(mode))
        self._load_mode_combo.blockSignals(False)
        self._load_level_spin.blockSignals(True)
        self._sync_load_spinbox_limits()
        self._load_level_spin.setValue(level)
        self._load_level_spin.blockSignals(False)

    # ---- driver access & priority background queue -----------------------------------------------
    def _ensure_driver_locked(self, *, allow_closed: bool = False) -> ScpiProfileDriver:
        """Acquire or open the driver while `self._driver_lock` is held; refuses once `_closed`, except
        for an OFF or a safe state clicked before the panel closed (`allow_closed`)."""
        if self._closed and not allow_closed:
            raise RuntimeError(f"{self._display_name}: panel is closed")
        if self._driver is not None and self._owns_driver and self._driver.link_lost:
            self._close_driver_locked()             # it is of no further use: connect again
        if self._driver is not None:
            return self._driver
        if self._fake:
            if self._profile is None:
                raise RuntimeError(f"no SCPI profile registered for {self.config.model!r}")
            drv = make_fake_profile_driver(self._profile)
        else:
            inst = REGISTRY.open_driver(
                self.config.model,
                self.config.endpoint,
                options=self.config.options_dict,
                instrument_id=self.config.id,
            )
            if not isinstance(inst, ScpiProfileDriver):
                raise RuntimeError(f"expected ScpiProfileDriver for {self.config.model!r}")
            drv = inst
        if self._closed and not allow_closed:
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"{self._display_name}: panel closed during connect")
        self._driver = drv
        self._control_ended = False                 # that was the earlier connection's
        return self._driver

    def _close_driver_locked(self) -> None:
        if self._driver is not None and self._owns_driver:
            drv, self._driver = self._driver, None
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_with_driver(self, kind: str, op: Callable[[ScpiProfileDriver], Any], channels: tuple[str, ...]) -> Any:
        """On a worker thread. `channels`: what a failed "off" may have left on."""
        switching_off = kind == "off"
        with self._driver_lock:
            drv, failed = None, True
            try:
                drv = self._ensure_driver_locked(allow_closed=switching_off)
                if self._closed and not switching_off:      # closed since: `shutdown` may not have seen this driver
                    raise RuntimeError(f"{self._display_name}: panel is closed")
                if self._pending_safe_state and not switching_off:
                    raise RuntimeError("cancelled by safe state")
                if kind == "change" and self._control_ended:
                    drv.regain_control()
                    self._control_ended = False
                result = op(drv)
                failed = False
                return result
            except ControlEnded:
                self._control_ended = True
                raise
            finally:
                if drv is not None and kind in ("change", "off"):
                    self._let_others_in(drv)
                self._remember_outputs(drv)
                if switching_off and failed and not self._said_off(drv, channels):
                    self._mark_may_be_on(channels)
                self._close_if_done_locked(switching_off)

    @staticmethod
    def _let_others_in(drv: ScpiProfileDriver) -> None:
        try:
            drv.release_control()
        except Exception as exc:  # noqa: BLE001 - the connection is gone, and control with it
            log.info("control not released: %s", exc)

    @staticmethod
    def _said_off(drv: ScpiProfileDriver | None, channels: tuple[str, ...]) -> bool:
        """It did go off, and something after that failed."""
        return drv is not None and all(
            drv.output_state(ch).on is False or (not drv.can_report(ch) and drv.last_command(ch) is False)
            for ch in channels)

    def _mark_may_be_on(self, channels: tuple[str, ...]) -> None:
        """Somebody wanted these off, and they did not get there as far as anybody knows."""
        self._outputs = {ch: out if ch not in channels else dataclasses.replace(
            out, state=dataclasses.replace(out.state, on=None, may_be_on=True)) for ch, out in self._outputs.items()}

    def _close_if_done_locked(self, switching_off: bool) -> None:
        """A waiting OFF or safe state still needs the connection; the last one closes it when it is done."""
        if self._closed and (switching_off or not self._pending_safe_state) and not self._op_queue:
            self._close_driver_locked()

    def _remember_outputs(self, drv: ScpiProfileDriver | None) -> None:
        """On the thread that talked to the instrument: what is now known of each output. Nothing is, without
        a connection, except what it last was. A new connection knows nothing of what an earlier one did."""
        known = {}
        for ch, out in self._outputs.items():
            if drv is not None and (drv.output_state(ch) != OutputState() or drv.last_command(ch) is not None):
                out = _Output(drv.output_state(ch), drv.last_command(ch), drv.can_report(ch))
            if drv is None or drv.link_lost or drv.output_state(ch) == OutputState():
                out = dataclasses.replace(out, state=dataclasses.replace(out.state, on=None))
            known[ch] = out
        self._outputs = known

    def _switch_everything_off(self) -> tuple[list[SafeStateResult], str]:
        """The safe state itself: each output's result, and why any may still be on."""
        with self._driver_lock:
            if self._driver is not None and not self._closed:
                self._driver.refuse_to_switch_on(False)     # what it was refused to has ended
            failed = tuple(self._outputs)
            try:
                results = self._off_through_service()
                if results is not None:
                    if self._driver is not None:
                        self._driver.note_switched_off(results)
                    else:
                        now = time.time()
                        self._outputs = {r.channel: _Output(
                            OutputState(False, now, False) if r.outcome == "confirmed"
                            else OutputState(may_be_on=r.outcome == "failed"),
                            False if r.outcome != "failed" else None, r.outcome != "unconfirmed") for r in results}
                else:
                    results = self._ensure_driver_locked(allow_closed=True).safe_state() or []
                failed = tuple(r.channel for r in results if r.outcome == "failed")
            except SafeStateError as exc:
                results = exc.results
                if not results:
                    return [], str(exc)
                failed = tuple(r.channel for r in results if r.outcome == "failed")
            except Exception as exc:  # noqa: BLE001 - not even connected: nobody knows what the outputs are doing
                return [], str(exc) or type(exc).__name__
            finally:
                if self._driver is not None:
                    self._let_others_in(self._driver)
                    self._remember_outputs(self._driver)
                self._mark_may_be_on(failed)
                self._close_if_done_locked(True)
        return results, "; ".join(f"{r.channel}: {r.detail}" for r in results if r.outcome == "failed")

    def _off_through_service(self) -> list[SafeStateResult] | None:
        if self._fake or not self._owns_driver:
            return None
        driver = self._driver                       # read once: called from two threads
        try:
            return ScpiProfileDriver.emergency_off_through_service(
                self.config.id, model=self.config.model, endpoint=self._endpoint(),
                own=getattr(driver.transport, "client_id", None) if driver is not None else None,
                options=self.config.options_dict)
        except Exception as exc:  # noqa: BLE001 - the panel's own connection is still there to try
            log.warning("%s: safe state through the service failed: %s", self._display_name, exc)
            return None

    def _endpoint(self) -> str | None:
        """As the service calls it."""
        if self._profile is None:
            return self.config.endpoint
        return normal_endpoint(self.config.endpoint, connection=self._profile.connection,
                               default_port=self._profile.default_port)

    def _enqueue(
        self,
        kind: str,
        op: Callable[[ScpiProfileDriver], Any],
        on_done: Callable[[Any, str], None],
        *,
        channels: tuple[str, ...] = (),
        switching: dict[str, str] | None = None,
    ) -> None:
        """`kind` and `switching` as in `_Op`; `channels` as in `_run_with_driver`."""
        if self._closed:
            return
        if kind == "poll":
            if self._pending_safe_state or self._busy or any(queued.kind == "poll" for queued in self._op_queue):
                return
        self._op_queue.append(_Op(kind, lambda: self._run_with_driver(kind, op, channels), on_done, switching or {}))
        self._pump_queue()
        self._paint_outputs()

    @property
    def _switching(self) -> dict[str, str]:
        """The outputs that something clicked and not yet answered may switch on."""
        ops = [*self._op_queue, *([self._running] if self._running is not None else [])]
        return {ch: text for op in ops for ch, text in op.switching.items()}

    def _drop_queued(self, why: str, *, keep: tuple[str, ...] = ()) -> None:
        """Each is answered, so that its buttons go back."""
        dropped = [op for op in self._op_queue if op.kind not in keep]
        kept = [op for op in self._op_queue if op.kind in keep]
        self._op_queue.clear()
        self._op_queue.extend(kept)
        for op in dropped:
            op.on_done(None, why)

    def _pump_queue(self) -> None:
        if self._busy:
            return
        if self._pending_safe_state:
            self._safe_state_running = True
            self._pending_safe_state = False
            fn: Callable[[], Any] = self._switch_everything_off
            on_done: Callable[[Any, str], None] = self._on_safe_state_done
        elif self._op_queue:
            self._running = self._op_queue.popleft()
            fn, on_done = self._running.fn, self._running.on_done
        else:
            return

        self._busy = True
        self._status_label.setText("Working…")
        self._start_task(fn, on_done, self._on_task_finished)

    def _start_task(self, fn: Callable[[], Any], on_done: Callable[[Any, str], None], finished: Any) -> None:
        self._in_flight_count += 1
        token = object()
        task = _ScpiTask(token, fn)
        _IN_FLIGHT.add(task)
        self._active_callbacks[token] = (task, on_done)
        # Connected to a QObject @Slot on `self` so Qt always queues delivery onto the GUI thread.
        task.reports.done.connect(finished, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    @Slot(object, object, str)
    def _on_aside_finished(self, token: object, result: Any, error: str) -> None:
        """Something that did not wait in the queue: see `_aside`."""
        task, on_done = self._active_callbacks.pop(token)
        _IN_FLIGHT.discard(task)
        self._in_flight_count = max(0, self._in_flight_count - 1)
        if not self._closed:
            on_done(result, error)
        if self._in_flight_count == 0:
            self.saves_finished.emit()

    @Slot(object, object, str)
    def _on_task_finished(self, token: object, result: Any, error: str) -> None:
        entry = self._active_callbacks.pop(token, None)
        if entry is not None:
            task, on_done = entry
            _IN_FLIGHT.discard(task)
        else:
            on_done = None
        self._busy = False
        self._in_flight_count = max(0, self._in_flight_count - 1)
        was_safe_state, self._safe_state_running = self._safe_state_running, False
        ended, self._running = self._running, None
        was_off = ended is not None and ended.kind == "off"
        if was_safe_state and not error:
            result, error = result
        if error and self._control_ended:           # clicked before anybody knew of it
            self._drop_queued("cancelled: another program has switched the outputs off", keep=("off",))
        self._paint_outputs()

        if self._closed:
            if was_safe_state:
                self._say_safe_state(result or [], error)
            elif was_off and error:
                self.message.emit(f"{self._display_name}: {error}")
            if self._pending_safe_state or self._op_queue:      # clicked before the panel closed: it still runs
                self._pump_queue()
                return
            with self._driver_lock:
                self._close_driver_locked()
            if self._in_flight_count == 0:
                self.saves_finished.emit()
            return

        if error:
            self._status_label.setText("Error")
            if not was_safe_state:
                self.message.emit(f"{self._display_name}: {error}")
        else:
            self._status_label.setText("Connected" if not self._fake else "Simulated")

        if on_done is not None:
            on_done(result, error)

        if self._in_flight_count == 0 and not self._pending_safe_state and not self._op_queue:
            self.saves_finished.emit()
        self._pump_queue()

    # ---- meter actions ---------------------------------------------------------------------------
    def _select_meter_field(self, field: str) -> None:
        self._selected_field = field
        for name, btn in self._field_buttons.items():
            btn.setChecked(name == field)
        if self._meter_field_label is not None:
            self._meter_field_label.setText(field.upper())

    @Slot()
    def request_set_function(self) -> None:
        if self._func_combo is None:
            return
        fn_name = self._func_combo.currentText()
        self._enqueue(
            "change",
            lambda drv, fn=fn_name: (drv.set_function(fn), fn)[1],
            lambda res, err: self.message.emit(f"{self._display_name}: mode set to {res}") if not err else None,
        )

    @Slot()
    def request_read(self, *, kind: str = "read") -> None:
        field = self._selected_field or "primary"
        self._enqueue(
            kind,
            lambda drv, f=field: (f, drv.read_measurement(f)),
            self._on_meter_read_done,
        )

    def _on_meter_read_done(self, result: Any, error: str) -> None:
        if error or not isinstance(result, tuple) or len(result) != 2:
            return
        field, meas = result
        if not isinstance(meas, Measurement):
            return
        val_text = "OL" if meas.overload else _format_value(meas.value, meas.unit)
        if self._meter_value_label is not None:
            self._meter_value_label.setText(val_text)
        if self._meter_field_label is not None:
            self._meter_field_label.setText(field.upper())
        if self._meter_badge_label is not None:
            self._meter_badge_label.setText("OL" if meas.overload else "OK")
        self._last_summary = f"{field}: {val_text}"
        self.readings_updated.emit({field: (None if meas.overload else meas.value, meas.unit)})

    # ---- PSU actions -----------------------------------------------------------------------------
    def _paint_outputs(self) -> None:
        """Show each output as it is known now."""
        switching = self._switching
        for ch, out in self._outputs.items():
            text = switching.get(ch, out.text)
            if ch == LOAD_INPUT and self._load_state_label is not None:
                label, button, text = self._load_state_label, self._load_toggle_btn, f"INPUT {text}"
            elif ch in self._psu_controls:
                ctrl = self._psu_controls[ch]
                label, button = ctrl["state"], ctrl["toggle"]
            else:
                continue
            label.setText(text)
            label.setToolTip("The instrument has not answered yet." if ch in switching else out.tip)
            if button is not None:
                button.blockSignals(True)
                button.setChecked(out.state.on is True or (not out.reported and out.sent is True))
                button.blockSignals(False)

    @property
    def title(self) -> str:
        return self._display_name

    def outputs_left_on(self) -> list[str]:
        """What is on, or may be, for whoever is about to close the connection: "CH1 is ON"."""
        left, switching = [], self._switching
        for ch, out in self._outputs.items():
            how = "may be ON" if ch in switching else out.left_on
            if how is not None:
                left.append(f"{'the input' if ch == LOAD_INPUT else ch} {how}")
        return left

    def unreported_outputs(self, *, on: bool) -> list[str]:
        """The outputs that were last switched on (or may be on), or off, and cannot report it: "CH3"."""
        return [ch for ch, out in self._outputs.items()
                if not out.reported and (out.left_on is not None if on else out.sent is False)]

    def switching_off(self) -> bool:
        """An OFF or a safe state was clicked and has not been answered."""
        ops = [*self._op_queue, *([self._running] if self._running is not None else [])]
        return self._pending_safe_state or self._safe_state_running or any(op.kind == "off" for op in ops)

    def _switch(self, ch: str, on: bool, op: Callable[[ScpiProfileDriver], Any],
                on_done: Callable[[Any, str], None]) -> None:
        if on:
            self._enqueue("change", op, on_done, switching={ch: "SWITCHING ON…"})
        else:
            self._enqueue("off", op, on_done, channels=(ch,))

    def _reports_settings(self, *commands: str) -> bool:
        return self._profile is not None and all(
            (spec := self._profile.commands.get(name)) is not None and spec.query for name in commands)

    def request_psu_apply(self, ch: str) -> None:
        """Send what the person has set. A box they have not touched holds the supply's own setting, or, if that has
        not been read yet, a value that nobody chose."""
        ctrl = self._psu_controls[ch]
        boxes = ("v_spin", "i_spin")
        if not ctrl["known"] and ctrl["edited"] != set(boxes):
            if not self._reports_settings("set_voltage", "set_current"):
                self.message.emit(f"{self._display_name}: {ch} cannot report its settings. Enter both the voltage and "
                                  "the current, then click Apply again.")
                return
            self.message.emit(f"{self._display_name}: reading {ch}'s settings first. Check them, then click "
                              "Apply again.")
            self.request_psu_read(ch)
            return
        sent = {box: float(ctrl[box].value()) for box in boxes if box in (ctrl["edited"] or boxes)}

        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            drv.apply_output(ch, volts=sent.get("v_spin"), amps=sent.get("i_spin"))
            return {ch: drv.read_output(ch)}

        def done(result: Any, error: str) -> None:
            if not error:
                ctrl["edited"] -= {box for box, value in sent.items() if ctrl[box].value() == value}
            self._on_psu_done(ch, result, error)

        self._enqueue("change", _do, done)

    def request_psu_output(self, ch: str, enabled: bool) -> None:
        measured = "readout" in self._psu_controls[ch]

        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            drv.set_output(ch, enabled)
            return {ch: drv.read_output(ch)} if measured else {}

        self._switch(ch, enabled, _do, lambda res, err: self._on_psu_done(ch, res, err))

    def request_psu_read(self, ch: str | None = None, *, kind: str = "read") -> None:
        channels = [ch] if ch is not None else [c for c, ctrl in self._psu_controls.items() if "readout" in ctrl]

        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            return {c: drv.read_output(c) for c in channels}

        self._enqueue(kind, _do, lambda res, err, c=ch: self._on_psu_done(c, res, err))

    def _on_psu_done(self, ch: str | None, result: Any, error: str) -> None:
        emitted: dict[str, tuple[float | None, str | None]] = {}
        if error:
            # the last readings are not this moment's: an old voltage next to an output would be taken for one
            for chan in ([ch] if ch is not None else list(self._psu_controls)):
                ctrl = self._psu_controls[chan]
                if "readout" in ctrl:
                    ctrl["known"] = False
                    ctrl["readout"].setText("– V   – A   – W")
                    emitted[f"{chan}.voltage"] = (None, "V")
                    emitted[f"{chan}.current"] = (None, "A")
                    self._last_summary = "no reading"
            if emitted and not self._closed:
                self.readings_updated.emit(emitted)
            return
        if not isinstance(result, dict):
            return
        summaries: list[str] = []
        for chan, reading in result.items():
            ctrl = self._psu_controls.get(chan)
            if not isinstance(reading, PowerReading) or ctrl is None:
                continue
            v_txt = _format_value(reading.voltage_v, "V")
            i_txt = _format_value(reading.current_a, "A")
            p_txt = _format_value(reading.power_w, "W")
            ctrl["readout"].setText(f"{v_txt}   {i_txt}   {p_txt}")
            summaries.append(f"{chan}: {self._outputs.get(chan, _Output()).text} {v_txt} {i_txt}")
            emitted[f"{chan}.voltage"] = (reading.voltage_v, "V")
            emitted[f"{chan}.current"] = (reading.current_a, "A")
            own = {"v_spin": reading.voltage_set_v, "i_spin": reading.current_set_a}
            ctrl["known"] = None not in own.values()
            for box, value in own.items():
                if value is not None and box not in ctrl["edited"]:
                    _show_value(ctrl[box], value)
        if summaries:
            self._last_summary = " | ".join(summaries)
        if emitted:
            self.readings_updated.emit(emitted)

    # ---- Electronic load actions -----------------------------------------------------------------
    def request_load_apply(self) -> None:
        if self._load_mode_combo is None or self._load_level_spin is None:
            return
        mode = self._load_mode_combo.currentText()
        if "mode" in self._load_edited and "level" not in self._load_edited:
            self.message.emit(f"{self._display_name}: enter the level for {mode} too, then click Apply again.")
            return
        if self._load_own is None and "mode" not in self._load_edited:
            self.message.emit(f"{self._display_name}: reading the load's settings first. Check them, then click "
                              "Apply again.")
            self.request_load_read()
            return
        level = float(self._load_level_spin.value())

        def _do(drv: ScpiProfileDriver) -> Any:
            drv.apply_input(mode=mode, level=level)
            return drv.read_input()

        def done(result: Any, error: str) -> None:
            if not error and (self._load_mode_combo.currentText(), self._load_level_spin.value()) == (mode, level):
                self._load_edited = set()
            self._on_load_done(result, error)

        # a live load may go off for this and on again
        off = self._outputs.get(LOAD_INPUT, _Output()).state.on is False
        self._enqueue("change", _do, done, switching={} if off else {LOAD_INPUT: "CHANGING…"})

    def request_load_toggle(self, checked: bool) -> None:
        def _do(drv: ScpiProfileDriver) -> Any:
            drv.set_input(checked)
            return drv.read_input()

        self._switch(LOAD_INPUT, checked, _do, self._on_load_done)

    def request_load_read(self, *, kind: str = "read") -> None:
        self._enqueue(kind, lambda drv: drv.read_input(), self._on_load_done)

    def _on_load_done(self, result: Any, error: str) -> None:
        reading = result if isinstance(result, LoadReading) and not error else LoadReading(None, None)
        v_txt = _format_value(reading.voltage_v, "V")
        i_txt = _format_value(reading.current_a, "A")
        p_txt = _format_value(reading.power_w, "W")
        if self._load_readout_label is not None:
            self._load_readout_label.setText("– V   – A   – W" if error else f"{v_txt}   {i_txt}   {p_txt}")
        state = self._outputs.get(LOAD_INPUT, _Output()).text
        self._last_summary = "no reading" if error else f"{state} {v_txt} {i_txt} {p_txt}"
        if self._load_mode_combo is not None:
            self._load_own = None
            if reading.level_set is not None and self._load_mode_combo.findText(reading.mode) >= 0:
                self._load_own = (reading.mode, reading.level_set)
                # a level that was entered for a mode which the load is not in, and which nobody chose, goes
                if "mode" not in self._load_edited and (
                        not self._load_edited or self._load_mode_combo.currentText() != reading.mode):
                    self._show_load_settings(*self._load_own)
        if not self._closed:
            self.readings_updated.emit({
                "voltage": (reading.voltage_v, "V"),
                "current": (reading.current_a, "A"),
                "power": (reading.power_w, "W"),
            })

    @Slot()
    def request_safe_state(self) -> None:
        """Priority fail-safe stop: cancels ALL queued ops (including queued Output ON/Apply) so nothing
        can re-enable outputs after safe_state() runs (B1), and never drops the click (C1)."""
        if self._poll_timer.isActive():
            self._resume_polling_after_safe = True
            self._poll_timer.stop()
        # Cancel EVERY queued operation so a previously queued Output ON / Apply / Level cannot run
        # after safe_state() completes, and invoke each callback with an error so toggle buttons revert.
        self._drop_queued("cancelled by safe state")
        self._pending_safe_state = True
        if self._busy:
            # What is running may be about to switch on, or may wait behind another program that holds the
            # instrument. It is refused the first, and the second does not hold the outputs up: they go off
            # now, and the safe state proper, which reports, follows once it has ended.
            driver = self._driver
            if driver is not None:
                driver.refuse_to_switch_on(True)
            threading.Thread(target=self._off_through_service, name="scpi-safe-state", daemon=True).start()
        self._pump_queue()
        self._paint_outputs()

    def _on_safe_state_done(self, results: Any, error: str) -> None:
        should_resume = self._resume_polling_after_safe
        self._resume_polling_after_safe = False
        self._say_safe_state(results or [], error)
        if should_resume and not self._closed:
            self._poll_timer.start()

    def _say_safe_state(self, results: list[SafeStateResult], error: str) -> None:
        if error:
            self.message.emit(f"{self._display_name}: SAFE STATE FAILED, outputs may still be ON. {error}")
            return
        by_outcome = {outcome: ", ".join(r.channel for r in results if r.outcome == outcome)
                      for outcome in ("confirmed", "unconfirmed")}
        parts = []
        if by_outcome["confirmed"]:
            parts.append(f"{by_outcome['confirmed']} confirmed OFF")
        if by_outcome["unconfirmed"]:
            parts.append(f"{by_outcome['unconfirmed']} sent OFF (the instrument cannot report it)")
        self.message.emit(f"{self._display_name}: safe state: {'; '.join(parts) or 'OFF sent'}")

    # ---- the program that controls or holds the instrument ------------------------------------------
    def ask_release(self) -> None:
        def done(result: Any, error: str) -> None:
            if error:
                self.message.emit(f"{self._display_name}: {error}")
                return
            who, asked = result
            self.message.emit(f"{self._display_name}: " + (
                "no other program uses it" if who is None else f"asked {who} to let go" if asked else
                f"{who} does not listen for release requests. Override takes the instrument from it."))

        self._aside(self._ask_release_now, done)

    def override(self) -> None:
        def done(ended: Any, error: str) -> None:
            if error:
                self.message.emit(f"{self._display_name}: {error}")
            elif ended:
                self.message.emit(f"{self._display_name}: taken from {ended.get('name', '?')} "
                                  f"(PID {ended.get('pid', '?')})")

        self._aside(self._override_now, done)

    def _aside(self, fn: Callable[[], Any], on_done: Callable[[Any, str], None]) -> None:
        """Not in the queue: what is running there may wait for the very program this is about."""
        if not self._closed:
            self._start_task(fn, on_done, self._on_aside_finished)

    @contextlib.contextmanager
    def _service_connection(self):
        from ..service import launch
        from ..service.client import RemoteTransport

        found = launch.service_entry(self.config.id, model=self.config.model, endpoint=self._endpoint())
        if found is None:
            raise RuntimeError("no other program uses it through the MetriDeck service")
        link = RemoteTransport.connect(found[0], kind="gui", name="MetriDeck", share=True, protocol=2,
                                       instrument=self.config.id,
                                       expect={"model": self.config.model, "endpoint": self._endpoint()})
        try:
            yield link, found[1]
        finally:
            link.close()

    def _ask_release_now(self) -> tuple[str | None, bool]:
        with self._service_connection() as (link, entry):
            other = entry.get("holder") or entry.get("controller")
            return None if other is None else str(other.get("name", "?")), link.ask_release()

    def _override_now(self) -> dict | None:
        with self._service_connection() as (link, _entry):
            ended = link.override()
            link.release()
            return ended

    # ---- polling & lifecycle ---------------------------------------------------------------------
    def start_polling(self, interval_s: float = 1.0) -> None:
        if self._closed:
            return
        self._poll_timer.setInterval(max(250, int(interval_s * 1000)))
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def stop_polling(self) -> None:
        self._poll_timer.stop()

    def stop_live(self) -> None:
        self.stop_polling()

    @Slot()
    def _on_poll_tick(self) -> None:
        if self._closed or self._pending_safe_state:
            return
        if "power_stimulus" in self._capabilities and self._psu_controls:
            # Poll ALL PSU channels so every watch tile stays up to date (M13).
            self.request_psu_read(None, kind="poll")
        elif "electronic_load" in self._capabilities:
            self.request_load_read(kind="poll")
        else:
            self.request_read(kind="poll")

    def capture_in_progress(self) -> bool:
        return False

    def saves_pending(self) -> bool:
        return self._in_flight_count > 0

    def bench_summary(self) -> str:
        return self._last_summary

    def set_status(self, public: dict | None, me_pid: int) -> None:
        if public is None:
            return
        sv = instrument_view(public, me_pid)
        self._status_text = sv.text
        if not self._busy:
            self._status_label.setText(sv.text or "Ready")

    def shutdown(self) -> bool:
        """Stop polling, drop queued operations and close the connection. False: work is still in flight.

        An Output OFF or a safe state that was already clicked is never dropped: it runs first, then closes the
        connection."""
        self._closed = True
        self._poll_timer.stop()
        offs = [op for op in self._op_queue if op.kind == "off"]
        self._op_queue.clear()
        self._op_queue.extend(offs)
        driver = self._driver
        if driver is not None and self._owns_driver:
            driver.refuse_to_switch_on(True)        # nobody would be there to see it
        if self.switching_off():
            return False
        # Non-blocking lock acquire so closing the window never freezes the GUI thread; if a worker
        # task currently holds `_driver_lock`, its `finally` sees `_closed` and closes `_driver`.
        if self._driver_lock.acquire(blocking=False):
            try:
                self._close_driver_locked()
            finally:
                self._driver_lock.release()
        return self._in_flight_count == 0

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        card_bg = "#232730" if dark else "#ffffff"
        card_border = "#323744" if dark else "#cfd5df"
        badge_bg = "#2b303c" if dark else "#edf0f5"
        badge_fg = "#c4cad6" if dark else "#3b4252"
        warn_bg = "#3c311e" if dark else "#fef4e0"
        warn_fg = "#f0c36d" if dark else "#8a5a00"
        pill_bg = "#262b35" if dark else "#f2f4f8"
        pill_fg = "#d7dce6" if dark else "#222733"
        pill_border = "#3a4050" if dark else "#cfd5df"
        pill_checked_bg = "#242d3e" if dark else "#e8f1fc"
        pill_checked_border = "#3b82f6" if dark else "#1f6fbf"

        for card in self._cards:
            card.setStyleSheet(
                f"#scpiCard {{ background-color: {card_bg}; border: 1px solid {card_border}; border-radius: 7px; }}"
            )
        self._endpoint_badge.setStyleSheet(
            f"background: {badge_bg}; color: {badge_fg}; border-radius: 4px; padding: 2px 7px; font-size: 9pt;"
        )
        if self._untested_badge is not None:
            self._untested_badge.setStyleSheet(
                f"background: {warn_bg}; color: {warn_fg}; border-radius: 4px; padding: 2px 7px; font-size: 9pt;"
            )
        self._status_label.setStyleSheet(f"color: {colours.muted(dark)};")

        for btn in self._primary_buttons:
            btn.setStyleSheet(capture_style(dark))
        for btn in self._pill_buttons:
            btn.setStyleSheet(
                f"QPushButton {{ background: {pill_bg}; color: {pill_fg}; border: 1px solid {pill_border}; "
                f"border-radius: 5px; padding: 4px 10px; }}"
                f"QPushButton:checked {{ background: {pill_checked_bg}; border: 1px solid {pill_checked_border}; "
                f"font-weight: 600; }}"
            )
        for btn in self._danger_buttons:
            btn.setStyleSheet(
                "QPushButton { background: #c93b3b; color: #ffffff; border: 1px solid #a82d2d; "
                "border-radius: 6px; padding: 6px 14px; font-weight: 600; }"
                "QPushButton:hover { background: #dc4646; }"
                "QPushButton:pressed { background: #a82d2d; }"
            )
