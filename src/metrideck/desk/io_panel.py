"""One I/O board in the I/O tab: its head, a card each for its outputs, inputs and commands, the terminal, and its last error.

What it shows is what the board says (`show_view`), five times a second while the tab is open, and never what was only
clicked. What somebody clicks goes to the board's worker (`io_worker.py`), whose answer comes back in `show_done`."""
from __future__ import annotations

import os
import threading
from collections.abc import Callable
from functools import partial

from PySide6.QtCore import Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..auxio.check import check_board
from ..auxio.journal import about, in_full, when
from ..auxio.profile import IoProfile
from ..auxio.types import ErrorEntry, IoView, Value, Watched
from ..errors import DsoError
from ..instruments.registry import InstrumentConfig
from ..service.bench import BenchResult
from .. import colours
from .busy_popup import COMMAND, WaitingNote, result_text
from .io_check import CheckDialog
from .io_rows import CommandRow, InputRow, OutputRow
from .io_terminal import Terminal
from .io_worker import BoardWorker, Done
from .notice import Notice, see_through
from .rows import OneLine, shortened
from .status import NOT_CONNECTED, board_view

CONNECTING, TERMINAL_ONLY = "connecting…", "Terminal only…"
_NOTHING_KNOWN = "SOME OUTPUTS MAY NOT BE AT THEIR SAFE VALUES"
_TITLE = 40                 # so many letters of the board's name
_SIDE_BY_SIDE_FROM = 980    # pixels: in a narrower window the terminal stands below the controls
_TERMINAL_KEEPS = 480       # pixels, however much the rows need


def open_file(path: object) -> str:
    """In whatever program the person uses for such files. What to say if there is none."""
    opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
    return "" if opened else f"No program opens {path} by itself: open it in a text editor."


