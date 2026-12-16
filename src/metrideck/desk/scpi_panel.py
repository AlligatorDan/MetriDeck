"""Generic Desk panel for declarative YAML SCPI instruments (DMMs, PSUs, electronic loads).

Follows `docs/design-system.md`:
- Elevated surface cards (`#232730` dark / `#ffffff` light) with 1px hairline borders
- Primary blue CTA (`capture_style(dark)`) for Read / Apply actions
- Prominent danger `All Outputs OFF (Safe State)` button for `power_stimulus` and `electronic_load`
- All transport I/O runs off the GUI thread on `QThreadPool.globalInstance()`, serialized through a
  priority queue so Safe State and user commands are NEVER dropped by background polling, guarded by
  a per-panel lock so `shutdown()` never races or leaks a socket/COM port, and marshaled back to the
  GUI thread via a QObject `@Slot`.
"""
from __future__ import annotations

import logging
import threading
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
from ..drivers.protocols import Measurement, PowerReading
from ..drivers.scpi_profile import ScpiProfile, ScpiProfileDriver, make_fake_profile_driver
from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig
from ..units import format_eng
from . import colours
from .capture_tab import capture_style
from .status import instrument_view

log = logging.getLogger(__name__)

_IN_FLIGHT: set[QRunnable] = set()
_LOAD_UNIT_SUFFIX: dict[str, str] = {"CC": " A", "CV": " V", "CR": " Ω", "CP": " W"}


