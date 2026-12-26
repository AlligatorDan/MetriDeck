"""Generic Desk panel for declarative YAML SCPI instruments (DMMs, PSUs, electronic loads).

Follows `docs/design-system.md`:
- Elevated surface cards (`#232730` dark / `#ffffff` light) with 1px hairline borders
- Primary blue CTA (`capture_style(dark)`) for a meter's Read
- A supply or load is one card: in its head Read and the danger button `All outputs OFF (Safe State)`, then one row for
  each output (`row_of`). Whatever a row says, what it measures and its settings stay in the same columns.
- All transport I/O runs off the GUI thread on `QThreadPool.globalInstance()`, serialized through a
  priority queue so Safe State and user commands are NEVER dropped by background polling, guarded by
  a per-panel lock so `shutdown()` never races or leaks a socket/COM port, and marshaled back to the
  GUI thread via a QObject `@Slot`.
- A supply or load is shown as its output engine (in the service) last reported it: ON or OFF only as the
  instrument said, UNKNOWN otherwise, and an output that cannot report itself by what was last sent to it. Output
  OFF and Safe State are one click away in every state.
- Every click is a decision on what was shown: it carries the engine's epoch of that view, so if anything that
  matters changed since (somebody's OFF, a Safe State, a change of control), it is refused and the person looks
  again. One program at a time may change it; the panel lets go after each change, unless it left something on.
- After a Safe State nothing is switched on or changed until somebody enables it again (`Enable outputs again`).
  An output that cannot report itself needs a person's word (`Confirm OFF`) once OFF was sent to it.
- Closing: `fence()` refuses new changes, `assess()` looks again at every output, and the window asks.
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

from PySide6.QtCore import QEvent, QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..drivers.loader import REGISTRY
from ..drivers.protocols import Measurement, PowerReading, SafeStateResult
from ..drivers.scpi_profile import LOAD_INPUT, ScpiProfile, ScpiProfileDriver, make_fake_profile_driver
from ..errors import ControlEnded, SafeStateError, StaleDecision
from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig, normal_endpoint
from ..outputs.driver import OutputDriver
from ..outputs.engine import Auth, EngineStatus, OutputView
from ..outputs.wire import status_from
from ..units import format_eng
from . import colours
from .capture_tab import capture_style
from .engine_tracker import EngineTracker
from .status import instrument_view

log = logging.getLogger(__name__)

_IN_FLIGHT: set[QRunnable] = set()
_URGENT_POOL: QThreadPool | None = None


def urgent_pool() -> QThreadPool:
    """Threads for Safe State alone: never waiting behind other panels' work in the global pool."""
    global _URGENT_POOL
    if _URGENT_POOL is None:
        _URGENT_POOL = QThreadPool()
        _URGENT_POOL.setMaxThreadCount(4)
    return _URGENT_POOL


_BOX_WIDTH = 104        # of a setting: the same in every row
_LOAD_UNIT_SUFFIX: dict[str, str] = {"CC": " A", "CV": " V", "CR": " Ω", "CP": " W"}


def _may_be_on(v: OutputView) -> bool:
    if v.state != "unknown":
        return v.state == "on"
    return bool(v.last_command or v.needs_off or v.uncertain)


def _needs_word(v: OutputView) -> bool:
    """Only a person can tell (it cannot report itself, or its report contradicted an ON), OFF was sent, and
    somebody still answers for it or the OFF is not confirmed (as after a Safe State): a person has to look."""
    return (v.needs_word() and v.last_command is False and not v.uncertain
            and (v.responsible is not None or v.needs_off))


def _override_text(result: Any, who: str) -> str:
    """What an override did, output by output: control only follows once all of it is confirmed off."""
    said = {"confirmed": "switched off", "unconfirmed": "sent OFF (look at it, then click Confirm OFF)",
            "failed": "may still be ON"}
    parts = [f"{r.channel} {said.get(r.outcome, r.outcome)}" for r in getattr(result, "results", ())]
    done = "; ".join(parts)
    if getattr(result, "granted", True):
        return f"taken from {who}" + (f": {done}" if done else "")
    still = ", ".join(getattr(result, "open", ()))
    if not still:
        return f"NOT taken from {who}: {getattr(result, 'why', '') or 'look again'}" + (f"; {done}" if done else "")
    return (f"NOT taken from {who}: {done or 'nothing could be switched off'}. {still} must be confirmed off "
            "first; until then nobody can change it")


def _who(v: OutputView) -> str:
    return f"{v.responsible} (PID {v.responsible_pid})" if v.responsible_pid else str(v.responsible)


@dataclasses.dataclass(frozen=True)
class _Output:
    """One output as the panel shows it: the engine's view of it at the last look (None: never looked), and
    whether that look is still current (`stale`: the connection to the service has gone since)."""

    view: OutputView | None = None
    seen_at: float | None = None
    stale: bool = False
    incarnation: str | None = None      # of the engine it was seen on

    @property
    def text(self) -> str:
        v = self.view
        if v is None:
            return "UNKNOWN"
        if self.stale:
            return f"UNKNOWN (was {v.state.upper()} at {self._clock})" if v.state != "unknown" else "UNKNOWN"
        if not v.reportable:
            if v.uncertain:
                return "UNKNOWN (may be ON)"
            if v.last_command is None:
                return "UNKNOWN"
            if v.last_command:
                return "UNKNOWN (ON sent)"
            return "UNKNOWN (OFF sent: look at it)" if _needs_word(v) else "UNKNOWN (OFF sent)"
        if v.state != "unknown":
            return v.state.upper()
        if _needs_word(v):
            return "UNKNOWN (OFF sent: look at it)"
        return "UNKNOWN (may be ON)" if _may_be_on(v) else "UNKNOWN"

    @property
    def tip(self) -> str:
        v = self.view
        if v is None:
            return "Nothing has been read from the instrument yet. It may be on."
        if self.stale:
            return "The connection to the instrument's service has gone: this is what was last known."
        if not v.reportable:
            return ("This output cannot report itself: this is the last command sent to it."
                    + (" Look at the instrument, then click Confirm OFF." if _needs_word(v) else ""))
        if _needs_word(v):
            return ("It read OFF while an ON was on its way, so its own report is no proof that it is off. Look "
                    "at the instrument, then click Confirm OFF.")
        if v.state == "unknown":
            return "The instrument has not said what this output is doing. It may be on."
        by = ""
        if v.state == "on" and v.responsible:       # (it may only have tried to switch it off)
            by = (f" {_who(v)} answers for it: an OFF of it is not confirmed." if v.needs_off else
                  f" Switched on by {_who(v)}.")
        return f"Reported by the instrument at {self._clock}.{by}"

    @property
    def shown_on(self) -> bool:
        v = self.view
        return v is not None and not self.stale and (v.state == "on" or (not v.reportable and v.last_command is True))

    @property
    def shown_off(self) -> bool:
        """Only what the instrument has said itself: an OFF that was sent is no proof."""
        v = self.view
        return v is not None and not self.stale and v.reportable and v.state == "off"

    @property
    def left_on(self) -> str | None:
        """"is ON", "may be ON", "OFF sent, not confirmed" or None. What was never on as far as anybody knows is not
        reported."""
        v = self.view
        if v is None:
            return None
        if self.shown_on:
            return "is ON"
        if self.stale:
            return "may be ON (it can no longer be looked at)"
        if _needs_word(v):
            return "OFF sent, not confirmed"
        return "may be ON" if _may_be_on(v) else None

    @property
    def _clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.seen_at))


@dataclasses.dataclass(frozen=True)
class _Op:
    """Something to do with the instrument. `kind`: "read" and "change" (both a person's click), "poll" (dropped
    while anything else is going on) or "off" (runs even if the panel is closed meanwhile)."""

    kind: str
    fn: Callable[[], Any]
    on_done: Callable[[Any, str], None]
    switching: dict[str, str] = dataclasses.field(default_factory=dict)     # outputs it may switch on, and how to
                                                                            # show them until it has ended


# OFF and ON, when it is so: (fill, text) in the light and in the dark theme
_MARKED = {"on": {False: (colours.LIVE_FILL, "#ffffff"), True: (colours.LIVE_FILL, "#ffffff")},
           "off": {False: ("#d5dbe6", "#181c24"), True: ("#414959", "#ffffff")}}
_NOT_PRESSED = object()     # (the button was not pressed: the click came from the keyboard's focus, or from code)
_CHANGED = object()         # what was shown changed while the button was down


def _on_edit(spin: QDoubleSpinBox, edited: Callable[[], None]) -> None:
    """`edited` whenever a person sets the box, also to the value it already shows."""
    spin.valueChanged.connect(lambda _v: edited())
    spin.lineEdit().textEdited.connect(lambda _t: edited())


def _shows_as(spin: QDoubleSpinBox, value: float) -> bool:
    """Would `spin` show `value` as it shows its own? Rounded as Qt rounds it (not as Python does: 5.0625 is
    5.063 in the box), and not outside what the box can hold."""
    if not spin.minimum() <= value <= spin.maximum():
        return False
    return spin.textFromValue(spin.value()) == spin.textFromValue(value)


def _not_offered(what: str) -> str:
    return (f"{what} cannot report its settings back, so an ON cannot be checked against what is shown here: ON "
            "is not offered (OFF is)")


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


class _Column(QLabel):
    """A text that changes in a column that does not: never narrower than the longest of `samples`."""

    def __init__(self, text: str, *samples: str) -> None:
        super().__init__(text)
        self._samples = samples
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        size = super().sizeHint()
        metrics = self.fontMetrics()
        return size.expandedTo(QSize(max(metrics.horizontalAdvance(s) for s in self._samples) + 2, 0))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return self.sizeHint()


