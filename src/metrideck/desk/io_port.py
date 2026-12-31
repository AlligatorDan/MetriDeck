"""A terminal for what has no working description file, in the I/O tab: the window that asks which port that is
(`OpenPortDialog`), what is shown of one that is open (`PortTerminal`), and the thread that talks to it (`PortWorker`).

The service has the port (`service/bare_port.py`). MetriDeck sends only what somebody types there."""
from __future__ import annotations

import itertools
import logging
import re
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import asdict
from functools import partial
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtWidgets import QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..auxio.profile import IoProfile
from ..errors import DsoError, ServiceGone, UncertainExecution
from ..instruments import registry
from ..instruments.registry import InstrumentConfig, load_instruments
from ..service.bare_port import BarePortClient, PortSettings, checked, profile_for, where
from .. import colours
from ..config import DeskConfig
from .io_terminal import Terminal
from .io_worker import LINE, REGISTER, Done
from .setup_form import NoWheelCombo

log = logging.getLogger("metrideck.desk")

ONLY = "Terminal only: MetriDeck does not know what is switched on here, and makes nothing safe."
OPENING = "opening…"
_EVERY_S = 0.1                          # so often it is asked what has come
_SERVICE_HAS_GONE = "the MetriDeck service has ended, and the port was closed with it"
_FREE = "For a device without a description file. MetriDeck sends it only what you type."
_OF_A_BOARD = ("Meanwhile MetriDeck asks this board nothing, and no script can use it. If you send anything, every output is made "
               "safe once the terminal is closed and the board says who it is.")
_SPEEDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)


def _words(exc: Exception) -> str:
    return _SERVICE_HAS_GONE if isinstance(exc, ServiceGone) else str(exc) or type(exc).__name__


# ---- the thread ----------------------------------------------------------------------------------------------------------
class PortWorker(QObject):
    """One port, from `start` until it is closed: then it is over with this one. All calls return at once, but for `shutdown`
    and `wait_until_closed`. The signals come from its thread."""

    opened = Signal()
    closed = Signal(str)                # why; also if it could not be opened. Nothing comes after that
    seen = Signal(object, int)          # what has gone and come since the last time, and how many before that are missing
    done = Signal(object)               # `Done`

    def __init__(self, settings: PortSettings, instrument: str | None = None, *,
                 connect: Callable[..., BarePortClient] = BarePortClient) -> None:
        super().__init__()
        self._connect = partial(connect, settings, instrument)
        self._cond = threading.Condition()                      # guards what follows
        self._jobs: deque[tuple[int, str, Callable[[BarePortClient], Any]]] = deque()
        self._numbers = itertools.count(1)
        self._why = ""                                          # somebody wants it closed
        self._thread = threading.Thread(target=self._run, name=f"{settings.endpoint}-terminal", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def type_line(self, text: str) -> int:
        return self._add(LINE, lambda port: port.send(text))

    def read_registers(self, *place: Any) -> int:
        return self._add("the registers", lambda port: port.registers(*place))

    def write_register(self, *what: Any) -> int:
        return self._add(REGISTER, lambda port: port.write_register(*what))

    def _add(self, what: str, do: Callable[[BarePortClient], Any]) -> int:
        with self._cond:
            number = next(self._numbers)
            self._jobs.append((number, what, do))
            self._cond.notify_all()
        return number

    # ---- its end -----------------------------------------------------------------------------------------------
    def leave(self, why: str) -> None:
        with self._cond:
            self._why = self._why or why
            self._cond.notify_all()

    @property
    def leaves(self) -> bool:
        return bool(self._why)

    def has_ended(self) -> bool:
        return self._thread.ident is not None and not self._thread.is_alive()

    def wait_until_closed(self) -> None:
        """For a thread of its own."""
        if self._thread.ident is not None:
            self._thread.join()

    def shutdown(self, timeout_s: float = 2.0) -> bool:
        """False: it is not closed yet, ask again."""
        self.leave("MetriDeck was closed")
        if self._thread.ident is not None:
            self._thread.join(timeout_s)
        return not self._thread.is_alive()

    # ---- on its thread -----------------------------------------------------------------------------------------
    def _run(self) -> None:
        client = None
        try:
            client = self._connect()
            if not self._why:
                self._say(self.opened)
            why = self._keep_talking(client)
        except Exception as exc:  # noqa: BLE001 - it is said
            why = _words(exc)
        if client is not None:
            try:
                client.close()
            except DsoError as exc:                             # (then the service sees that it is gone)
                log.info("a terminal: %s", exc)
        self._say(self.closed, self._why or why)

    def _keep_talking(self, client: BarePortClient) -> str:
        """Why it does not go on."""
        last = 0
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._jobs or self._why, _EVERY_S)
                if self._why:
                    return self._why
                job = self._jobs.popleft() if self._jobs else None
            if job is not None:
                self._carry_out(client, *job)
            messages, missed = client.watch(last)
            if messages:
                last = messages[-1].number
                self._say(self.seen, messages, missed)
            if client.closed:
                return client.closed

    def _carry_out(self, client: BarePortClient, number: int, what: str, do: Callable[[BarePortClient], Any]) -> None:
        try:
            done = Done(number, what, do(client))
        except Exception as exc:  # noqa: BLE001 - it is said
            done = Done(number, what, None, _words(exc), uncertain=isinstance(exc, UncertainExecution))
        self._say(self.done, done)

    @staticmethod
    def _say(signal: Any, *what: Any) -> None:
        try:
            signal.emit(*what)
        except RuntimeError:                                    # (the window has gone)
            pass


