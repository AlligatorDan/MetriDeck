"""The Safe State button for the whole bench, and the window that says what became of every output.

It is asked for on a thread of its own and a connection of its own (`service/bench.py`), so it waits for nothing that this
window is doing. No question comes first. Each instrument it has locked is enabled again by itself."""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from functools import partial

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from ..instruments.models import get_model
from ..service.bench import BenchStop, ask_the_service
from ..service.whats_on import OnNow
from .. import colours
from .busy_popup import GOES_ON_TRYING, result_colour, result_text
from .notice import Notice

KEYS = "Ctrl+F12"                               # nothing else has it, and it changes nothing in a text field
NAME = "MetriDeck"                              # who it is said to be
SWITCHED = {"power_stimulus", "electronic_load", "aux_io"}
_TEXT, _UNDER_WAY = "Safe State", "Safe State…"
_FAILED = "SAFE STATE FAILED, outputs may still be on. Switch them off at the instruments."


def can_be_switched(model: object) -> bool:
    """A supply, a load or an I/O board: a Safe State is about it."""
    desc = get_model(model) if isinstance(model, str) else None
    return desc is not None and bool(desc.capabilities & SWITCHED)


class SafeStateButton(QPushButton):
    """`finished`: a `BenchStop`, once every output has answered or its time is over. `failed`: nothing is known."""

    finished, failed = Signal(object), Signal(str)
    _answered = Signal(object, str)

    def __init__(self, ask: Callable[[str], BenchStop] = ask_the_service, *, by: str = NAME) -> None:
        super().__init__(_TEXT)
        self.ask, self._by = ask, by
        self._running = 0
        self.setStyleSheet(colours.danger_button("3px 14px"))       # (the row of the tabs gives it no more height)
        self.setToolTip("Switch off every supply and load, and put every I/O board at its safe values, whoever controls them. "
                        f"At once, without a question ({KEYS}).")
        self.setFocusPolicy(Qt.TabFocus)        # a click leaves the cursor in the field where somebody is typing
        self.clicked.connect(lambda: self._go())
        self._answered.connect(self._has_answered, Qt.QueuedConnection)

    def sizeHint(self):  # noqa: N802 - Qt's name
        """As wide as its longer text, so that the tabs do not move."""
        size, metrics = super().sizeHint(), self.fontMetrics()
        size.setWidth(size.width() - metrics.horizontalAdvance(self.text()) + metrics.horizontalAdvance(_UNDER_WAY))
        return size

    def running(self) -> bool:
        return self._running > 0

    def _go(self) -> None:
        """(Not a daemon: MetriDeck does not end before it is through.)"""
        self._running += 1
        self.setText(_UNDER_WAY)
        threading.Thread(target=self._ask, name="metrideck-safe-state").start()

    def _ask(self) -> None:
        stop, error = None, ""
        try:
            stop = self.ask(self._by)
        except Exception as exc:  # noqa: BLE001 - it is shown
            error = str(exc) or type(exc).__name__
        with contextlib.suppress(RuntimeError):             # the window has gone, and nobody listens
            self._answered.emit(stop, error)

    @Slot(object, str)
    def _has_answered(self, stop: BenchStop | None, error: str) -> None:
        self._running -= 1
        if not self._running:
            self.setText(_TEXT)
        if stop is None:
            self.failed.emit(error)
        else:
            self.finished.emit(stop)