def _format_value(value: float | None, unit: str | None) -> str:
    if value is None:
        return "–"
    u = (unit or "").strip()
    if u in ("V", "A", "W", "Hz", "F", "H", "s", "Ohm", "Ω"):
        return format_eng(float(value), "Ω" if u == "Ohm" else u, 4)
    if u:
        return f"{float(value):.4g} {u}"
    return f"{float(value):.4g}"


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
        self._pending_safe_state = False
        self._resume_polling_after_safe = False
        self._op_queue: deque[tuple[str, Callable[[], Any], Callable[[Any, str], None]]] = deque()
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
        self._psu_known_on: dict[str, bool] = {}
        self.safe_state_button: QPushButton | None = None

        # Electronic load widgets
        self._load_mode_combo: QComboBox | None = None
        self._load_level_spin: QDoubleSpinBox | None = None
        self._load_readout_label: QLabel | None = None
        self._load_state_label: QLabel | None = None
        self._load_toggle_btn: QPushButton | None = None
        self._load_input_on = False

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
            state_label = QLabel("OFF")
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
            toggle_btn.clicked.connect(lambda checked, c=ch: self.request_psu_output(c, checked))
            self._pill_buttons.append(toggle_btn)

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
            grid.addWidget(read_btn, 1, 6)

            self._psu_known_on[ch] = False
            self._psu_controls[ch] = {
                "state": state_label,
                "readout": readout_label,
                "v_spin": v_spin,
                "i_spin": i_spin,
                "apply": apply_btn,
                "toggle": toggle_btn,
                "read": read_btn,
            }
            parent_layout.addWidget(card)

        safe_row = QHBoxLayout()
        safe_row.addStretch(1)
        self.safe_state_button = QPushButton("All Outputs OFF (Safe State)")
        self.safe_state_button.setMinimumHeight(34)
        self.safe_state_button.setCursor(Qt.PointingHandCursor)
        self.safe_state_button.clicked.connect(self.request_safe_state)
        self._danger_buttons.append(self.safe_state_button)
        safe_row.addWidget(self.safe_state_button)
        parent_layout.addLayout(safe_row)

    def _build_load_section(self, parent_layout: QVBoxLayout) -> None:
        card = self._make_card()
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self._load_state_label = QLabel("INPUT OFF")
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

        apply_btn = QPushButton("Apply")
        apply_btn.setCursor(Qt.PointingHandCursor)
        apply_btn.clicked.connect(self.request_load_apply)
        self._primary_buttons.append(apply_btn)

        self._load_toggle_btn = QPushButton("Input ON")
        self._load_toggle_btn.setCheckable(True)
        self._load_toggle_btn.setCursor(Qt.PointingHandCursor)
        self._load_toggle_btn.clicked.connect(self.request_load_toggle)
        self._pill_buttons.append(self._load_toggle_btn)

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
        grid.addWidget(read_btn, 1, 6)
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

    # ---- driver access & priority background queue -----------------------------------------------
    def _ensure_driver_locked(self) -> ScpiProfileDriver:
        """Acquire or open the driver while `self._driver_lock` is held; refuses once `_closed`."""
        if self._closed:
            raise RuntimeError(f"{self._display_name}: panel is closed")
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
        if self._closed:
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"{self._display_name}: panel closed during connect")
        self._driver = drv
        return self._driver

    def _close_driver_locked(self) -> None:
        if self._driver is not None and self._owns_driver:
            drv, self._driver = self._driver, None
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_with_driver(self, op: Callable[[ScpiProfileDriver], Any]) -> Any:
        with self._driver_lock:
            drv = self._ensure_driver_locked()
            try:
                return op(drv)
            finally:
                if self._closed:
                    self._close_driver_locked()

    def _enqueue(
        self,
        kind: str,
        op: Callable[[ScpiProfileDriver], Any],
        on_done: Callable[[Any, str], None],
    ) -> None:
        if self._closed:
            return
        if kind == "poll":
            if self._pending_safe_state or self._busy or any(k == "poll" for k, _, _ in self._op_queue):
                return
        self._op_queue.append((kind, lambda: self._run_with_driver(op), on_done))
        self._pump_queue()

    def _pump_queue(self) -> None:
        if self._busy:
            return
        if self._closed and not self._pending_safe_state:
            self._op_queue.clear()
            return

        if self._pending_safe_state:
            self._pending_safe_state = False

            def _run_safe() -> str:
                return self._run_with_driver(lambda drv: (drv.safe_state(), "safe")[1])

            fn: Callable[[], Any] = _run_safe
            on_done: Callable[[Any, str], None] = self._on_safe_state_done
        elif self._op_queue:
            _kind, fn, on_done = self._op_queue.popleft()
        else:
            return

        self._busy = True
        self._in_flight_count += 1
        self._status_label.setText("Working…")
        token = object()
        task = _ScpiTask(token, fn)
        _IN_FLIGHT.add(task)
        self._active_callbacks[token] = (task, on_done)
        # Connected to a QObject @Slot on `self` so Qt always queues delivery onto the GUI thread.
        task.reports.done.connect(self._on_task_finished, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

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

        if self._closed:
            with self._driver_lock:
                self._close_driver_locked()
            if self._in_flight_count == 0:
                self.saves_finished.emit()
            return

        if error:
            self._status_label.setText("Error")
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
            "user",
            lambda drv, fn=fn_name: (drv.set_function(fn), fn)[1],
            lambda res, err: self.message.emit(f"{self._display_name}: mode set to {res}") if not err else None,
        )

    @Slot()
    def request_read(self, *, kind: str = "user") -> None:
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
    def _paint_psu_toggle(self, ch: str, on: bool) -> None:
        ctrl = self._psu_controls.get(ch)
        if ctrl is None:
            return
        ctrl["state"].setText("ON" if on else "OFF")
        ctrl["toggle"].blockSignals(True)
        ctrl["toggle"].setChecked(on)
        ctrl["toggle"].setText("Output OFF" if on else "Output ON")
        ctrl["toggle"].blockSignals(False)

    def request_psu_apply(self, ch: str) -> None:
        ctrl = self._psu_controls[ch]
        voltage = float(ctrl["v_spin"].value())
        current = float(ctrl["i_spin"].value())

        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            drv.set_voltage(ch, voltage)
            drv.set_current(ch, current)
            return {ch: drv.read_output(ch)}

        self._enqueue("user", _do, lambda res, err, c=ch: self._on_psu_done(c, res, err))

    def request_psu_output(self, ch: str, enabled: bool) -> None:
        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            drv.set_output(ch, enabled)
            return {ch: drv.read_output(ch)}

        self._enqueue("user", _do, lambda res, err, c=ch: self._on_psu_done(c, res, err))

    def request_psu_read(self, ch: str | None = None, *, kind: str = "user") -> None:
        channels = [ch] if ch is not None else list(self._psu_controls.keys())

        def _do(drv: ScpiProfileDriver) -> dict[str, PowerReading]:
            return {c: drv.read_output(c) for c in channels}

        self._enqueue(kind, _do, lambda res, err, c=ch: self._on_psu_done(c, res, err))

    def _on_psu_done(self, ch: str | None, result: Any, error: str) -> None:
        if error:
            # Revert toggle button back to last known hardware state so UI never lies (C1).
            if ch is not None and ch in self._psu_known_on:
                self._paint_psu_toggle(ch, self._psu_known_on[ch])
            return
        if not isinstance(result, dict):
            return
        emitted: dict[str, tuple[float | None, str | None]] = {}
        summaries: list[str] = []
        for chan, reading in result.items():
            if not isinstance(reading, PowerReading):
                continue
            ctrl = self._psu_controls.get(chan)
            if ctrl is None:
                continue
            on = bool(reading.output_on) if reading.output_on is not None else self._psu_known_on.get(chan, False)
            self._psu_known_on[chan] = on
            self._paint_psu_toggle(chan, on)
            v_txt = _format_value(reading.voltage_v, "V")
            i_txt = _format_value(reading.current_a, "A")
            p_txt = _format_value(reading.power_w, "W")
            ctrl["readout"].setText(f"{v_txt}   {i_txt}   {p_txt}")
            summaries.append(f"{chan}: {'ON' if on else 'OFF'} {v_txt} {i_txt}")
            emitted[f"{chan}.voltage"] = (reading.voltage_v, "V")
            emitted[f"{chan}.current"] = (reading.current_a, "A")
        if summaries:
            self._last_summary = " | ".join(summaries)
        if emitted:
            self.readings_updated.emit(emitted)

    # ---- Electronic load actions -----------------------------------------------------------------
    def _paint_load_toggle(self, on: bool) -> None:
        if self._load_state_label is not None:
            self._load_state_label.setText("INPUT ON" if on else "INPUT OFF")
        if self._load_toggle_btn is not None:
            self._load_toggle_btn.blockSignals(True)
            self._load_toggle_btn.setChecked(on)
            self._load_toggle_btn.setText("Input OFF" if on else "Input ON")
            self._load_toggle_btn.blockSignals(False)

    def request_load_apply(self) -> None:
        mode = self._load_mode_combo.currentText() if self._load_mode_combo else "CC"
        level = float(self._load_level_spin.value()) if self._load_level_spin else 0.0

        def _do(drv: ScpiProfileDriver) -> Any:
            drv.set_mode(mode)
            drv.set_level(level, mode=mode)
            return drv.read_input()

        self._enqueue("user", _do, self._on_load_done)

    def request_load_toggle(self, checked: bool) -> None:
        def _do(drv: ScpiProfileDriver) -> Any:
            drv.set_input(checked)
            return drv.read_input()

        self._enqueue("user", _do, self._on_load_done)

    def request_load_read(self, *, kind: str = "user") -> None:
        self._enqueue(kind, lambda drv: drv.read_input(), self._on_load_done)

    def _on_load_done(self, result: Any, error: str) -> None:
        if error:
            self._paint_load_toggle(self._load_input_on)
            return
        if result is None:
            return
        on = bool(getattr(result, "input_on", False))
        self._load_input_on = on
        self._paint_load_toggle(on)
        v_txt = _format_value(getattr(result, "voltage_v", None), "V")
        i_txt = _format_value(getattr(result, "current_a", None), "A")
        p_txt = _format_value(getattr(result, "power_w", None), "W")
        if self._load_readout_label is not None:
            self._load_readout_label.setText(f"{v_txt}   {i_txt}   {p_txt}")
        self._last_summary = f"{'ON' if on else 'OFF'} {v_txt} {i_txt} {p_txt}"
        self.readings_updated.emit(
            {
                "voltage": (getattr(result, "voltage_v", None), "V"),
                "current": (getattr(result, "current_a", None), "A"),
                "power": (getattr(result, "power_w", None), "W"),
            }
        )

    @Slot()
    def request_safe_state(self) -> None:
        """Priority fail-safe stop: cancels ALL queued ops (including queued Output ON/Apply) so nothing
        can re-enable outputs after safe_state() runs (B1), and never drops the click (C1)."""
        if self._poll_timer.isActive():
            self._resume_polling_after_safe = True
            self._poll_timer.stop()
        # Cancel EVERY queued operation so a previously queued Output ON / Apply / Level cannot run
        # after safe_state() completes, and invoke each callback with an error so toggle buttons revert.
        dropped = list(self._op_queue)
        self._op_queue.clear()
        for _kind, _fn, on_done in dropped:
            on_done(None, "cancelled by safe state")
        self._pending_safe_state = True
        self._pump_queue()

    def _on_safe_state_done(self, _res: Any, error: str) -> None:
        should_resume = self._resume_polling_after_safe
        self._resume_polling_after_safe = False
        if not error:
            for ch in self._psu_controls:
                self._psu_known_on[ch] = False
                self._paint_psu_toggle(ch, False)
            if self._load_state_label is not None:
                self._load_input_on = False
                self._paint_load_toggle(False)
            self.message.emit(f"{self._display_name}: outputs turned OFF (safe state)")
        if should_resume and not self._closed:
            self._poll_timer.start()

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
        self._closed = True
        self._poll_timer.stop()
        self._op_queue.clear()
        self._pending_safe_state = False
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