# ---- one that is open --------------------------------------------------------------------------------------------------------
class PortTerminal(QWidget):
    """It opens the port as soon as it is there, and once more on "Open again". `make_worker`: gives a worker that has not been
    started. `instrument`, `board`: whose port that is, and what the file says about it."""

    state_changed = Signal()
    closes = Signal()                   # somebody is done with it

    def __init__(self, config: PortSettings, make_worker: Callable[[PortSettings, str | None], PortWorker],
                 instrument: str | None = None, board: IoProfile | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config, self.instrument, self._make_worker = config, instrument, make_worker
        self.title = "Terminal" if instrument is None else f"Terminal of {instrument}"
        self.is_open, self.why_closed = False, ""
        self._answers: dict[int, Callable[[Done], None]] = {}
        self._dark = True
        self._title, self._address = QLabel(self.title), QLabel(_in_words(config))
        self.words, self.bar, self.reason = QLabel(), QLabel(ONLY), QLabel()
        for label in (self._title, self._address, self.bar, self.reason):
            label.setTextFormat(Qt.PlainText)
        for label in (self.bar, self.reason):
            label.setWordWrap(True)
        self.bar.setObjectName("terminalOnly")
        self.again_button, self.close_button = QPushButton("Open again"), QPushButton("Close")
        self.again_button.clicked.connect(self._open)
        self.close_button.clicked.connect(self.closes)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._title)
        head.addWidget(self._address)
        head.addStretch(1)
        for button in (self.again_button, self.close_button):
            button.setCursor(Qt.PointingHandCursor)
            head.addWidget(button)
        self.terminal = Terminal(profile_for(config, board), name=re.sub(r"[^\w.-]+", "-", f"terminal {config.endpoint}"), bare=True)
        self.terminal.line.connect(self._type)
        self.terminal.read.connect(self._read)
        self.terminal.write.connect(self._write)
        whole = QVBoxLayout(self)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.setSpacing(8)
        whole.addLayout(head)
        for widget in (self.words, self.bar, self.reason):
            whole.addWidget(widget)
        whole.addWidget(self.terminal, 1)
        self.apply_theme(True)
        self._open()

    @Slot()
    def _open(self) -> None:
        self.is_open, self.why_closed = False, ""
        self.worker = self._make_worker(self.config, self.instrument)
        self.worker.opened.connect(self._is_open)
        self.worker.closed.connect(self._is_closed)
        self.worker.seen.connect(self.terminal.add)
        self.worker.done.connect(self._is_done)
        self.worker.start()
        self._show_state()

    def leave(self, why: str) -> None:
        """The port is closed, soon."""
        self.worker.leave(why)

    # ---- how it is ---------------------------------------------------------------------------------------------
    def state(self) -> tuple[str, str]:
        """The colour of its dot, and the same in words."""
        return ("green", "open") if self.is_open else ("red", "closed") if self.why_closed else ("grey", OPENING)

    @Slot()
    def _is_open(self) -> None:
        self.is_open = True
        self.terminal.say_nothing()
        self._show_state()

    @Slot(str)
    def _is_closed(self, why: str) -> None:
        self.is_open, self.why_closed = False, why
        waiting, self._answers = self._answers, {}
        for number, then in waiting.items():
            then(Done(number, "", None, f"not sent: {why}"))
        self._show_state()

    def _show_state(self) -> None:
        colour, words = self.state()
        self.words.setText(words)
        self.words.setStyleSheet(colours.style("muted" if colour == "grey" else colour, self._dark) + " font-weight: 600;")
        self.reason.setText(self.why_closed)
        self.reason.setVisible(bool(self.why_closed))
        self.again_button.setVisible(bool(self.why_closed))
        why_not = "" if self.is_open else self.why_closed or "the port is being opened"
        self.terminal.allow(why_not, why_not)
        self.state_changed.emit()

    # ---- what somebody sends -------------------------------------------------------------------------------------
    @Slot(object)
    def _is_done(self, done: Done) -> None:
        if (then := self._answers.pop(done.number, None)) is not None:
            then(done)

    @Slot(str)
    def _type(self, text: str) -> None:
        self._answers[self.worker.type_line(text)] = lambda done: self.terminal.line_is_done(
            text, not done.error or done.uncertain, done.error)

    @Slot(int, str, int, int)
    def _read(self, device: int, table: str, address: int, count: int) -> None:
        self._answers[self.worker.read_registers(device, table, address, count)] = lambda done: (
            self.terminal.registers.read_failed(done.error) if done.error else
            self.terminal.registers.show_words(device, table, address, done.result))

    @Slot(int, str, int, object)
    def _write(self, device: int, table: str, address: int, words: list[int]) -> None:
        self._answers[self.worker.write_register(device, table, address, words)] = lambda done: (
            self.terminal.registers.write_is_done(not done.error, done.error))

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        amber = colours.text("amber", self._dark)
        self._title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        self._address.setStyleSheet(colours.style("muted", self._dark))
        self.bar.setStyleSheet(f"#terminalOnly {{ color: {amber}; font-weight: 600; border: none; border-left: 3px solid {amber}; "
                               "padding: 2px 8px; }")
        self.reason.setStyleSheet(colours.style("red", self._dark))
        self.terminal.apply_theme(self._dark)
        colour, _words_ = self.state()
        self.words.setStyleSheet(colours.style("muted" if colour == "grey" else colour, self._dark) + " font-weight: 600;")