class IoPanel(QWidget):
    """`config`: the board as the instrument list has it. Its description is there once `set_profile` was called."""

    message = Signal(str)
    busy = Signal(str)              # another program controls the board, so this change was not sent
    changing = Signal()             # a person's change goes out
    state_changed = Signal()        # `state()` is another one
    terminal_only = Signal()        # somebody wants to use its port without its file (`io_port.py`)
    _checks = Signal(str)           # a step of a check, from the thread that does it

    def __init__(self, config: InstrumentConfig, worker: BoardWorker, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config, self.worker = config, worker
        self.profile: IoProfile | None = None
        self.outputs: dict[str, OutputRow] = {}
        self.inputs: dict[str, InputRow] = {}
        self.commands: dict[str, CommandRow] = {}
        self.errors_window: ErrorsWindow | None = None
        self.check_window: CheckDialog | None = None
        self._check_is_over = threading.Event()     # somebody has stopped it
        self._me_pid = os.getpid()
        self._view: IoView | None = None            # what this panel sees itself
        self._published: IoView | None = None       # what the service says about the board to everybody
        self._unusable = ""                         # what is wrong with its description file
        self._failed = ""                           # why it cannot be looked at
        self._said = ("", "red")                    # what became of the last click that belongs to no row, and its colour
        self._looking = self._disconnected = False  # the tab is open; somebody has clicked Disconnect
        self._file_has_changed = self._fenced = False
        self._meant: int | None = None              # the lock that was shown when Enable again went down
        self._answers: dict[int, Callable[[Done], None]] = {}
        self._newest: dict[str, int] = {}           # the last click on each output
        self._shown: tuple | None = None
        self._needs, self._shared = 0, (0, 0)       # pixels for the rows; how the width is shared between them and the terminal
        self._dragged = False                       # somebody has decided about that
        self._dark = True
        self._build()
        self.apply_theme(True)

    # ---- what it is made of ------------------------------------------------------------------------------------
    def _build(self) -> None:
        self._title = QLabel(shortened(self.config.id, _TITLE))
        self._title.setTextFormat(Qt.PlainText)
        self._address = QLabel(f"{self.config.id} · {self.config.endpoint}")
        self._address.setTextFormat(Qt.PlainText)
        self._address.setObjectName("ioBadge")
        self.words, self.timer = OneLine(), OneLine()
        self.enable_button = QPushButton("Enable again")
        self.enable_button.pressed.connect(self._enable_goes_down)
        self.enable_button.clicked.connect(self._enable)
        self.check_button = QPushButton("Check board…")
        self.check_button.setToolTip("Set the outputs you choose, read them back, and see whether the board goes safe by itself.")
        self.check_button.clicked.connect(self._open_check)
        self.only_button = QPushButton(TERMINAL_ONLY)
        self.only_button.setToolTip("Send it something although it does not say who it is, with another speed for example.")
        self.only_button.clicked.connect(lambda: self.terminal_only.emit())
        self.safe_button = QPushButton("All safe")
        self.safe_button.setToolTip("Every output to its safe value, at once, whatever else is going on.")
        self.safe_button.clicked.connect(self._make_safe)
        self.connection_button = QPushButton()
        self.connection_button.clicked.connect(self._connect_or_disconnect)
        self.more_button = QPushButton("⋯")
        self.more_button.setAccessibleName("More")
        self.more_button.setStyleSheet("QPushButton::menu-indicator { image: none; width: 0; }")
        self.more_button.setEnabled(False)
        menu = QMenu(self.more_button)
        menu.addAction("Edit file").triggered.connect(lambda: self._edit_file())
        menu.addAction(TERMINAL_ONLY).triggered.connect(lambda: self.terminal_only.emit())
        self.more_button.setMenu(menu)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._title)
        head.addWidget(self._address)
        head.addStretch(1)
        for button in (self.enable_button, self.only_button, self.check_button, self.safe_button, self.connection_button,
                       self.more_button):
            button.setCursor(Qt.PointingHandCursor)
            head.addWidget(button)
        below = QHBoxLayout()
        below.setSpacing(12)
        below.addWidget(self.words)
        below.addWidget(self.timer)
        below.addStretch(1)

        self.reason = QLabel()
        self.reason.setTextFormat(Qt.PlainText)
        self.reason.setWordWrap(True)
        self._changed_label = QLabel("Its description file has changed.")
        self.new_file_button = QPushButton("Use the new file")
        self.new_file_button.setToolTip("Check it, and connect anew with it. The outputs have to be at their safe values.")
        self.new_file_button.clicked.connect(self._use_new_file)
        self._changed = QWidget()
        changed = QHBoxLayout(self._changed)
        changed.setContentsMargins(0, 0, 0, 0)
        changed.addWidget(self._changed_label)
        changed.addWidget(self.new_file_button)
        changed.addStretch(1)
        self.note = WaitingNote()
        content = QWidget()
        self._cards = QVBoxLayout(content)
        self._cards.setSizeConstraint(QLayout.SetMinimumSize)
        self._cards.setContentsMargins(0, 0, 0, 0)
        self._cards.setSpacing(10)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(content)
        see_through(self.scroll)
        self.terminal = Terminal(None, name=self.config.id)
        self.terminal.line.connect(self._type)
        self.terminal.read.connect(self._read_registers)
        self.terminal.write.connect(self._write_register)
        self.split = QSplitter(Qt.Horizontal)
        self.split.setHandleWidth(10)
        self.split.setChildrenCollapsible(False)
        self.split.setStyleSheet("QSplitter::handle { background: transparent; }")
        self.split.splitterMoved.connect(self._has_dragged)
        for at, side in enumerate((self.scroll, self.terminal)):
            self.split.addWidget(side)
            self.split.setStretchFactor(at, 1)
        self.split.setSizes([1000, 1000])
        # Styled labels and the vertical scrollbar can change the required width after the first view.
        self.scroll.horizontalScrollBar().rangeChanged.connect(self._share_the_width)

        self.last_error = OneLine()
        self.errors_button = QPushButton("All errors…")
        self.errors_button.clicked.connect(self._ask_for_the_errors)
        self._foot = QWidget()
        foot = QHBoxLayout(self._foot)
        foot.setContentsMargins(0, 0, 0, 0)
        foot.addWidget(self.last_error, 1)
        foot.addWidget(self.errors_button)

        whole = QVBoxLayout(self)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.setSpacing(8)
        whole.addLayout(head)
        whole.addLayout(below)
        whole.addWidget(self._changed)
        whole.addWidget(self.reason)
        whole.addWidget(self.note)
        whole.addWidget(self.split, 1)
        whole.addWidget(self._foot)

    @property
    def title(self) -> str:
        return self.config.id if self.profile is None else self.profile.display_name

    @Slot(object)
    def set_profile(self, profile: IoProfile) -> None:
        """The description that is in force. If it is the same as before, what somebody has typed stays."""
        if self.profile is not None and (profile.text, profile.data) == (self.profile.text, self.profile.data):
            return
        self.profile = profile
        self.more_button.setEnabled(True)
        self._title.setText(shortened(self.title, _TITLE))
        self._title.setToolTip(self.title if len(self.title) > _TITLE else "")
        self.timer.say("" if not profile.outputs else
                        f"goes safe by itself after {profile.settings.timeout_s:g} s" if profile.goes_safe_by_itself else
                        "stays on if this PC fails")
        for button in (self.check_button, self.safe_button):
            button.setVisible(bool(profile.outputs))
        self.terminal.use(profile)
        self._drop_the_check_window()                           # (it asks for the outputs of the old one)
        self._build_cards(profile)
        self._needs = 0
        self.apply_theme(self._dark)
        self._show_everything()
        self._cards.activate()
        self._share_the_width()

    def _build_cards(self, of: IoProfile) -> None:
        while (item := self._cards.takeAt(0)) is not None:
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        channels = [*of.outputs.values(), *of.inputs.values()]
        names = [*of.outputs, *of.inputs, *of.actions]
        self.outputs = {name: OutputRow(spec, names, channels, lambda value, n=name: self._set(n, value))
                        for name, spec in of.outputs.items()}
        self.inputs = {name: InputRow(spec, names, channels) for name, spec in of.inputs.items()}
        self.commands = {name: CommandRow(spec, names, lambda params, n=name: self._run(n, params))
                         for name, spec in of.actions.items()}
        for title, rows in (("Outputs", self.outputs), ("Inputs", self.inputs), ("Commands", self.commands)):
            if rows:
                card = QGroupBox(title)
                body = QVBoxLayout(card)
                body.setContentsMargins(10, 4, 10, 4)
                body.setSpacing(2)
                for row in rows.values():
                    body.addWidget(row)
                self._cards.addWidget(card)
        self._cards.addStretch(1)

    # ---- how it is ---------------------------------------------------------------------------------------------
    def state(self) -> tuple[str, str]:
        """The colour of its dot, and the same in words."""
        if self._unusable:
            return board_view(None, self._me_pid, self._unusable)
        if self._looking and not self._disconnected:
            if self._failed:
                return "red", NOT_CONNECTED
            if self._view is None or self._view.contact == "closed" and self._view.lock is None:
                return "grey", CONNECTING
            return board_view(self._view, self._me_pid)
        return board_view(self._published, self._me_pid)

    def why_not_ask(self) -> str:
        """Why the board cannot even be asked anything just now; "" if it can."""
        if self._fenced:
            return "MetriDeck is closing"
        if self._unusable:
            return "the board cannot be used"
        if self._view is None or self._view.contact == "closed":
            return "the board is not connected"
        return "the board is being checked" if self.check_window is not None and self.check_window.running else ""

    def why_not(self) -> str:
        """Why nothing can be changed just now; "" if it can."""
        if (why_not := self.why_not_ask()) or self._view is None:
            return why_not
        if self._view.contact == "lost":
            return "there is no contact with the board"
        return "the board is locked: enable it again first" if self._view.latched else ""

    def set_looking(self, on: bool) -> None:
        """The tab is open with this board in it, or not any more: then what was seen last is no longer what is so."""
        self._looking, self._view, self._failed = bool(on), None, ""
        self._show_everything()

    def fence(self, on: bool) -> None:
        """MetriDeck is closing, or not after all: no change is begun any more, and a check ends now."""
        if on:
            self.stop_the_check()
        self._fenced = bool(on)
        self.worker.fence(on)
        self._show_state()

    def set_status(self, published: IoView | None, me_pid: int, unusable: str = "") -> None:
        """What the service says about it."""
        self._published, self._me_pid, self._unusable = published, me_pid, unusable
        self._show_state()

    @Slot(object)
    def show_watched(self, got: Watched) -> None:
        self.terminal.add(got.messages, got.missed)
        if self._looking and not self._disconnected:            # (else it was on its way)
            self.show_view(got.view)

    def show_view(self, view: IoView | None) -> None:
        if self._disconnected:
            return
        self._view, self._failed = view, ""
        self._show_everything()

    @Slot(str)
    def show_failure(self, why: str) -> None:
        """It cannot be looked at."""
        self._view, self._failed = None, why
        self._show_everything()

    def _show_everything(self) -> None:
        view = self._view
        said = {} if view is None else {out.channel: out for out in view.outputs}
        read = {} if view is None else {r.channel: r for r in view.inputs}
        for name, row in self.outputs.items():
            row.show_output(said.get(name))
        for name, row in self.inputs.items():
            row.show_reading(read.get(name))
        self._show_state()
        self._share_the_width()

    def _show_state(self) -> None:
        """All but the values. (Only if something of it has changed: this comes five times a second.)"""
        view, why_not, state = self._view, self.why_not(), self.state()
        reason = " ".join(filter(None, (self._said[0], self._unusable or self._failed or (view.note if view else ""))))
        colour = self._said[1] if self._said[0] else "red" if self._unusable or self._failed or state[0] == "red" else "amber"
        shown = (state, why_not, reason, colour, self._disconnected, view is not None and view.latched,
                 view and view.last_error, self._dark, id(self.profile), self._file_has_changed)
        if shown == self._shown:
            return
        before, self._shown = self._shown, shown
        self.words.say(state[1])
        self.words.setStyleSheet(colours.style("muted" if state[0] == "grey" else state[0], self._dark) + " font-weight: 600;")
        self.reason.setText(reason)
        self.reason.setStyleSheet(colours.style(colour, self._dark))
        self.reason.setVisible(bool(reason))
        for row in (*self.outputs.values(), *self.commands.values()):
            row.allow(why_not)
        self.terminal.allow(why_not, self.why_not_ask())
        self.check_button.setEnabled(not why_not)
        if self.check_window is not None:
            self.check_window.allow(why_not)
        self._changed.setVisible(self._file_has_changed and not self._disconnected)
        self.new_file_button.setEnabled(self.check_window is None or not self.check_window.running)
        self.enable_button.setVisible(bool(view and view.latched) or self.enable_button.isDown())
        self.only_button.setVisible(bool(view and view.contact == "lost"))
        self.connection_button.setText("Connect" if self._disconnected else "Disconnect")
        self.connection_button.setToolTip("" if self._disconnected else
                                          "Close the port, so that another program can use it, to upload firmware for example.")
        last = view.last_error if view is not None else None
        self.last_error.say("" if last is None else f"Last error {when(last.last_at)}: {about(last)}")
        self._foot.setVisible(last is not None)
        if before is None or before[0] != state:
            self.state_changed.emit()

    # ---- what somebody clicks ----------------------------------------------------------------------------------
    def _ask(self, number: int, then: Callable[[Done], None]) -> None:
        """What was asked for with this number is answered by `then`. (That comes with the next event at the earliest.)"""
        self._say("")
        self._answers[number] = then

    @Slot(object)
    def show_done(self, done: Done) -> None:
        then = self._answers.pop(done.number, None)
        if done.held:
            self.busy.emit(done.what)
        if then is not None:
            then(done)

    def _say(self, text: str, colour: str = "red") -> None:
        self._said = text, colour
        self._show_state()

    def _set(self, name: str, value: Value) -> None:
        self.changing.emit()
        number = self._newest[name] = self.worker.ask(name, lambda board: board.set(name, value))
        self._ask(number, partial(self._is_set, name))

    def _is_set(self, name: str, done: Done) -> None:
        if name in self.outputs and self._newest[name] == done.number:      # (else somebody has clicked again since)
            self.outputs[name].is_done("" if done.held else done.error)

    def _run(self, name: str, params: dict[str, Value]) -> None:
        self.changing.emit()
        self._ask(self.worker.ask(COMMAND + name, lambda board: board.run(name, **params)), partial(self._has_run, name))

    def _has_run(self, name: str, done: Done) -> None:
        if name in self.commands:
            self.commands[name].is_done(None if done.error else done.result or {}, "" if done.held else done.error)

    def _type(self, text: str) -> None:
        self.changing.emit()
        self._ask(self.worker.type_line(text), lambda done: self.terminal.line_is_done(
            text, not done.error or done.uncertain, "" if done.held else done.error))

    def _read_registers(self, device: int, table: str, address: int, count: int) -> None:
        self._ask(self.worker.read_registers(device, table, address, count), lambda done: (
            self.terminal.registers.read_failed(done.error) if done.error else
            self.terminal.registers.show_words(device, table, address, done.result)))

    def _write_register(self, device: int, table: str, address: int, words: list[int]) -> None:
        self.changing.emit()
        self._ask(self.worker.write_register(device, table, address, words), lambda done:
                  self.terminal.registers.write_is_done(not done.error, "" if done.held else done.error))

    def _make_safe(self) -> None:
        self._ask(self.worker.make_safe(lock=False), self._is_safe)

    def _is_safe(self, done: Done) -> None:
        if done.error:
            return self._say(f"{_NOTHING_KNOWN}. {done.error}")
        bad = sorted((r for r in done.result if r.outcome != "confirmed"), key=lambda r: r.outcome != "failed")
        self._say(". ".join(result_text(BenchResult(self.config.id, r.channel, r.outcome, r.detail), True) for r in bad),
                  "red" if any(r.outcome == "failed" for r in bad) else "amber")

    def _enable_goes_down(self) -> None:
        self._meant = None if self._view is None else self._view.stop_revision

    def _enable(self) -> None:
        if self._meant is not None:
            self.enable_again(self._meant)

    def enable_again(self, revision: int) -> None:
        """After the Safe State with this number, and no later one."""
        self._ask(self.worker.ask("Enable again", lambda board: board.rearm(revision)), self._is_enabled)

    def _is_enabled(self, done: Done) -> None:
        self._say(done.error)
        if done.error and not self.isVisible():
            self.message.emit(f"{self.config.id}: {done.error}")

    def _connect_or_disconnect(self) -> None:
        if self._disconnected:
            self._disconnected = False
            self.worker.connect_again()
            self._show_everything()
        else:
            self._ask(self.worker.let_go(), self._has_let_go)

    def _has_let_go(self, done: Done) -> None:
        if done.error:
            return self._say(done.error, "amber")
        self._disconnected, self._view, self._failed = True, None, ""
        self._show_everything()

    # ---- testing a finished board --------------------------------------------------------------------------------
    def _open_check(self) -> None:
        if self.check_window is None and self.profile is not None:
            self.check_window = CheckDialog(self.profile, self.config, self)
            self.check_window.start.connect(self._check)
            self.check_window.stop.connect(self._stop_checking)
            self._checks.connect(self.check_window.say)
        self.check_window.allow(self.why_not())
        self.check_window.bring_up()

    def _drop_the_check_window(self) -> None:
        if self.check_window is not None:
            self.stop_the_check()
            self.check_window.deleteLater()
            self.check_window = None

    def _check(self, wanted: dict[str, Value]) -> None:
        stopped = self._check_is_over = threading.Event()

        def say(text: str) -> None:
            if stopped.is_set():                            # (before "All safe" has reached the board)
                raise DsoError("the check was stopped")
            self._checks.emit(text)
        self.changing.emit()
        self._ask(self.worker.ask("a check", lambda board: check_board(board, wanted, say)), self._is_checked)

    def _stop_checking(self) -> None:
        self._check_is_over.set()
        self._make_safe()

    def _is_checked(self, done: Done) -> None:
        if self.check_window is not None:
            if done.result is not None:
                self.check_window.show_result(done.result)
            else:
                self.check_window.show_error("" if done.held else done.error)
        self._show_state()

    def stop_the_check(self) -> None:
        """If one is under way: it ends now, with everything safe."""
        if self.check_window is not None:
            self.check_window.reject()

    # ---- its description file ------------------------------------------------------------------------------------
    @Slot(bool)
    def show_file_changed(self, changed: bool) -> None:
        """It says something else now than what is in force."""
        self._file_has_changed = changed
        self._show_state()

    @Slot(bool)
    def show_file_gone(self, gone: bool) -> None:
        if gone and self.profile is not None:
            self._say(f"The description file {self.profile.source} is gone. MetriDeck goes on with what it said, but cannot "
                      "open this board again without it", "amber")

    def _use_new_file(self) -> None:
        self._ask(self.worker.use_new_file(), lambda done: self._say(done.error, "amber"))

    def _edit_file(self) -> None:
        if self.profile is not None:
            self._say(open_file(self.profile.source), "amber")

    # ---- what went wrong lately ----------------------------------------------------------------------------------
    def _ask_for_the_errors(self) -> None:
        self._ask(self.worker.ask("the errors", lambda board: board.errors()), self._show_errors)

    def _show_errors(self, done: Done) -> None:
        if done.error:
            return self._say(done.error)
        if self.errors_window is None:
            self.errors_window = ErrorsWindow(self.title, self)
        self.errors_window.show_errors(done.result)

    # ---- its looks ---------------------------------------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        way = Qt.Horizontal if self.width() >= _SIDE_BY_SIDE_FROM else Qt.Vertical
        if way != self.split.orientation():
            self._dragged, self._shared = False, (0, 0)
            self.split.setOrientation(way)
            self.split.setSizes([1000, 1000])
        # A scrollbar may also have asked for space mid-resize, before the splitter resized its children.
        self._shared = (0, 0)
        self._share_the_width()

    def _has_dragged(self, _to: int, _which: int) -> None:
        self._dragged = True

    def _share_the_width(self) -> None:
        """Halves, or if the rows need more, that, as long as the messages can still be read."""
        if self._dragged or self.split.orientation() != Qt.Horizontal:
            return
        self._cards.activate()
        self._needs = max(self._needs, self.scroll.widget().minimumSizeHint().width()
                          + self.scroll.verticalScrollBar().sizeHint().width())     # (never less again: it is not to jump)
        both = self.width() - self.split.handleWidth()
        rows = max(both // 2, min(self._needs, both - _TERMINAL_KEEPS))
        if (rows, both) != self._shared:
            self._shared = rows, both
            self.split.setSizes([rows, both - rows])
            self._cards.activate()

    def apply_theme(self, dark: bool) -> None:
        if bool(dark) != self._dark and self.check_window is not None and not self.check_window.running:
            self._drop_the_check_window()                       # (it is made with the colours of the theme)
        self._dark = bool(dark)
        self._title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        self._address.setStyleSheet(colours.style("muted", self._dark))
        self.timer.setStyleSheet(colours.style("muted", self._dark))
        self.last_error.setStyleSheet(colours.style("muted", self._dark))
        self.safe_button.setStyleSheet(colours.danger_button())
        self._changed_label.setStyleSheet(colours.style("amber", self._dark) + " font-weight: 600;")
        self.note.apply_theme(self._dark)
        self.terminal.apply_theme(self._dark)
        for row in (*self.outputs.values(), *self.inputs.values(), *self.commands.values()):
            row.apply_theme(self._dark)
        self._show_state()


class ErrorsWindow(Notice):
    """The last 100 errors of a board, the newest at the bottom."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Errors of {title}")
        self.setMinimumWidth(760)
        self._title = title
        copy, close = self.quiet(QPushButton("Copy")), self.quiet(QPushButton("Close"))
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self._text.toPlainText()))
        close.clicked.connect(self.hide)
        self.buttons_row.addWidget(copy)
        self.buttons_row.addStretch(1)
        self.buttons_row.addWidget(close)

    def show_errors(self, entries: list[ErrorEntry]) -> None:
        self._text = QPlainTextEdit("\n".join(map(in_full, entries)))
        self._text.setReadOnly(True)
        self._text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._text.setMinimumHeight(320)
        self.show_lines([f"Errors of {self._title}", "The newest is at the bottom."], more=[self._text])
        self.bring_up()
        self._text.verticalScrollBar().setValue(self._text.verticalScrollBar().maximum())