class WhatIsOn(QPushButton):
    """How many outputs are on, and which, beside the Safe State button. Hidden while MetriDeck knows of none: that is no
    promise that everything is off. `asked`: the instrument to show."""

    asked = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._first = ""
        self.setFlat(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(lambda: self.asked.emit(self._first))
        self.hide()

    def apply_theme(self, dark: bool) -> None:
        self.setStyleSheet(f"QPushButton {{ border: none; padding: 3px 6px; font-weight: 600; color: {colours.text('amber', dark)}; }}"
                           "QPushButton:hover, QPushButton:focus { text-decoration: underline; }")

    def show_these(self, found: list[OnNow]) -> None:
        sure = sum(one.sure for one in found)
        maybe = len(found) - sure
        self.setText(", ".join([f"{sure} on"] * bool(sure) + [f"{maybe} may be on"] * bool(maybe)))
        self.setToolTip("\n".join(one.text for one in found))
        self.setAccessibleDescription(self.toolTip())
        self._first = found[0].instrument if found else ""
        self.setVisible(bool(found))


class SafeStateInReach(QWidget):
    """The same button below a question that has to be answered first: the window behind it, with its own, takes no
    clicks until then. It goes with the question."""

    def __init__(self, question: QWidget, button: SafeStateButton) -> None:
        super().__init__(question, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.button = QPushButton(_TEXT)
        self.button.setStyleSheet(colours.danger_button("3px 14px"))
        self.button.setToolTip(button.toolTip())
        self.button.setFocusPolicy(Qt.NoFocus)
        self.button.clicked.connect(lambda: button.click())
        row.addWidget(self.button)
        self.adjustSize()
        self._place(question)

    def _place(self, question: QWidget) -> None:
        """Below it, or above if there is no room."""
        frame, screen = question.frameGeometry(), question.screen().availableGeometry()
        y = frame.bottom() + 4 if frame.bottom() + 4 + self.height() <= screen.bottom() else frame.top() - 4 - self.height()
        self.move(max(screen.left(), frame.right() - self.width()), max(screen.top(), y))


class SafeStateWindow(Notice):
    """What became of each output, and a way back for each instrument. `enable`: its id, and the number of the lock that is
    shown (up to 48 bits, which a Qt `int` cannot hold)."""

    enable = Signal(str, object)

    def __init__(self, parent: QWidget | None = None, *, can_enable: bool = True) -> None:
        """`can_enable` False: it only says what happened, and that the way back is in MetriDeck."""
        super().__init__(parent)
        self._can_enable = can_enable
        self.setWindowTitle("Safe State")
        self.rows: dict[str, _Row] = {}
        self._status: dict | None = None
        close = self.quiet(QPushButton("Close"))
        close.clicked.connect(self.hide)
        self.buttons_row.addStretch(1)
        self.buttons_row.addWidget(close)

    def show_stop(self, stop: BenchStop) -> None:
        outcomes = {r.outcome for r in stop.results}
        head, key = ("something may still be on", "red") if outcomes - {"confirmed", "unconfirmed"} else \
            ("look at what cannot report itself", "amber") if "unconfirmed" in outcomes else \
            ("everything is off or at its safe value", None) if outcomes else ("there was nothing to switch off", None)
        by_hand = any(r.outcome == "unconfirmed" and stop.locked.get(r.instrument) == "psu" for r in stop.results)
        lines = [(f"Safe State: {head}", key)]
        lines += [(result_text(r, stop.locked.get(r.instrument) == "io"), result_colour(r)) for r in stop.results]
        lines += [(GOES_ON_TRYING if key == "red" else "", None),
                  ("Once you have looked at it, click Confirm OFF on its card in Supplies & Loads." if by_hand else "", None)]
        lines += [(f"{ident}: the Safe State could not be put on record ({why}): a restarted service would not know of it.",
                   "amber") for ident, why in stop.record_errors.items()]
        how = "one by one" if self._can_enable else "in MetriDeck"
        lines += [(f"Everything is locked: nothing is switched on or changed until you enable it again, {how}."
                   if stop.locked else "", None)]
        self.rows = {ident: _Row(ident) for ident in stop.locked} if self._can_enable else {}
        for ident, row in self.rows.items():
            row.enable.connect(partial(self.enable.emit, ident))
        self._show_locks()
        self.show_lines([line for line, _key in lines], [key for _line, key in lines], self.rows.values())
        self.bring_up()

    def show_error(self, why: str) -> None:
        """The whole call failed: what became of any output is not known."""
        self.rows = {}
        self.show_lines([_FAILED, why[:1].upper() + why[1:]], ["red"])
        self.bring_up()

    def set_status(self, status: dict | None) -> None:
        self._status = status
        self._show_locks()

    def _show_locks(self) -> None:
        instruments = (self._status or {}).get("instruments") or {}
        for ident, row in self.rows.items():
            entry = instruments.get(ident) or {}
            row.show_lock(entry.get("outputs") or entry.get("io"))


class _Row(QWidget):
    """One instrument that is locked. `enable`: the number of the lock that was shown when the button went down."""

    enable = Signal(object)

    def __init__(self, ident: str) -> None:
        super().__init__()
        self._lock: int | None = None           # the lock that is shown, once it is known
        self._meant: int | None = None          # ... and that was shown when the button went down
        self._how = QLabel()
        self._again = Notice.quiet(QPushButton("Enable again"))
        self._again.pressed.connect(self._pressed)
        self._again.clicked.connect(self._clicked)
        name = QLabel(ident)
        name.setStyleSheet("font-weight: 600;")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 4, 0, 0)
        row.addWidget(name)
        row.addWidget(self._how)
        row.addStretch(1)
        row.addWidget(self._again)
        self.show_lock(None)

    def show_lock(self, view: dict | None) -> None:
        """`view`: of the supply, load or board, as the service publishes it. None: it does not."""
        latched = view is None or bool(view.get("latched"))
        known = view is not None and latched and not view.get("pending_stops")
        self._lock = view["stop_revision"] if known else None
        last = (view.get("last_stop") or view.get("lock")) if known else None       # (of a supply, or of a board)
        self._how.setText("enabled" if not latched else "locked" if not last else
                          f"locked by the Safe State of {last['by']} at {time.strftime('%H:%M:%S', time.localtime(last['at']))}")
        self._again.setEnabled(known or self._again.isDown())       # (disabled under the mouse it would lose the click)

    def _pressed(self) -> None:
        self._meant = self._lock

    def _clicked(self) -> None:
        if self._meant is not None:
            self.enable.emit(self._meant)