def _in_words(settings: PortSettings) -> str:
    """The port and how it is open: whoever tries one speed after the other sees which it is."""
    more = ["Modbus"] if settings.kind == "modbus" else []
    if where(settings.endpoint)[0] == "port":
        more += [f"{settings.baudrate} baud", *([f"parity {settings.parity}"] if settings.parity != "none" else []),
                 *(["2 stop bits"] if settings.stopbits == 2 else [])]
    return " · ".join((settings.endpoint, *more))


# ---- the window that asks -----------------------------------------------------------------------------------------------------
class _Choice(NoWheelCombo):
    def __init__(self, name: str, choices: Sequence[tuple[str, Any]]) -> None:
        super().__init__()
        self.setAccessibleName(name)
        self._values = [value for _text, value in choices]
        self.addItems([text for text, _value in choices])

    def value(self) -> Any:
        return self._values[self.currentIndex()]

    def choose(self, value: Any) -> None:
        self.setCurrentIndex(self._values.index(value))


def _last(config: DeskConfig) -> PortSettings:
    """What was open last. (Anybody may have edited that file.)"""
    try:
        return checked(PortSettings(**config.open_port))
    except (TypeError, ValueError):
        return PortSettings("text", "")


class OpenPortDialog(QDialog):
    """`make_terminal`: opens the port that was chosen (`PortTerminal` with these settings, the instrument's id and its
    description). `board`, `profile`: "Terminal only" for this one, whose port that is, as its file describes it. It blocks
    nothing."""

    opened = Signal(object)             # the `PortTerminal`

    def __init__(self, config: DeskConfig, make_terminal: Callable[[PortSettings, str | None, IoProfile | None], PortTerminal],
                 board: InstrumentConfig | None = None, profile: IoProfile | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open a port" if board is None else f"Terminal only: {board.id}")
        self.setModal(False)
        self.setMinimumWidth(420)
        self._config, self._make_terminal, self._board, self._profile = config, make_terminal, board, profile
        self._terminal: PortTerminal | None = None              # it is being opened
        self.kind = _Choice("kind", (("Text, line by line", "text"), ("Modbus registers", "modbus")))
        self.place, self.baudrate = NoWheelCombo(), NoWheelCombo()
        for box, name in ((self.place, "port or address"), (self.baudrate, "speed")):
            box.setEditable(True)
            box.setAccessibleName(name)
        self.place.lineEdit().setPlaceholderText("COM7 or 192.168.1.50:5025")
        self.baudrate.addItems([str(speed) for speed in _SPEEDS])
        self.parity = _Choice("parity", (("none", "none"), ("even", "even"), ("odd", "odd")))
        self.stopbits = _Choice("stop bits", (("1", 1), ("2", 2)))
        self.end_of_line = _Choice("end of line", (("\\n", "\n"), ("\\r\\n (println of an Arduino)", "\r\n"), ("\\r", "\r"), ("none", "")))
        self.dtr = _Choice("DTR", (("as the system does it", None), ("on", True), ("off", False)))
        self.dtr.setToolTip("Many Arduino boards start anew when it goes on.")
        self._about, self.said = QLabel(_FREE if board is None else _OF_A_BOARD), QLabel()
        for label in (self._about, self.said):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
        self.open_button, self.cancel_button = QPushButton("Open"), QPushButton("Cancel")
        self.open_button.setDefault(True)
        self.open_button.clicked.connect(self._open)
        self.cancel_button.clicked.connect(self.reject)

        form = QGridLayout()
        for row, (name, box) in enumerate((("Kind", self.kind), ("Port or address", self.place), ("Speed (baud)", self.baudrate),
                                           ("Parity", self.parity), ("Stop bits", self.stopbits),
                                           ("End of line", self.end_of_line), ("DTR", self.dtr))):
            form.addWidget(QLabel(name), row, 0)
            form.addWidget(box, row, 1)
        form.setColumnStretch(1, 1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.cancel_button)
        whole = QVBoxLayout(self)
        whole.setSpacing(10)
        for part in (self._about, form, self.said, buttons):
            whole.addWidget(part) if isinstance(part, QWidget) else whole.addLayout(part)
        dark = self.palette().window().color().lightness() < 128
        self._about.setStyleSheet(colours.style("muted", dark))
        self._colour = {"red": colours.style("red", dark), "muted": colours.style("muted", dark)}
        self.said.setVisible(False)
        whole.activate()
        self.resize(460, whole.totalMinimumHeightForWidth(460))
        self._say("")
        if board is None:
            self._offer_the_ports()
        self.show_settings(_last(config) if board is None else _of(board, profile))
        self.kind.currentIndexChanged.connect(self._paint)
        self.place.editTextChanged.connect(self._paint)
        self._paint()

    def _offer_the_ports(self) -> None:
        try:
            found = registry._computer_ports()
        except Exception as exc:  # noqa: BLE001 - no pyserial, or Windows is being difficult about its ports
            log.info("the COM ports could not be listed: %s", exc)
            return self._say("The COM ports could not be listed: type the port instead.")
        self.place.addItems(registry.free_ports(found, load_instruments()))

    # ---- what is chosen --------------------------------------------------------------------------------------------
    def settings(self) -> PortSettings:
        """`ValueError`: the speed is no number. (Whether there can be such a port, `checked` says.)"""
        speed = self.baudrate.currentText().strip()
        if not speed.isdecimal():
            raise ValueError(f"speed: {speed!r} is no whole number")
        return PortSettings(self.kind.value(), self.place.currentText().strip(), int(speed), self.parity.value(),
                            self.stopbits.value(), self.dtr.value(), self.end_of_line.value())

    def show_settings(self, settings: PortSettings) -> None:
        self.place.setCurrentText(settings.endpoint)
        self.baudrate.setCurrentText(str(settings.baudrate))
        for box, value in ((self.kind, settings.kind), (self.parity, settings.parity), (self.stopbits, settings.stopbits),
                           (self.dtr, settings.dtr), (self.end_of_line, settings.end_of_line)):
            box.choose(value)

    @Slot()
    def _paint(self, *_what: object) -> None:
        """What means nothing there cannot be chosen, and nothing at all while the port is being opened."""
        opening, serial = self._terminal is not None, not _is_an_address(self.place.currentText())
        for box, on in ((self.kind, True), (self.place, self._board is None), (self.baudrate, serial), (self.parity, serial),
                        (self.stopbits, serial), (self.dtr, serial), (self.end_of_line, self.kind.value() == "text"),
                        (self.open_button, True)):
            box.setEnabled(on and not opening)

    def _say(self, text: str, key: str = "red") -> None:
        self.said.setText(text)
        self.said.setVisible(bool(text))
        self.said.setStyleSheet(self._colour[key])
        layout = self.layout()
        layout.activate()                                       # (a reason that takes two lines needs room)
        self.resize(self.width(), max(self.height(), layout.totalMinimumHeightForWidth(self.width())))

    # ---- opening it -------------------------------------------------------------------------------------------------
    @Slot()
    def _open(self) -> None:
        try:
            settings = checked(self.settings())
        except ValueError as exc:
            return self._say(str(exc))
        self._say(OPENING, "muted")
        self._terminal = self._make_terminal(settings, None if self._board is None else self._board.id, self._profile)
        self._terminal.state_changed.connect(self._goes_on)
        self._paint()

    @Slot()
    def _goes_on(self) -> None:
        terminal = self._terminal
        if terminal is None or not (terminal.is_open or terminal.why_closed):
            return
        self._terminal = None
        terminal.state_changed.disconnect(self._goes_on)
        self._paint()
        if terminal.why_closed:
            terminal.deleteLater()
            return self._say(terminal.why_closed)
        if self._board is None:
            self._config.open_port = asdict(terminal.config)
            try:
                self._config.save()
            except OSError as exc:
                log.warning("could not save the settings of the port: %s", exc)
        self.accept()
        self.opened.emit(terminal)

    def reject(self) -> None:
        """If it is just being opened, it is closed as soon as that is through."""
        terminal, self._terminal = self._terminal, None
        if terminal is not None:
            terminal.leave("it was closed")
            terminal.deleteLater()
        super().reject()


def _of(board: InstrumentConfig, profile: IoProfile | None) -> PortSettings:
    """As its file describes it."""
    if profile is None:
        return checked(PortSettings("text", board.endpoint))
    s = profile.settings
    return checked(PortSettings("modbus" if profile.connection.startswith("modbus") else "text", board.endpoint, s.baudrate, s.parity,
                                s.stopbits, s.dtr, s.eol))


def _is_an_address(text: str) -> bool:
    if "." not in text and ":" not in text:                     # (somebody may still be typing "COM7")
        return False
    try:
        return where(text)[0] == "tcp"
    except ValueError:
        return False