class _Readout(QWidget):
    """Volts, amps and watts, each in a column of its own."""

    def __init__(self) -> None:
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.labels = tuple(_Column("–", f"-888.8 m{unit}") for unit in "VAW")
        for label in self.labels:
            label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            label.setStyleSheet("font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 12pt; "
                                "font-weight: 700;")
            row.addWidget(label)

    def show_values(self, *texts: str) -> None:
        for label, text in zip(self.labels, texts, strict=True):
            label.setText(text)

    def text(self) -> str:
        return "   ".join(label.text() for label in self.labels)


class _Side(QPushButton):
    """OFF or ON of one output. It is marked (checked) when the output is so, as painted: a click alone marks
    nothing."""

    def __init__(self, text: str, which: str) -> None:
        super().__init__(text)
        self.setObjectName("scpiSide")
        self.setProperty("side", which)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)

    def nextCheckState(self) -> None:  # noqa: N802 - Qt's name
        pass


@dataclasses.dataclass(frozen=True)
class _Row:
    """What every output's row has, of a supply or a load."""

    frame: QFrame
    state: QLabel
    off: _Side
    on: _Side
    confirm: QPushButton


class _Gesture(QObject):
    """One physical press of a button, from going down to coming up (a drag off it and back onto it is the same
    press: Qt says "pressed" again then, which is not a new decision). `bind()` when the first input holding it
    goes down, `end()` once the last one came up (after its click, if any) or Qt cancelled the press. Only the
    release of an input that went down on it ends it: a Space let go that was pressed in another box does not.

    A release is handled here (`physical` while it is), so a click it makes is known to be a person's: one whose
    press was cancelled on the way (focus moved, the button was disabled or hidden) is refused (`_held`), not
    taken for a click from code."""

    _PRESS = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
    _KEYS = (Qt.Key.Key_Space, Qt.Key.Key_Select)
    _MOUSE = "mouse"

    def __init__(self, button: QObject, bind: Callable[[], None], end: Callable[[], None]) -> None:
        super().__init__(button)
        self._bind, self._end = bind, end
        self._down: set[Any] = set()        # the inputs holding it down: the mouse, a key
        self.physical = False
        button.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt's name
        kind = event.type()
        if kind in self._PRESS and event.button() == Qt.MouseButton.LeftButton:
            self._press(self._MOUSE)
        elif kind == QEvent.Type.KeyPress and event.key() in self._KEYS and not event.isAutoRepeat():
            self._press(event.key())
        elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            return self._release(obj, event, self._MOUSE)
        elif kind == QEvent.Type.KeyRelease and event.key() in self._KEYS and not event.isAutoRepeat():
            return self._release(obj, event, event.key())
        elif kind == QEvent.Type.FocusOut:
            self._cancel(keys_only=True)    # its key no longer makes a click: Qt let the button up
        elif kind == QEvent.Type.Hide or (kind == QEvent.Type.EnabledChange and not obj.isEnabled()):
            self._cancel(keys_only=False)
        return False

    def _press(self, source: Any) -> None:
        if not self._down:
            self._bind()
        self._down.add(source)

    def _release(self, obj: QObject, event: QEvent, source: Any) -> bool:
        if source != self._MOUSE and source not in self._down:
            return True     # a key let go that did not go down on it: Qt would click if the mouse holds it down
        before = self.physical
        self.physical = True
        try:
            obj.event(event)                # its click, if it makes one, is a person's
        finally:
            self.physical = before          # (a release handled inside this one's click: this one is still)
            if source in self._down:
                self._down.discard(source)
                if not self._down:
                    self._end()
        return True     # handled: one not accepted goes on to the parent as it would have

    def _cancel(self, *, keys_only: bool) -> None:
        if not self._down:
            return
        self._down = {src for src in self._down if keys_only and src == self._MOUSE}
        if not self._down:
            self._end()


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
    saves_finished = Signal()        # emitted when the last in-flight task finishes (so that a page can let go of it)

    def __init__(
        self,
        config: InstrumentConfig,
        parent: QWidget | None = None,
        *,
        fake: bool = False,
        driver: ScpiProfileDriver | OutputDriver | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.instrument_id = config.id
        self._fake = bool(fake)
        self._driver: ScpiProfileDriver | OutputDriver | None = driver
        self._owns_driver = driver is None
        self._driver_lock = threading.Lock()
        self._dark = True
        self._busy = False
        self._in_flight_count = 0
        self._closed = False
        self._status_text = ""
        self._no_reading = ""               # why the last reading failed, as said and shown; "" once one arrives
        self._last_summary = "idle"
        self._pending_safe_state = False   # clicked, waiting for the operation in flight
        self._safe_state_running = False   # handed to the thread pool, result not delivered yet
        self._resume_polling_after_safe = False
        self._op_queue: deque[_Op] = deque()
        self._running: _Op | None = None   # with the thread pool (not the safe state)
        self._safe_asides = 0              # Safe States on the engine's urgent connection, result not delivered yet
        self._outputs: dict[str, _Output] = {}  # replaced as a whole by the thread that talks to the instrument
        self._status: EngineStatus | None = None    # the newest view of the engine, own look or published (ditto)
        self._public: EngineStatus | None = None    # ... and as the service last published it
        self._sessions: frozenset[str] = frozenset()    # this panel's sessions with the engine, old ones too
        self._rebase: dict[tuple[str, int], int] = {}   # epochs moved on by this panel alone (see `_bumping`)
        self._adopt_lock = threading.Lock()
        self._fenced = False               # closing: nothing but OFF, Confirm OFF and looking
        self._unsure: set[str] = set()     # (GUI thread) an OFF was asked for and did not get there, as far as
                                           # anybody knows: "may be ON" until it is seen off
        self._poll_was_active = False
        self._assessing = 0
        self._unassessed = False            # the last look before closing failed: nothing it did not see is clear
        # which engine (run of the service) the panel is talking to: what it may show and decide on (under
        # `_adopt_lock`; its `looking` on the GUI thread)
        self._tracker = EngineTracker()
        # (GUI thread) what was last painted, and so what a click is about: the view, the other program in control
        # shown, each Confirm OFF's (generation, incarnation), and what each button showed when it went down
        self._painted: EngineStatus | None = None
        self._painted_outputs: dict[str, _Output] = {}  # ... and its outputs
        self._unread: set[str] = set()      # (GUI) its last read failed: what it measured before is not now's
        self._painted_controller: tuple[str, int, str, str] | None = None
        self._confirmable: dict[str, tuple[int, str]] = {}
        self._pressed: dict[str, Any] = {}
        self._gestures: dict[str, _Gesture] = {}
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
        self._rows: dict[str, _Row] = {}
        self._muted_labels: list[QLabel] = []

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
        self.rearm_button: QPushButton | None = None
        self._latch_label: QLabel | None = None
        self._control_label: QLabel | None = None

        # Electronic load widgets
        self._load_mode_combo: QComboBox | None = None
        self._load_level_spin: QDoubleSpinBox | None = None
        self._load_readout_label: _Readout | None = None
        self._load_state_label: QLabel | None = None
        self._load_apply_btn: QPushButton | None = None
        self._load_toggle_btn: QPushButton | None = None
        self._load_off_btn: QPushButton | None = None
        self._load_edited: set[str] = set()     # "mode", "level": the person's, not the load's own
        self._load_rev = 0                  # counts the person's edits of mode and level (see `_edited`)
        self._load_own: tuple[str, float] | None = None     # the load's own, once they have been read

        if self._profile is not None:
            self._outputs = {ch: _Output() for ch in self._profile.switches}
        self._build_ui()
        self.apply_theme(True)

    # ---- UI construction -------------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)
        header = self._build_head()
        self._reason_label = QLabel("")
        self._reason_label.setWordWrap(True)
        self._reason_label.setVisible(False)
        if self._capabilities & {"power_stimulus", "electronic_load"}:
            root.setContentsMargins(0, 0, 0, 0)
            self._build_output_card(root, header)
            return
        root.setContentsMargins(10, 8, 10, 8)
        root.addLayout(header)
        root.addWidget(self._reason_label)

        body_wrap = QWidget()
        body = QVBoxLayout(body_wrap)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        if "scalar_meter" in self._capabilities:
            self._build_meter_section(body)
        body.addStretch(1)
        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(body_wrap)
        root.addWidget(scroll, 1)

    def _build_head(self) -> QHBoxLayout:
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
        return header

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

    def _build_output_card(self, root: QVBoxLayout, header: QHBoxLayout) -> None:
        """A supply or load: its head, then a row for each output."""
        load = "electronic_load" in self._capabilities
        self.read_button = QPushButton("Read")
        self.read_button.clicked.connect(lambda: self.request_load_read() if load else self.request_psu_read())
        self._pill_buttons.append(self.read_button)
        self.safe_state_button = QPushButton("Input OFF (Safe State)" if load else "All outputs OFF (Safe State)")
        self.safe_state_button.clicked.connect(self.request_safe_state)
        self._danger_buttons.append(self.safe_state_button)
        for button in (self.read_button, self.safe_state_button):
            button.setCursor(Qt.PointingHandCursor)
            header.addWidget(button)

        card = self._make_card()
        body = QVBoxLayout(card)
        body.setContentsMargins(14, 8, 14, 4)
        body.setSpacing(4)
        body.addLayout(header)
        body.addWidget(self._reason_label)
        self._build_latch_row(body)
        if load:
            self._build_load_row(body)
        else:
            for ch in self._profile.channels if (self._profile and self._profile.channels) else ("CH1",):
                self._build_supply_row(ch, body)
            for ch in self._profile.switch_only_channels if self._profile else ():
                self._build_switch_only_row(ch, body)
        root.addWidget(card)

    def row_of(self, channel: str) -> QWidget:
        """The row of one output (`LOAD_INPUT` for a load)."""
        return self._rows[channel].frame

    def _start_row(self, ch: str, name: str, switch: Callable[[bool], None], parent_layout: QVBoxLayout,
                   *middle: QWidget) -> tuple[_Row, QHBoxLayout]:
        """What every row begins with, and the layout for the rest: its name, its state, OFF and ON side by side,
        `middle`, and Confirm OFF where it moves nothing when it comes and goes."""
        frame = QFrame()
        frame.setObjectName("scpiRow")
        line = QHBoxLayout(frame)
        line.setContentsMargins(0, 5, 0, 5)
        line.setSpacing(10)
        title = _Column(name, "CH1", "Load")
        title.setStyleSheet("font-size: 11pt; font-weight: 600;")
        state = _Column("UNKNOWN", "UNKNOWN (OFF sent: look at it)", "UNKNOWN (was OFF at 00:00:00)")
        off, on = _Side("OFF", "off"), _Side("ON", "on")
        for button in (off, on):
            button.setAccessibleName(f"{name} {button.text()}")
        off.clicked.connect(lambda: switch(False))
        on.clicked.connect(lambda: switch(True))
        self._on_press(on, f"on:{ch}", lambda: self._on_token(ch))
        sides = QHBoxLayout()
        sides.setSpacing(0)
        sides.addWidget(off)
        sides.addWidget(on)
        confirm = self._confirm_button(ch)
        line.addWidget(title)
        line.addWidget(state)
        line.addLayout(sides)
        for widget in (*middle, confirm):
            line.addWidget(widget)
        line.addStretch(1)
        self._rows[ch] = row = _Row(frame, state, off, on, confirm)
        parent_layout.addWidget(frame)
        return row, line

    def _apply_button(self, ch: str, apply: Callable[[], None]) -> QPushButton:
        button = QPushButton("Apply")
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda: apply())
        self._on_press(button, f"apply:{ch}", self._decided)
        self._pill_buttons.append(button)
        return button

    def _add_settings(self, line: QHBoxLayout, *widgets: QWidget) -> None:
        label = QLabel("Set")
        self._muted_labels.append(label)
        for widget in (label, *widgets):
            line.addWidget(widget)

    @staticmethod
    def _setting(name: str, unit: str, most: float, start: float, step: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(0.0, most)
        spin.setDecimals(3)
        spin.setSingleStep(step)
        spin.setSuffix(f" {unit}")
        spin.setValue(min(start, most))
        spin.setMinimumWidth(_BOX_WIDTH)
        spin.setAccessibleName(name)
        spin.setToolTip(name)
        return spin

    def _build_supply_row(self, ch: str, parent_layout: QVBoxLayout) -> None:
        limits = self._profile.limits if self._profile else {}
        most = limits.get(ch) or limits.get("default") or {}
        readout = _Readout()
        row, line = self._start_row(ch, ch, lambda on: self.request_psu_output(ch, on), parent_layout, readout)
        v_spin = self._setting(f"{ch} voltage to set", "V", float(most.get("v_max", 60.0)), 5.0, 0.1)
        i_spin = self._setting(f"{ch} current to set", "A", float(most.get("i_max", 10.0)), 0.5, 0.05)
        apply_btn = self._apply_button(ch, lambda: self.request_psu_apply(ch))
        self._add_settings(line, v_spin, i_spin, apply_btn)
        self._psu_controls[ch] = {
            "state": row.state,
            "readout": readout,
            "v_spin": v_spin,
            "i_spin": i_spin,
            "apply": apply_btn,
            "toggle": row.on,
            "off": row.off,
            "confirm": row.confirm,
            "edited": set(),        # "v_spin", "i_spin": the person's, not the supply's own settings
            "rev": {"v_spin": 0, "i_spin": 0},  # counts the person's edits: an Apply settles only its own
            "known": False,         # the supply's own have been read
        }
        for name, spin in (("v_spin", v_spin), ("i_spin", i_spin)):
            _on_edit(spin, lambda n=name: self._edited(self._psu_controls[ch], n))

    def _build_switch_only_row(self, ch: str, parent_layout: QVBoxLayout) -> None:
        note = QLabel("cannot report itself")
        note.setToolTip("The supply can switch this output, but does not say what it does.")
        self._muted_labels.append(note)
        row, _line = self._start_row(ch, ch, lambda on: self.request_psu_output(ch, on), parent_layout, note)
        self._psu_controls[ch] = {"state": row.state, "toggle": row.on, "off": row.off, "confirm": row.confirm}

    def _build_load_row(self, parent_layout: QVBoxLayout) -> None:
        self._load_readout_label = _Readout()
        row, line = self._start_row(LOAD_INPUT, "Load", self.request_load_toggle, parent_layout,
                                    self._load_readout_label)
        self._load_state_label, self._load_off_btn, self._load_toggle_btn = row.state, row.off, row.on

        self._load_mode_combo = QComboBox()
        modes = list(self._profile.modes.keys()) if (self._profile and self._profile.modes) else ["CC", "CV", "CR", "CP"]
        self._load_mode_combo.addItems(modes)
        self._load_mode_combo.setMinimumWidth(_BOX_WIDTH)
        self._load_mode_combo.setAccessibleName("Load mode")
        self._load_mode_combo.setToolTip("Load mode")
        self._load_level_spin = QDoubleSpinBox()
        self._load_level_spin.setDecimals(3)
        self._load_level_spin.setMinimumWidth(_BOX_WIDTH)
        self._load_level_spin.setAccessibleName("Load level to set")
        self._load_level_spin.setToolTip("Load level to set")
        self._load_mode_combo.currentTextChanged.connect(self._sync_load_spinbox_limits)
        self._sync_load_spinbox_limits()
        self._load_level_spin.setValue(min(0.5, self._load_level_spin.maximum()))
        _on_edit(self._load_level_spin, self._load_level_edited)
        self._load_mode_combo.currentTextChanged.connect(self._on_load_mode_chosen)
        self._load_apply_btn = self._apply_button(LOAD_INPUT, self.request_load_apply)
        self._add_settings(line, self._load_mode_combo, self._load_level_spin, self._load_apply_btn)

    def _build_latch_row(self, parent_layout: QVBoxLayout) -> None:
        """Who controls it, and after a Safe State the way back."""
        self._control_label = QLabel("")
        self._control_label.setWordWrap(True)
        self._control_label.setVisible(False)
        parent_layout.addWidget(self._control_label)
        row = QHBoxLayout()
        self._latch_label = QLabel("")
        self._latch_label.setWordWrap(True)
        self.rearm_button = QPushButton("Enable outputs again")
        self.rearm_button.setCursor(Qt.PointingHandCursor)
        self.rearm_button.setToolTip("After a Safe State nothing is switched on or changed until this is clicked.")
        self.rearm_button.clicked.connect(self.request_rearm)
        self._on_press(self.rearm_button, "rearm", self._rearm_token)
        self._pill_buttons.append(self.rearm_button)
        row.addWidget(self._latch_label, 1)
        row.addWidget(self.rearm_button)
        for widget in (self._latch_label, self.rearm_button):
            widget.setVisible(False)
        parent_layout.addLayout(row)

    def _confirm_button(self, ch: str) -> QPushButton:
        """Shown only when a person's word is needed: OFF was sent, and the instrument cannot confirm it."""
        confirm = QPushButton("Confirm OFF")
        confirm.setToolTip("You have looked at the instrument and this output is off.")
        confirm.setCursor(Qt.PointingHandCursor)
        confirm.clicked.connect(lambda _=False, c=ch: self.request_confirm_off(c))
        self._on_press(confirm, f"confirm:{ch}", lambda c=ch: self._confirmable.get(c))
        confirm.setVisible(False)
        self._pill_buttons.append(confirm)
        return confirm

    @Slot()
    def _sync_load_spinbox_limits(self) -> None:
        if self._load_mode_combo is None or self._load_level_spin is None:
            return
        mode = self._load_mode_combo.currentText().upper()
        limits = (self._profile.limits if self._profile else {}).get(mode) or {}
        max_val = float(limits.get("max", 30.0 if mode == "CC" else 150.0))
        self._load_level_spin.setRange(0.0, max_val)
        self._load_level_spin.setSuffix(_LOAD_UNIT_SUFFIX.get(mode, ""))

    @staticmethod
    def _edited(ctrl: dict[str, Any], box: str) -> None:
        ctrl["edited"].add(box)
        ctrl["rev"][box] += 1

    def _load_level_edited(self) -> None:
        self._load_edited.add("level")
        self._load_rev += 1

    def _on_load_mode_chosen(self, mode: str) -> None:
        """A level belongs to its mode: 2 A is not 2 ohm. Back in the load's own mode its own level is shown."""
        self._load_rev += 1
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
    def _ensure_driver_locked(self, *, allow_closed: bool = False) -> ScpiProfileDriver | OutputDriver:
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
            if not isinstance(inst, (ScpiProfileDriver, OutputDriver)):
                raise RuntimeError(f"expected a SCPI profile driver for {self.config.model!r}")
            drv = inst
        if self._closed and not allow_closed:
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"{self._display_name}: panel closed during connect")
        self._driver = drv
        if isinstance(drv, OutputDriver) and self._fenced:
            drv.refuse_to_switch_on(True)
        return self._driver

    def _close_driver_locked(self) -> None:
        if self._driver is not None and self._owns_driver:
            drv, self._driver = self._driver, None
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_with_driver(self, kind: str, op: Callable[[Any], Any]) -> Any:
        """On a worker thread. Whatever happens, the panel then shows what the engine knows now."""
        switching_off = kind in ("off", "assess")       # these still run once the panel is closed
        with self._driver_lock:
            drv = None
            skipped = False
            try:
                if kind == "assess" and self._driver is None and not self._can_look_without_starting():
                    skipped = True
                    return None                         # nothing runs that could know more than this panel does
                drv = self._ensure_driver_locked(allow_closed=switching_off)
                if self._closed and not switching_off:  # closed since: `shutdown` may not have seen this driver
                    raise RuntimeError(f"{self._display_name}: panel is closed")
                if self._pending_safe_state and not switching_off:
                    raise RuntimeError("cancelled by safe state")
                return op(drv)
            except (ControlEnded, StaleDecision) as exc:
                why = getattr(exc, "why", None) or str(exc).split(", which ended")[0].split(" (")[0]
                raise RuntimeError(f"not done: {why}. It changed since you clicked: look at what it shows now, "
                                   "then click again") from exc
            finally:
                if isinstance(drv, OutputDriver):
                    if kind in ("change", "off") and not any(q.kind == "change" for q in self._op_queue):
                        self._let_others_in(drv)
                    self._look(drv)
                elif drv is None and not skipped:
                    self._could_not_look()
                self._close_if_done_locked(switching_off)

    def _can_look_without_starting(self) -> bool:
        """Closing must not start the service only to find that nothing was running."""
        if self._fake:
            return True
        from ..service import launch

        return launch.find_service() is not None

    def _bumping(self, drv: OutputDriver, fn: Callable[[], Any]) -> Any:
        """Run `fn` (an OFF, letting go). A decision this panel took just before still stands after the epoch
        change that very operation made, as the engine reports it; never after anybody else's."""
        try:
            return fn()
        finally:
            moved = drv.transition
            if moved is not None:
                incarnation, before, after = moved
                self._rebase = {**self._rebase, (incarnation, before): after}

    def _let_others_in(self, drv: OutputDriver) -> None:
        try:
            self._bumping(drv, drv.release_control)
        except Exception as exc:  # noqa: BLE001 - the connection is gone, and control with it
            log.info("control not released: %s", exc)

    def _look(self, drv: OutputDriver) -> None:
        """What the engine knows now (no instrument I/O), as the panel shows it: the panel's own look. It settles
        what had been published when it started (`EngineTracker.looked`); one that fails settles nothing."""
        with self._adopt_lock:
            covered = self._tracker.look_started()
        view = None
        if not drv.link_lost:
            try:
                view = drv.view()
            except Exception:  # noqa: BLE001 - a look that failed: it settles nothing
                view = None
        if drv.link_lost or view is None:
            with self._adopt_lock:
                self._tracker.look_failed()
                if drv.link_lost:
                    self._mark_stale_locked()
            return
        self._sessions = self._sessions | {drv.session}
        self._adopt(view, covered)

    def _could_not_look(self) -> None:
        """Not even a connection: a look that failed too (`EngineTracker.look_failed`), so it is not tried again until
        there is news or a click, and what is shown may be anything now."""
        with self._adopt_lock:
            self._tracker.look_failed()
            self._mark_stale_locked()

    @property
    def _own_view(self) -> EngineStatus | None:
        """The panel's own newest look (publications aside)."""
        return self._tracker.own

    def _adopt(self, view: EngineStatus, covered: dict[str, int]) -> bool:
        """The panel's own look saw `view`, having started when `covered` had been published: shown, unless
        another engine published after it started (then what is shown is stale, and the panel looks again)."""
        with self._adopt_lock:
            if not self._tracker.looked(view, covered):
                self._mark_stale_locked()
                return False
            return self._show_locked(view)

    def _show_locked(self, view: EngineStatus) -> bool:
        """(under `_adopt_lock`) Show `view` unless a later one of the same engine is shown already: views from the
        panel's own looks and from what the service publishes come in any order, and all are put in one order.
        True if it was taken."""
        shown = self._status
        if shown is not None and shown.incarnation == view.incarnation and view.seq and view.seq <= shown.seq:
            return False
        now = time.time()
        by = {o.channel: o for o in view.outputs}
        self._outputs = {ch: _Output(by[ch], now, False, view.incarnation) if ch in by else out
                         for ch, out in self._outputs.items()}
        self._status = view
        return True

    def _mark_stale_locked(self) -> None:
        """(under `_adopt_lock`) Nothing is known any more, but what was is kept for whoever has to decide."""
        self._outputs = {ch: dataclasses.replace(out, stale=True) for ch, out in self._outputs.items()}

    def _close_if_done_locked(self, switching_off: bool) -> None:
        """A waiting OFF or safe state still needs the connection; the last one closes it when it is done."""
        if (self._closed and (switching_off or not self._pending_safe_state) and not self._op_queue
                and not self._safe_asides):
            self._close_driver_locked()

    # ---- decisions ------------------------------------------------------------------------------
    def _decided(self) -> tuple[str, int] | None:
        """On the GUI thread, at the click: the view the person decided on, as it was painted (what the worker
        has taken since, and not yet painted, nobody has seen). None unless it is of the engine the panel's own
        last look saw, with no other engine's view unsettled and nothing stale (`EngineTracker.may_decide`)."""
        s = self._painted
        if s is None or any(out.stale for out in self._painted_outputs.values()):
            return None
        with self._adopt_lock:
            ok = self._tracker.may_decide(s.incarnation)
        return (s.incarnation, s.epoch) if ok else None

    def _rearm_token(self) -> tuple[int, str] | None:
        """The Safe State "Enable outputs again" is about: the one painted."""
        s = self._painted
        return None if s is None or not s.latched else (s.stop_revision, s.incarnation)

    def _on_press(self, button: Any, key: str, token: Callable[[], Any]) -> None:
        """When `button` physically goes down (mouse or keyboard): what it is about then, once for the whole press
        (see `_held`); forgotten once it has come up. A click from code binds nothing: it is about what is shown."""
        self._gestures[key] = _Gesture(button, lambda: self._pressed.__setitem__(key, token()),
                                       lambda: self._pressed.pop(key, None))

    def _held(self, key: str, now: Any) -> Any:
        """(GUI) What a click is about: what was painted when its button went down, if it still is. `_CHANGED`
        (and said) if what is shown changed while the button was down: nothing is done; the person looks, and
        clicks again."""
        pressed = self._pressed.pop(key, _NOT_PRESSED)
        if pressed is _NOT_PRESSED and getattr(self._gestures.get(key), "physical", False):
            self.message.emit(f"{self._display_name}: the press was interrupted (the button was left, disabled or "
                              "hidden): look at it now, then click again")
            return _CHANGED
        if pressed is _NOT_PRESSED or pressed == now:
            return now
        self.message.emit(f"{self._display_name}: what it shows changed while you clicked: look at it now, then "
                          "click again")
        return _CHANGED

    def _as_decided(self, drv: OutputDriver, decided: tuple[str, int] | None) -> dict[str, Any]:
        """On the worker thread: the click's decision as the engine checks it. A person's click on what was shown
        is a new decision, also after this program lost control."""
        if decided is None:
            raise StaleDecision(f"{self._display_name}: nothing had been read when this was clicked: look again")
        incarnation, epoch = decided
        if drv.last_view.incarnation != incarnation:
            raise StaleDecision(f"{self._display_name}: its service was started again since: look again")
        while (incarnation, epoch) in self._rebase:
            epoch = self._rebase[(incarnation, epoch)]
        return {"auth": Auth(drv.session, epoch), "renew": True}

    def _needs_look(self) -> bool:
        """True (and it reads): nothing current is shown, so there is nothing to decide on yet."""
        if (self._tracker.state == "verified" and self._status is not None
                and not any(out.stale for out in self._outputs.values())):
            return False
        self.message.emit(f"{self._display_name}: reading it first. Check what it shows, then click again.")
        self._read_everything()
        return True

    def _read_everything(self, then: Callable[[str], None] | None = None) -> None:
        if "electronic_load" in self._capabilities or LOAD_INPUT in self._outputs:
            self.request_load_read(then=then)
        else:
            self.request_psu_read(None, then=then)

    # ---- Safe State -------------------------------------------------------------------------------
    def _switch_everything_off(self) -> tuple[list[SafeStateResult], str, str]:
        """The safe state from the queue (no connection yet): each output's result, why any may be on, and why
        it could not be put on record."""
        with self._driver_lock:
            drv = None
            try:
                drv = self._ensure_driver_locked(allow_closed=True)
                return self._safe_state_on(drv)
            except Exception as exc:  # noqa: BLE001 - not even connected: nobody knows what the outputs are doing
                self._could_not_look()
                return [], str(exc) or type(exc).__name__, ""
            finally:
                self._close_if_done_locked(True)

    def _safe_state_on(self, drv: Any) -> tuple[list[SafeStateResult], str, str]:
        """From any thread: the engine's Safe State goes on a connection of its own, ahead of anything queued.
        Its results, why any output may be on, and why it could not be put on record (all of this one's own)."""
        record = ""
        try:
            if isinstance(drv, OutputDriver):
                stop = drv.urgent_off()         # this request's own result, not whatever the driver last had
                results, error, record = list(stop.results), "", stop.record_error or ""
            else:
                results, error = drv.safe_state() or [], ""
        except SafeStateError as exc:
            results, error = exc.results, ("" if exc.results else str(exc))
        except Exception as exc:  # noqa: BLE001
            results, error = [], str(exc) or type(exc).__name__
        if isinstance(drv, OutputDriver):
            self._look(drv)
        return (results, error or "; ".join(f"{r.channel}: {r.detail}" for r in results if r.outcome == "failed"),
                record)

    def _endpoint(self) -> str | None:
        """As the service calls it."""
        if self._profile is None:
            return self.config.endpoint
        return normal_endpoint(self.config.endpoint, connection=self._profile.connection,
                               default_port=self._profile.default_port)

    def _enqueue(
        self,
        kind: str,
        op: Callable[[Any], Any],
        on_done: Callable[[Any, str], None],
        *,
        switching: dict[str, str] | None = None,
    ) -> None:
        """`kind` and `switching` as in `_Op`. While closing (`fence`), only an OFF and a look go in."""
        if self._closed:
            return
        if self._fenced and kind not in ("off", "assess"):
            on_done(None, "MetriDeck is closing")
            return
        if kind == "poll":
            if self._pending_safe_state or self._busy or any(queued.kind == "poll" for queued in self._op_queue):
                return
        self._op_queue.append(_Op(kind, lambda: self._run_with_driver(kind, op), on_done, switching or {}))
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
        self._start_task(fn, on_done, self._on_task_finished, pool=urgent_pool() if self._safe_state_running else None)

    def _start_task(self, fn: Callable[[], Any], on_done: Callable[[Any, str], None], finished: Any, *,
                    pool: QThreadPool | None = None) -> None:
        self._in_flight_count += 1
        token = object()
        task = _ScpiTask(token, fn)
        _IN_FLIGHT.add(task)
        self._active_callbacks[token] = (task, on_done)
        # Connected to a QObject @Slot on `self` so Qt always queues delivery onto the GUI thread.
        task.reports.done.connect(finished, Qt.QueuedConnection)
        (pool or QThreadPool.globalInstance()).start(task)

    def _close_when_idle(self) -> None:
        """(GUI thread) The one way a closed panel lets go of its connection: once nothing it admitted still needs
        it (what is running or queued, an OFF or a Safe State clicked before it closed, a Safe State on the urgent
        connection that has not gone out yet), and never on the GUI thread. The lock is not waited for: a task
        that holds it closes the connection itself when it is done (`_close_if_done_locked`)."""
        if (not self._closed or self._busy or self._safe_asides or self._pending_safe_state or self._op_queue
                or self._safe_state_running):
            return
        if self._driver_lock.acquire(blocking=False):
            try:
                self._close_driver_in_background_locked()
            finally:
                self._driver_lock.release()

    def _close_driver_in_background_locked(self) -> None:
        """From the GUI thread: closing a connection to the service is a request, so it goes on a worker."""
        if self._driver is None or not self._owns_driver:
            return
        drv, self._driver = self._driver, None
        self._start_task(lambda: drv.close(), lambda _r, _e: None, self._on_aside_finished)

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
    def _on_safe_aside_finished(self, token: object, result: Any, error: str) -> None:
        """A Safe State on the engine's urgent connection: reported even after the panel has closed."""
        task, _on_done = self._active_callbacks.pop(token)
        _IN_FLIGHT.discard(task)
        self._in_flight_count = max(0, self._in_flight_count - 1)
        self._safe_asides = max(0, self._safe_asides - 1)
        results, error, record = result if not error and isinstance(result, tuple) else ([], error, "")
        self._paint_outputs()
        self._on_safe_state_done(results, error, record)
        self._close_when_idle()
        if self._in_flight_count == 0 and not self._pending_safe_state and not self._op_queue:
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
        record = ""
        if was_safe_state and not error:
            result, error, record = result
        self._paint_outputs()

        if self._closed:
            if was_safe_state:
                self._on_safe_state_done(result or [], error, record)
            elif was_off and error:
                self.message.emit(f"{self._display_name}: {error}")
            if self._pending_safe_state or self._op_queue:      # clicked before the panel closed: it still runs
                self._pump_queue()
                return
            self._close_when_idle()
            if self._in_flight_count == 0:
                self.saves_finished.emit()
            return

        if error:
            self._status_label.setText("Error")
            if not was_safe_state and not (ended.kind == "poll" and error == self._no_reading):
                self.message.emit(f"{self._display_name}: {error}")     # not once a second
        else:
            self._status_label.setText("Connected" if not self._fake else "Simulated")
        if ended is not None and ended.kind in ("poll", "read"):
            self._say_no_reading(error)

        if was_safe_state:
            self._on_safe_state_done(result or [], error, record)    # its record error too
        elif on_done is not None:
            on_done(result, error)
        self._look_again_if_wanted()

        if self._in_flight_count == 0 and not self._pending_safe_state and not self._op_queue:
            self.saves_finished.emit()
        self._pump_queue()

    def _say_no_reading(self, why: str) -> None:
        """What is shown may be out of date, and why, for as long as that lasts."""
        self._no_reading = why
        self._reason_label.setText(why)
        self._reason_label.setVisible(bool(why))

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
        """Show each output as it is known now, and what may be done with it."""
        switching = self._switching
        with self._adopt_lock:          # the view and its outputs as one: what a click is then about
            status, outputs = self._status, self._outputs
        self._painted, self._painted_outputs = status, outputs
        self._unsure -= {ch for ch, out in outputs.items()
                         if out.view is not None and not out.stale and out.view.state == "off"}
        latched = status is not None and (status.latched or status.pending_stops > 0)
        may_change = not latched and not self._fenced
        for ch, out in outputs.items():
            text = switching.get(ch, out.text)
            row, ctrl = self._rows.get(ch), self._psu_controls.get(ch, {})
            if row is None:
                continue
            if "v_spin" in ctrl:
                ctrl["apply"].setEnabled(may_change)
                self._paint_settings(ctrl, out)
                ctrl["readout"].show_values(*self._readout(ch, out))
            row.state.setText(text)
            row.state.setToolTip("The instrument has not answered yet." if ch in switching else out.tip)
            checkable = out.view is None or out.view.on_checkable
            row.on.setChecked(out.shown_on)
            row.on.setEnabled(may_change and checkable)
            row.on.setToolTip("" if checkable else _not_offered("The load" if ch == LOAD_INPUT else ch) + ".")
            row.off.setChecked(out.shown_off and ch not in switching)
            wanted = out.view is not None and not out.stale and _needs_word(out.view) and bool(out.incarnation)
            row.confirm.setVisible(wanted)
            if wanted:          # what a click is about: what is shown now, not what the worker knows by then
                self._confirmable[ch] = (out.view.off_generation, out.incarnation)
            else:
                self._confirmable.pop(ch, None)
        if self._load_mode_combo is not None:
            self._load_mode_combo.setEnabled(may_change)
            self._load_apply_btn.setEnabled(may_change)
            self._paint_load_settings(outputs.get(LOAD_INPUT))
            self._load_readout_label.show_values(*self._readout(LOAD_INPUT, outputs.get(LOAD_INPUT)))
        self._paint_control(status, latched)

    def _measured(self, ch: str, out: "_Output | None") -> tuple[float | None, float | None, float | None]:
        """(GUI) What was measured, from the view painted with its state: none from a view that is not current,
        nor after a read that failed (an old voltage next to an output would be taken for now's)."""
        view = None if out is None or out.stale or ch in self._unread else out.view
        if view is None:
            return None, None, None
        power = view.p_meas
        if power is None and view.v_meas is not None and view.i_meas is not None:
            power = view.v_meas * view.i_meas
        return view.v_meas, view.i_meas, power

    def _readout(self, ch: str, out: "_Output | None") -> list[str]:
        return [_format_value(value, unit) for value, unit in zip(self._measured(ch, out), "VAW", strict=True)]

    @staticmethod
    def _paint_settings(ctrl: dict[str, Any], out: "_Output") -> None:
        """A supply output's own settings, from the view painted with it (one the person has typed over stays as
        typed). `known`: both are in that view, so what ON would go on at is what is shown."""
        view = None if out.view is None or out.stale else out.view
        ctrl["known"] = view is not None and view.v_set is not None and view.i_set is not None
        ctrl["shown"] = (view.v_set, view.i_set) if ctrl["known"] else None
        if view is not None:
            for box, value in (("v_spin", view.v_set), ("i_spin", view.i_set)):
                if value is not None and box not in ctrl["edited"]:
                    _show_value(ctrl[box], value)

    def _paint_load_settings(self, out: "_Output | None") -> None:
        """The load's own mode and level, from the view painted with its input (see `_paint_settings`)."""
        view = None if out is None or out.view is None or out.stale else out.view
        self._load_own = None
        if view is None or view.mode is None or self._load_mode_combo.findText(view.mode) < 0:
            return
        # a level that was entered for a mode which the load is not in, and which nobody chose, goes
        replace = "mode" not in self._load_edited and (
            not self._load_edited or self._load_mode_combo.currentText() != view.mode)
        if view.level is not None:
            self._load_own = (view.mode, view.level)
            if replace:
                self._show_load_settings(*self._load_own)
        elif replace and self._load_mode_combo.currentText() != view.mode:
            # its mode without its level (it could not be read): that mode, not the one before at the level before;
            # nothing to switch on at (`_load_own`) until its level is read
            self._show_load_settings(view.mode, 0.0)

    def _paint_control(self, status: EngineStatus | None, latched: bool) -> None:
        if self._latch_label is None or self.rearm_button is None or self._control_label is None:
            return
        text = ""
        if status is not None and status.pending_stops:
            text = "Safe State under way."
        elif latched and status is not None:
            stop = status.last_stop
            when = f" at {time.strftime('%H:%M:%S', time.localtime(stop.at))}" if stop is not None else ""
            text = (f"Safe State by {stop.by if stop is not None else 'somebody'}{when}: nothing is switched on or "
                    "changed until it is enabled again.")
        self._latch_label.setText(text)
        self._latch_label.setVisible(bool(text))
        self.rearm_button.setVisible(latched)
        self.rearm_button.setEnabled(bool(status) and not status.pending_stops and not self._fenced)
        other = self._painted_controller = self._controller_of(status)
        self._control_label.setText(
            "" if other is None else f"Controlled by {other[2]}: MetriDeck can read it and switch it off, but not "
                                     "change it until that program lets go (or Override takes it).")
        self._control_label.setVisible(other is not None)

    @property
    def title(self) -> str:
        return self._display_name

    def _left(self, *, unconfirmed: bool = True) -> list[tuple[str, str, OutputView | None]]:
        """(channel, how, view) for each output that is on or may be, as known now."""
        left, switching = [], self._switching
        for ch, out in self._outputs.items():
            how = "may be ON" if ch in switching else out.left_on
            if how is None and ch in self._unsure:
                how = "may be ON"
            if how is None and self._unassessed:      # whatever was seen before, it may have changed since
                how = "may be ON (it could not be looked at)"
            if how is None or (not unconfirmed and how == "OFF sent, not confirmed"):
                continue
            left.append((ch, how, out.view))
        return left

    def outputs_left_on(self, *, unconfirmed: bool = True) -> list[str]:
        """What is on, or may be, for whoever is about to close the connection: "CH1 is ON", and for what another
        program switched on, which: "CH2 is ON (python, PID 4120)". `unconfirmed`: also the outputs that cannot
        report themselves and still need a person's word after OFF."""
        items = []
        for ch, how, view in self._left(unconfirmed=unconfirmed):
            by = ""
            if view is not None and view.responsible and view.responsible_session not in self._sessions:
                by = f" ({view.responsible}, PID {view.responsible_pid})" if view.responsible_pid else \
                    f" ({view.responsible})"
            items.append(f"{'the input' if ch == LOAD_INPUT else ch} {how}{by}")
        return items

    def outputs_to_confirm(self) -> list[str]:
        """The outputs that cannot report themselves, were sent OFF, and need a person's word that they are."""
        return [ch for ch, out in self._outputs.items()
                if out.view is not None and not out.stale and _needs_word(out.view)]

    def switching_off(self) -> bool:
        """An OFF, a Confirm OFF or a safe state was clicked and has not been answered."""
        ops = [*self._op_queue, *([self._running] if self._running is not None else [])]
        return (self._pending_safe_state or self._safe_state_running or self._safe_asides > 0
                or any(op.kind == "off" for op in ops))

    def _switch(self, ch: str, on: bool, op: Callable[[OutputDriver], Any],
                on_done: Callable[[Any, str], None]) -> None:
        if on:
            self._enqueue("change", op, on_done, switching={ch: "SWITCHING ON…"})
        else:
            self._enqueue("off", op, on_done)

    def request_psu_apply(self, ch: str) -> None:
        """Send what the person has set, and only that (N14): a box they have not touched is not sent."""
        ctrl = self._psu_controls[ch]
        sent = {box: float(ctrl[box].value()) for box in ("v_spin", "i_spin") if box in ctrl["edited"]}
        revs = dict(ctrl["rev"])
        if not sent:
            self.message.emit(f"{self._display_name}: nothing to apply on {ch}: change the voltage or the current "
                              "first.")
            return
        if self._needs_look():
            return
        decided = self._held(f"apply:{ch}", self._decided())
        if decided is _CHANGED:
            return

        def _do(drv: OutputDriver) -> dict[str, PowerReading]:
            drv.apply_output(ch, volts=sent.get("v_spin"), amps=sent.get("i_spin"),
                             **self._as_decided(drv, decided))
            return {ch: drv.read_output(ch)}

        def done(result: Any, error: str) -> None:
            if not error:   # a box typed in again since (even to the same value) stays the person's
                ctrl["edited"] -= {box for box in sent if ctrl["rev"][box] == revs[box]}
                self._paint_outputs()       # what it has now, in the boxes no longer typed over
            self._on_psu_done(ch, result, error)

        self._enqueue("change", _do, done)

    def request_psu_output(self, ch: str, enabled: bool) -> None:
        measured = "readout" in self._psu_controls[ch]
        if enabled and self._needs_look():
            self._paint_outputs()               # the button goes back: nothing was switched
            return
        held = self._held(f"on:{ch}", self._on_token(ch)) if enabled else (None, ())
        decided = _CHANGED if held is _CHANGED else held[0]
        expect = None if decided is _CHANGED else self._settings_shown(ch) if enabled else {}
        if expect is None:
            self._paint_outputs()
            return

        def _do(drv: OutputDriver) -> dict[str, PowerReading]:
            if enabled:     # at the settings the boxes showed, or not at all
                drv.apply_output(ch, on=True, **expect, **self._as_decided(drv, decided))
            else:
                self._bumping(drv, lambda: drv.apply_output(ch, on=False))
            return {ch: drv.read_output(ch)} if measured else {}

        def done(result: Any, error: str) -> None:
            if not enabled:
                (self._unsure.add if error else self._unsure.discard)(ch)
            self._on_psu_done(ch, result, error)

        self._switch(ch, enabled, _do, done)

    def _on_token(self, ch: str) -> tuple[Any, tuple[str, ...]]:
        """(GUI) What an ON button is about while it is down: the decision, and the settings its boxes show (a
        change of either while it is held makes the click do nothing, `_held`)."""
        if ch == LOAD_INPUT:
            boxes: tuple[Any, ...] = (self._load_mode_combo, self._load_level_spin)
        else:
            ctrl = self._psu_controls.get(ch, {})
            boxes = (ctrl.get("v_spin"), ctrl.get("i_spin"))
        return self._decided(), tuple(b.currentText() if isinstance(b, QComboBox) else b.text()
                                      for b in boxes if b is not None)

    def _checkable(self, ch: str) -> bool:
        """(GUI) Can an ON of `ch` be checked against what is shown? Not if the painted view says its settings
        cannot be read back."""
        out = self._painted_outputs.get(ch)
        return out is None or out.view is None or out.view.on_checkable

    def _settings_shown(self, ch: str) -> dict[str, float] | None:
        """(GUI, at ON) The settings ON is decided on, for the engine to check right before it switches on
        (`expect_volts`, `expect_amps`): the ones the boxes show, which are the output's own as painted. None (and
        said): the painted view does not say them (it reads them; click again), or a box shows something else (a
        value typed and not applied, or one not yet repainted)."""
        ctrl = self._psu_controls[ch]
        if "v_spin" not in ctrl:
            return {}
        if not self._checkable(ch):
            self.message.emit(f"{self._display_name}: {_not_offered(ch)}.")
            return None
        if not ctrl.get("known"):
            self.message.emit(f"{self._display_name}: reading the settings of {ch} first. Check them, then click "
                              "ON again.")
            self.request_psu_read(ch)
            return None
        v, i = ctrl["shown"]
        differ = [name for box, name, now in (("v_spin", "voltage", v), ("i_spin", "current", i))
                  if not _shows_as(ctrl[box], now)]
        if differ:
            typed = any(box in ctrl["edited"] for box in ("v_spin", "i_spin"))
            self.message.emit(f"{self._display_name}: the {' and '.join(differ)} shown for {ch} "
                              + ("is typed and not applied" if typed else "is not its setting now")
                              + f": it would go on at {v:g} V, {i:g} A. "
                              + ("Click Apply first (or type its own value back)." if typed else "Look again."))
            if not typed:
                self._paint_outputs()
            return None
        return {"expect_volts": v, "expect_amps": i}

    def request_confirm_off(self, ch: str) -> None:
        """A person's word, after looking at the instrument, that an output only a person can confirm is off. It
        is about the OFF the panel showed at the click: refused if another one was asked for since."""
        bound = self._held(f"confirm:{ch}", self._confirmable.get(ch))
        if bound is _CHANGED:
            return
        if bound is None:
            self.message.emit(f"{self._display_name}: {ch} shows nothing to confirm: look at it again")
            return
        generation, incarnation = bound         # the OFF the panel showed, of that engine, not a later one

        def done(_result: Any, error: str) -> None:
            if not error:
                self.message.emit(f"{self._display_name}: {ch} confirmed off by you")

        self._enqueue("off", lambda drv: drv.acknowledge_off(ch, generation=generation, incarnation=incarnation),
                      done)

    def request_psu_read(self, ch: str | None = None, *, kind: str = "read",
                         then: Callable[[str], None] | None = None) -> None:
        channels = [ch] if ch is not None else [c for c, ctrl in self._psu_controls.items() if "readout" in ctrl]

        def _do(drv: OutputDriver) -> dict[str, PowerReading]:
            if not channels:
                drv.status(measure=False)
            return {c: drv.read_output(c) for c in channels}

        def done(res: Any, err: str) -> None:
            try:
                self._on_psu_done(ch, res, err)
            finally:
                if then is not None:
                    then(err)

        self._enqueue(kind, _do, done)
    def _on_psu_done(self, ch: str | None, result: Any, error: str) -> None:
        """What it measures is painted from the view painted with its state (`_measured`), never from this read
        alone: a read whose answer is delivered late would put an old voltage next to a newer state."""
        chans = [ch] if ch is not None else [c for c, ctrl in self._psu_controls.items() if "readout" in ctrl]
        if error:
            self._unread |= set(chans)
        elif isinstance(result, dict):
            self._unread -= set(result)
        self._paint_outputs()
        emitted: dict[str, tuple[float | None, str | None]] = {}
        summaries: list[str] = []
        for chan in chans:
            if "readout" not in self._psu_controls.get(chan, {}):
                continue
            out = self._painted_outputs.get(chan)
            v, i, _w = self._measured(chan, out)
            emitted[f"{chan}.voltage"] = (v, "V")
            emitted[f"{chan}.current"] = (i, "A")
            summaries.append(f"{chan}: {(out or _Output()).text} {_format_value(v, 'V')} {_format_value(i, 'A')}")
        if error and emitted:
            self._last_summary = "no reading"
        elif summaries:
            self._last_summary = " | ".join(summaries)
        if emitted and not self._closed:
            self.readings_updated.emit(emitted)

    # ---- Electronic load actions -----------------------------------------------------------------
    def request_load_apply(self) -> None:
        """Send what the person has set, and only that (N14). A level alone is meant for the mode the load was
        read in, and refused if it is in another one by now."""
        if self._load_mode_combo is None or self._load_level_spin is None:
            return
        mode = self._load_mode_combo.currentText()
        if not self._load_edited:
            self.message.emit(f"{self._display_name}: nothing to apply: change the mode or the level first.")
            return
        if "mode" in self._load_edited and "level" not in self._load_edited:
            self.message.emit(f"{self._display_name}: enter the level for {mode} too, then click Apply again.")
            return
        if self._load_own is None and "mode" not in self._load_edited:
            self.message.emit(f"{self._display_name}: reading the load's settings first. Check them, then click "
                              "Apply again.")
            self.request_load_read()
            return
        if self._needs_look():
            return
        level = float(self._load_level_spin.value())
        rev = self._load_rev
        new_mode = "mode" in self._load_edited
        expected = None if new_mode or self._load_own is None else self._load_own[0]
        decided = self._held(f"apply:{LOAD_INPUT}", self._decided())
        if decided is _CHANGED:
            return

        def _do(drv: OutputDriver) -> Any:
            drv.apply_input(mode=mode if new_mode else None, level=level, expected_mode=expected,
                            **self._as_decided(drv, decided))
            return drv.read_input()

        def done(result: Any, error: str) -> None:
            if not error and self._load_rev == rev:     # nothing chosen or typed since
                self._load_edited = set()
                self._paint_outputs()       # what it has now, no longer typed over
            self._on_load_done(result, error)

        # a live load may go off for this and on again
        view = self._outputs.get(LOAD_INPUT, _Output()).view
        off = view is not None and view.state == "off"
        self._enqueue("change", _do, done, switching={} if off else {LOAD_INPUT: "CHANGING…"})

    def request_load_toggle(self, checked: bool) -> None:
        if checked and self._needs_look():
            self._paint_outputs()
            return
        held = self._held(f"on:{LOAD_INPUT}", self._on_token(LOAD_INPUT)) if checked else (None, ())
        decided = _CHANGED if held is _CHANGED else held[0]
        expect = None if decided is _CHANGED else self._load_settings_shown() if checked else {}
        if expect is None:
            self._paint_outputs()
            return

        def _do(drv: OutputDriver) -> Any:
            if checked:     # in the mode and at the level shown, or not at all
                drv.apply_input(on=True, **expect, **self._as_decided(drv, decided))
            else:
                self._bumping(drv, lambda: drv.apply_input(on=False))
            return drv.read_input()

        def done(result: Any, error: str) -> None:
            if not checked:
                (self._unsure.add if error else self._unsure.discard)(LOAD_INPUT)
            self._on_load_done(result, error)

        self._switch(LOAD_INPUT, checked, _do, done)

    def _load_settings_shown(self) -> dict[str, Any] | None:
        """(GUI, at Input ON) `_settings_shown`, for the load's mode and level (`expected_mode`, `expect_level`)."""
        if self._load_mode_combo is None or self._load_level_spin is None:
            return {}
        if not self._checkable(LOAD_INPUT):
            self.message.emit(f"{self._display_name}: {_not_offered('the load')}.")
            return None
        own = self._load_own
        if own is None:
            self.message.emit(f"{self._display_name}: reading the load's mode and level first. Check them, then "
                              "click Input ON again.")
            self.request_load_read()
            return None
        if self._load_mode_combo.currentText() != own[0] or not _shows_as(self._load_level_spin, own[1]):
            typed = bool(self._load_edited)
            self.message.emit(f"{self._display_name}: the mode or level shown "
                              + ("is typed and not applied" if typed else "is not the load's now")
                              + f": the input would go on in {own[0]} at {own[1]:g}. "
                              + ("Click Apply first." if typed else "Look again."))
            if not typed:
                self._paint_outputs()
            return None
        return {"expected_mode": own[0], "expect_level": own[1]}

    def request_load_read(self, *, kind: str = "read", then: Callable[[str], None] | None = None) -> None:
        def done(res: Any, err: str) -> None:
            try:
                self._on_load_done(res, err)
            finally:
                if then is not None:
                    then(err)

        self._enqueue(kind, lambda drv: drv.read_input(), done)

    def _on_load_done(self, result: Any, error: str) -> None:
        """`_on_psu_done`, for the load."""
        (self._unread.add if error else self._unread.discard)(LOAD_INPUT)
        self._paint_outputs()
        out = self._painted_outputs.get(LOAD_INPUT)
        v, i, w = self._measured(LOAD_INPUT, out)
        self._last_summary = ("no reading" if error else
                              f"{(out or _Output()).text} {_format_value(v, 'V')} {_format_value(i, 'A')} "
                              f"{_format_value(w, 'W')}")
        if not self._closed:
            self.readings_updated.emit({"voltage": (v, "V"), "current": (i, "A"), "power": (w, "W")})

    @Slot()
    def request_safe_state(self) -> None:
        """Priority fail-safe stop: cancels ALL queued ops (including queued Output ON/Apply) so nothing
        can re-enable outputs after it (B1), and never drops the click (C1). With a connection it goes at once, on
        the engine's urgent connection, whatever the queue is waiting for; without one it is the queue's next."""
        if self._poll_timer.isActive():
            self._resume_polling_after_safe = True
            self._poll_timer.stop()
        self._drop_queued("cancelled by safe state")
        driver = self._driver
        if isinstance(driver, OutputDriver) and not driver.link_lost:
            self._safe_asides += 1
            self._start_task(lambda d=driver: self._safe_state_on(d), lambda _r, _e: None,
                             self._on_safe_aside_finished, pool=urgent_pool())
        else:
            self._pending_safe_state = True
            self._pump_queue()
        self._paint_outputs()

    def _on_safe_state_done(self, results: Any, error: str, record: str = "") -> None:
        for r in results or ():
            (self._unsure.add if r.outcome == "failed" else self._unsure.discard)(r.channel)
        if error and not results:
            self._unsure |= set(self._outputs)
        should_resume = self._resume_polling_after_safe
        self._resume_polling_after_safe = False
        self._say_safe_state(results or [], error, record)
        if should_resume and not self._closed and not self._fenced:
            self._poll_timer.start()

    def _say_safe_state(self, results: list[SafeStateResult], error: str, record: str = "") -> None:
        unrecorded = (f" It could not be put on record ({record}): a restarted service would not know of it, and "
                      "nothing is switched on or changed until it can be." if record else "")
        if error:
            self.message.emit(f"{self._display_name}: SAFE STATE FAILED, outputs may still be ON. {error}"
                              f"{unrecorded}")
            return
        by_outcome = {outcome: ", ".join(r.channel for r in results if r.outcome == outcome)
                      for outcome in ("confirmed", "unconfirmed")}
        parts = []
        if by_outcome["confirmed"]:
            parts.append(f"{by_outcome['confirmed']} confirmed OFF")
        if by_outcome["unconfirmed"]:
            parts.append(f"{by_outcome['unconfirmed']} sent OFF (it cannot report itself: look at it, then click "
                         "Confirm OFF)")
        then = " and Confirm OFF" if by_outcome["unconfirmed"] else ""
        self.message.emit(f"{self._display_name}: safe state: {'; '.join(parts) or 'OFF sent'}. Nothing is switched "
                          f"on until you click Enable outputs again{then}.{unrecorded}")

    def request_rearm(self) -> None:
        """Enable it again after the Safe State the panel shows (refused if there has been another since)."""
        token = self._held("rearm", self._rearm_token())
        if token is None or token is _CHANGED:
            return
        revision, incarnation = token

        def done(_result: Any, error: str) -> None:
            if not error:
                waiting = self.outputs_to_confirm()
                self.message.emit(f"{self._display_name}: enabled again after the Safe State" + (
                    f"; {', '.join(waiting)} cannot report {'itself' if len(waiting) == 1 else 'themselves'}: look, "
                    "then click Confirm OFF before anything is switched on" if waiting else ""))

        self._enqueue("change", lambda drv: drv.rearm(revision, incarnation=incarnation), done)

    # ---- the program that controls or holds the instrument ------------------------------------------
    def _controller_of(self, view: EngineStatus | None) -> tuple[str, int, str, str] | None:
        """(session, epoch, "name (PID n)", incarnation) of another program in control in `view`; None: nobody
        else."""
        if view is None or view.controller is None or view.controller in self._sessions:
            return None
        who = f"{view.controller_name} (PID {view.controller_pid})" if view.controller_pid else \
            str(view.controller_name)
        return view.controller, view.epoch, who, view.incarnation

    def ask_release(self) -> None:
        if self._profile is not None and self._outputs:
            other = self._painted_controller
            self.message.emit(f"{self._display_name}: " + (
                "no other program controls it" if other is None else
                f"{other[2]} controls it, and a script cannot be asked to let go. Override takes it over: what "
                "it switched on is switched off first."))
            return

        def done(result: Any, error: str) -> None:
            if error:
                self.message.emit(f"{self._display_name}: {error}")
                return
            who, asked = result
            self.message.emit(f"{self._display_name}: " + (
                "no other program uses it" if who is None else f"asked {who} to let go" if asked else
                f"{who} does not listen for release requests. Override takes the instrument from it."))

        self._aside(self._ask_release_now, done)

    @property
    def has_outputs(self) -> bool:
        """A supply or load: Override is about the program in control of its outputs."""
        return self._profile is not None and bool(self._outputs)

    def _override_target(self) -> tuple[str, int, str, str] | None:
        """(GUI) The other program in control as painted, if the panel's own last look saw it too; else None,
        and said why."""
        other = self._painted_controller        # the one the label names
        own = self._controller_of(self._own_view)
        if self._own_view is None or (other is None) != (own is None) or (
                other is not None and (other[0], other[3]) != (own[0], own[3])):
            # the program shown in control is not the one the panel's own last look saw: look again
            self.message.emit(f"{self._display_name}: look at it first (Read), then Override")
            self._read_everything()
            return None
        if other is None:
            self.message.emit(f"{self._display_name}: no other program controls it")
            return None
        return other

    def override_question(self) -> tuple[tuple[str, int, str, str], str] | None:
        """(GUI) What to ask before an Override, and the program it is about (pass it back to `override`). None:
        there is nothing to ask (and it said why)."""
        other = self._override_target()
        if other is None:
            return None
        return other, f"Take control from {other[2]}? The outputs it has switched on go off first."

    def override(self, asked: tuple[str, int, str, str] | None = None) -> None:
        """`asked`: the program the person was asked about (`override_question`); if the one in control is not
        that one any more, as painted now (another program, engine or epoch), nothing is done."""
        if self.has_outputs:
            other = self._override_target()
            if other is None:
                return
            if asked is not None and asked != other:
                self.message.emit(f"{self._display_name}: what you were asked about changed while you answered "
                                  f"({asked[2]} then, {other[2]} now): nothing was done. Look at it, then Override "
                                  "again")
                return
            controller, epoch, who, incarnation = other

            def taken(result: Any, error: str) -> None:
                if not error:
                    self.message.emit(f"{self._display_name}: {_override_text(result, who)}")

            self._enqueue("change", lambda drv: drv.override(expected_controller=controller, expected_epoch=epoch,
                                                             incarnation=incarnation), taken)
            return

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
            other = entry.get("holder")
            return None if other is None else str(other.get("name", "?")), link.ask_release()

    def _override_now(self) -> dict | None:
        with self._service_connection() as (link, _entry):
            ended = link.override()
            link.release()
            return ended

    # ---- closing -----------------------------------------------------------------------------------
    def fence(self) -> None:
        """Closing: refuse new changes (an OFF, Confirm OFF and looking still go), drop queued ones."""
        if self._fenced:
            return
        self._fenced = True
        self._poll_was_active = self._poll_timer.isActive()
        self._poll_timer.stop()
        self._drop_queued("cancelled: MetriDeck is closing", keep=("off", "assess"))
        if isinstance(self._driver, OutputDriver):
            self._driver.refuse_to_switch_on(True)
        self._paint_outputs()

    def unfence(self) -> None:
        """The close was cancelled: back to normal."""
        if not self._fenced:
            return
        self._fenced = False
        if isinstance(self._driver, OutputDriver) and not self._closed:
            self._driver.refuse_to_switch_on(False)
        if self._poll_was_active and not self._closed:
            self._poll_timer.start()
        self._paint_outputs()

    def assess(self) -> None:
        """Look again at every output, after what is running or queued has ended, for a decision about closing."""
        if not self._outputs or self._closed:
            return
        self._assessing += 1

        def done(result: Any, error: str) -> None:
            self._assessing = max(0, self._assessing - 1)
            error = error or (getattr(result, "error", None) or "")      # the instrument did not answer
            self._unassessed = bool(error)
            if error:
                with self._adopt_lock:      # what was seen before may have changed: unknown until looked at again
                    self._mark_stale_locked()
                self.message.emit(f"{self._display_name}: could not look at it: {error}")
            self._paint_outputs()

        self._enqueue("assess", lambda drv: drv.status(measure=False), done)

    def assessing(self) -> bool:
        return self._assessing > 0

    def switch_off_for_closing(self) -> None:
        """An ordinary OFF for every output that is on or may be, whoever switched it on."""
        for ch, how, _view in self._left(unconfirmed=False):
            if ch == LOAD_INPUT:
                self.request_load_toggle(False)
            elif ch in self._psu_controls:
                self.request_psu_output(ch, False)

    def confirm_for_closing(self) -> None:
        for ch in self.outputs_to_confirm():
            self.request_confirm_off(ch)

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
        if isinstance(public.get("outputs"), dict):
            try:
                self._public = status_from(public["outputs"])
            except (KeyError, TypeError, ValueError) as exc:
                log.debug("%s: unreadable outputs status: %s", self._display_name, exc)
            else:
                self._take_published(self._public)
            self._paint_outputs()

    def _take_published(self, public: EngineStatus) -> None:
        """What the service publishes, shown in the order of everything else (`_show_locked`), if the tracker says
        so (`EngineTracker.published`): views of the engine the panel's own last look saw, or before any look of
        one engine only. Another engine's view, which may be of an older run or a newer one: nothing it says is
        taken, what is shown may be anything now (stale), and the panel looks. While that is unsettled nothing
        published is shown, the engine looked at before included."""
        with self._adopt_lock:
            verdict = self._tracker.published(public.incarnation, public.seq)
            if verdict == "show":
                self._show_locked(public)       # what another program did, too
            elif verdict == "doubt":
                self._mark_stale_locked()
        if verdict == "doubt" and not self._tracker.looking and not self._closed:
            self._look_for_conflict()

    def _look_for_conflict(self) -> None:
        """(GUI) Look, to settle which engine the panel is talking to."""
        self._tracker.looking = True
        self._read_everything(then=self._looked)

    def _looked(self, _error: str) -> None:
        """(GUI) The look `_look_for_conflict` started has ended. What it settled, it settled as it ended
        (`_look`); an engine that published after it started is looked at again (`_look_again_if_wanted`)."""
        self._tracker.looking = False

    def _look_again_if_wanted(self) -> None:
        """(GUI, after each operation) Another engine published after the last look started, and no look for that
        is under way: look again (not after a look that failed: the next view published does)."""
        if self._closed or self._tracker.looking:
            return
        with self._adopt_lock:
            wanted = self._tracker.wants_look()
        if wanted:
            self._look_for_conflict()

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
        if isinstance(driver, OutputDriver) and self._owns_driver:
            driver.refuse_to_switch_on(True)        # nobody would be there to see it
        if self.switching_off():
            return False
        self._close_when_idle()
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
        not_now = "#5b6475" if dark else "#aab2bf"      # the text of a button that does nothing now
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
        for label in (self._status_label, *self._muted_labels):
            label.setStyleSheet(f"color: {colours.muted(dark)};")
        self._reason_label.setStyleSheet(colours.style("red", dark))

        for btn in self._primary_buttons:
            btn.setStyleSheet(capture_style(dark))
        for btn in self._pill_buttons:
            btn.setStyleSheet(
                f"QPushButton {{ background: {pill_bg}; color: {pill_fg}; border: 1px solid {pill_border}; "
                f"border-radius: 5px; padding: 4px 10px; }}"
                f"QPushButton:disabled {{ color: {not_now}; }}"
                f"QPushButton:checked {{ background: {pill_checked_bg}; border: 1px solid {pill_checked_border}; "
                f"font-weight: 600; }}"
            )
        for row in self._rows.values():
            row.frame.setStyleSheet(f"#scpiRow {{ border: none; border-top: 1px solid {card_border}; }}")
            for side, corners in ((row.off, "border-top-left-radius: 5px; border-bottom-left-radius: 5px; "
                                            "border-right: none;"),
                                  (row.on, "border-top-right-radius: 5px; border-bottom-right-radius: 5px;")):
                fill, text = _MARKED[side.property("side")][dark]
                side.setStyleSheet(
                    f"QPushButton {{ background: {pill_bg}; color: {colours.muted(dark)}; padding: 4px 0px; "
                    f"border: 1px solid {pill_border}; border-radius: 0px; {corners} min-width: 46px; }}"
                    f"QPushButton:hover {{ color: {pill_fg}; }}"
                    f"QPushButton:disabled {{ color: {not_now}; }}"
                    f"QPushButton:checked {{ background: {fill}; color: {text}; font-weight: 700; }}"
                    f"QPushButton:focus {{ border: 1px solid {pill_checked_border}; }}")
        for btn in self._danger_buttons:
            btn.setStyleSheet(
                "QPushButton { background: #c93b3b; color: #ffffff; border: 1px solid #a82d2d; "
                "border-radius: 6px; padding: 6px 14px; font-weight: 600; }"
                "QPushButton:hover { background: #dc4646; }"
                "QPushButton:pressed { background: #a82d2d; }"
            )
