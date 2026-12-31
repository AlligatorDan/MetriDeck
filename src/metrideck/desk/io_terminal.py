"""The terminal beside the controls of an I/O board: every message between MetriDeck and the board, and below them a line to
type, or for a Modbus module the fields for its registers (`io_registers.py`). It sends nothing itself."""
from __future__ import annotations

import time
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from itertools import islice
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..auxio.messages import Message
from ..auxio.profile import IoProfile
from ..auxio.typed import check_line
from .. import colours
from .io_registers import RegisterForm

KEEPS = 2000                    # messages, as many as the service has
WARNING = "The limits of the file do not hold for what you type here, and nothing makes safe what the file does not describe."
_NOTES_AT = 32                  # characters of a message, before the column that says what it is about
_LINES_BACK = 100               # typed lines that the arrow keys bring back
_LEAST_HEIGHT = 96              # pixels: five messages
_MONOSPACE = "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 9pt;"
_COLOUR = {"?": "amber", "!": "red"}


def _one_line(text: str) -> str:
    """Whatever a board sends, no character of it starts a new line or disappears."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def _is_routine(entry: Message | int) -> bool:
    """What MetriDeck asks by itself, and the answer. (What fits nothing in the file, or went wrong, is news.)"""
    return isinstance(entry, Message) and entry.cause == "routine" and entry.way in "><"


class MessageList(QPlainTextEdit):
    """The last 2,000. A number among them: so many are missing there."""

    def __init__(self) -> None:
        super().__init__()
        self.kept: deque[Message | int] = deque(maxlen=KEEPS)
        self.modbus = self.bare = False             # `bare`: no file says what is routine, and each message what it is about
        self._hides_routine, self._lines, self._dark = True, 0, True
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setStyleSheet(f"QPlainTextEdit {{ {_MONOSPACE} }}")
        self.setAccessibleName("messages")
        self.setMinimumHeight(_LEAST_HEIGHT)
        self._follows = True                    # it stands at the end, and is to stay there whatever its size
        self.verticalScrollBar().valueChanged.connect(self._has_moved)
        self.verticalScrollBar().rangeChanged.connect(self._has_another_size)

    def add(self, messages: Sequence[Message], missed: int) -> None:
        """At the end it follows; elsewhere, what somebody reads stays where it is."""
        new: list[Message | int] = [missed, *messages] if missed else [*messages]
        if not new:
            return
        too_many = max(0, len(self.kept) + len(new) - KEEPS)
        dropped = sum(map(self._is_shown, islice(self.kept, too_many)))
        self.kept.extend(new)
        self._change(dropped, [entry for entry in new[-KEEPS:] if self._is_shown(entry)])

    def clear_all(self) -> None:
        self.kept.clear()
        self.show_all()

    def hide_routine(self, on: bool) -> None:
        self._hides_routine = bool(on)
        self.show_all()

    def show_all(self) -> None:
        self._follows = True
        self._change(self._lines, [entry for entry in self.kept if self._is_shown(entry)])

    def apply_theme(self, dark: bool) -> None:
        if bool(dark) != self._dark:
            self._dark = bool(dark)
            self.show_all()

    def _is_shown(self, entry: Message | int) -> bool:
        return not (self._hides_routine and _is_routine(entry))

    def _change(self, dropped: int, new: list[Message | int]) -> None:
        """So many lines less at the top, and these at the end."""
        bar = self.verticalScrollBar()
        reads, follows = bar.value(), self._follows
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        if dropped >= self._lines:
            cursor.select(QTextCursor.Document)
        else:
            cursor.movePosition(QTextCursor.NextBlock, QTextCursor.KeepAnchor, dropped)
        cursor.removeSelectedText()
        self._lines = max(0, self._lines - dropped)
        cursor.movePosition(QTextCursor.End)
        for entry in new:
            if self._lines:
                cursor.insertBlock()
            self._lines += 1
            self._write(cursor, entry)
        cursor.endEditBlock()
        bar.setValue(bar.maximum() if follows else max(0, reads - dropped))
        self._has_moved()

    def _has_moved(self, _value: int = 0) -> None:
        self._follows = self.verticalScrollBar().value() == self.verticalScrollBar().maximum()

    def _has_another_size(self, _least: int, most: int) -> None:
        if self._follows:
            self.verticalScrollBar().setValue(most)

    def _write(self, cursor: QTextCursor, entry: Message | int) -> None:
        if isinstance(entry, int):
            text = "1 message was left out here" if entry == 1 else f"{entry:,} messages were left out here"
            return cursor.insertText(text, self._format("muted"))
        at = datetime.fromtimestamp(entry.at + 0.0005)              # (a thousandth is cut off, not rounded)
        text, note = _one_line(entry.text), self._note(entry)
        line = f"{at:%H:%M:%S}.{at.microsecond // 1000:03d} {entry.way} {text}"
        cursor.insertText(line, self._format(_COLOUR.get(entry.way)))
        if note:
            cursor.insertText(" " * max(0, _NOTES_AT - len(text)) + "  " + _one_line(note), self._format("muted"))

    def _note(self, message: Message) -> str:
        if message.way == "?":
            return "answers no question that is waiting" if self.modbus else "not in the file"
        if self.modbus or self.bare or message.way == "!":
            return message.about
        return "typed" if message.cause == "typed" else ""

    def _format(self, key: str | None) -> QTextCharFormat:
        wanted = QTextCharFormat()
        if key is not None:
            wanted.setForeground(QColor(colours.muted(self._dark) if key == "muted" else colours.text(key, self._dark)))
        return wanted


class LineField(QLineEdit):
    """The arrow keys bring back what was typed before, and at last what stood there when they were first used."""

    def __init__(self) -> None:
        super().__init__()
        self._before: list[str] = []
        self._at, self._new = 0, ""             # which of them is shown; what is not one of them yet

    def is_sent(self) -> None:
        text = self.text()
        if self._before[-1:] != [text]:
            self._before = [*self._before, text][-_LINES_BACK:]
        self._at, self._new = len(self._before), ""
        self.clear()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt's name
        step = {Qt.Key_Up: -1, Qt.Key_Down: 1}.get(event.key())
        if step is None:
            return super().keyPressEvent(event)
        if self._at == len(self._before):
            self._new = self.text()
        at = min(len(self._before), max(0, self._at + step))
        if at != self._at:
            self._at = at
            self.setText(self._new if at == len(self._before) else self._before[at])


class Terminal(QGroupBox):
    """`line`: somebody wants this sent. `read`, `write`: as in `RegisterForm`. What became of it comes back in
    `line_is_done`, and in the functions of `registers`."""

    line = Signal(str)
    read = Signal(int, str, int, int)
    write = Signal(int, str, int, object)

    def __init__(self, profile: IoProfile | None, *, name: str = "board", bare: bool = False,
                 parent: QWidget | None = None) -> None:
        """`name`: for the file in which the messages can be saved. `bare`: of a port, and not of a board (`io_port.py`)."""
        super().__init__("Terminal", parent)
        self._name, self._profile, self._why_not, self._dark = name, None, "", True
        self.view, self.registers, self.field = MessageList(), RegisterForm(), LineField()
        self.registers.read.connect(self.read)
        self.registers.write.connect(self.write)
        self.hide_routine = QCheckBox("Hide routine polling")
        self.hide_routine.setToolTip("What MetriDeck asks by itself, and the answers. What fits nothing in the file is always shown.")
        self.hide_routine.setChecked(True)
        self.hide_routine.toggled.connect(self.view.hide_routine)
        above = QHBoxLayout()
        above.setSpacing(6)
        above.addWidget(self.hide_routine)
        above.addStretch(1)
        for text, click, tip in (("Copy", self._copy, "Everything that is shown."), ("Save…", self._save, "Everything that is shown."),
                                 ("Clear", self.clear, "Only here. The service still has them.")):
            button = QPushButton(text)
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip(tip)
            button.clicked.connect(lambda _checked=False, do=click: do())
            above.addWidget(button)
        self.field.setPlaceholderText("A line for the board")
        self.field.setAccessibleName("line to send")
        self.field.setStyleSheet(_MONOSPACE)
        self.field.returnPressed.connect(self._send)
        self.send_button = QPushButton("Send")
        self.send_button.setCursor(Qt.PointingHandCursor)
        self.send_button.clicked.connect(self._send)
        self._typing = QWidget()
        below = QHBoxLayout(self._typing)
        below.setContentsMargins(0, 0, 0, 0)
        below.setSpacing(8)
        below.addWidget(self.field, 1)
        below.addWidget(self.send_button)
        self.failure, self.warning = QLabel(), QLabel(WARNING)
        for label in (self.failure, self.warning):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
        whole = QVBoxLayout(self)
        whole.setContentsMargins(10, 6, 10, 8)
        whole.setSpacing(6)
        whole.addWidget(self.registers)
        whole.addLayout(above)
        whole.addWidget(self.view, 1)
        whole.addWidget(self._typing)
        whole.addWidget(self.failure)
        whole.addWidget(self.warning)
        self.view.bare = bare
        self.hide_routine.setVisible(not bare)
        self.warning.setVisible(not bare)
        self._fail("")
        self.registers.hide()
        self._typing.hide()
        if profile is not None:
            self.use(profile)
        self.apply_theme(True)

    def use(self, profile: IoProfile) -> None:
        """The description that is in force: it says whether the board has lines or registers. The messages stay."""
        self._profile, modbus = profile, profile.connection.startswith("modbus")
        self.registers.setVisible(modbus)
        self._typing.setVisible(not modbus)
        if modbus:
            self.registers.use(profile)
        if modbus != self.view.modbus:
            self.view.modbus = modbus
            self.view.show_all()

    # ---- the messages --------------------------------------------------------------------------------------------
    def add(self, messages: Sequence[Message], missed: int) -> None:
        """`missed`: so many before these are no longer kept."""
        self.view.add(messages, missed)

    def text(self) -> str:
        return self.view.toPlainText()

    def clear(self) -> None:
        self.view.clear_all()

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.text())

    def _save(self) -> None:
        self._fail("")
        name = f"{self._name} {time.strftime('%Y-%m-%d %H%M%S')}.txt"
        picker = QFileDialog(self)
        picker.setOption(QFileDialog.DontUseNativeDialog)
        picker.setOption(QFileDialog.DontConfirmOverwrite)  # ask without blocking Safe State
        picker.setAttribute(Qt.WA_DeleteOnClose)
        picker.setWindowTitle("Save the messages")
        picker.setAcceptMode(QFileDialog.AcceptSave)
        picker.setNameFilter("Text (*.txt)")
        picker.setDefaultSuffix("txt")
        picker.selectFile(str(Path.home() / name))
        messages = self.text() + "\n"
        picker.fileSelected.connect(lambda path: self._write(Path(path), messages))
        picker.show()

    def _write(self, path: Path, messages: str, *, replace: bool = False) -> None:
        try:
            with path.open("w" if replace else "x", encoding="utf-8") as stream:
                stream.write(messages)
        except FileExistsError as exc:
            if replace or not path.is_file():
                self._fail(f"The messages could not be saved: {exc}")
                return
            question = QMessageBox(QMessageBox.Question, "Save the messages", f"Replace {path}?",
                                   QMessageBox.Yes | QMessageBox.No, self)
            question.setDefaultButton(QMessageBox.No)
            question.setAttribute(Qt.WA_DeleteOnClose)
            question.setWindowModality(Qt.NonModal)
            question.finished.connect(lambda answer: self._write(path, messages, replace=True)
                                      if answer == QMessageBox.Yes else None)
            question.show()
        except OSError as exc:
            self._fail(f"The messages could not be saved: {exc}")

    # ---- a line ----------------------------------------------------------------------------------------------------
    def allow(self, why_not: str, why_not_read: str) -> None:
        """Why nothing can be sent just now, and why registers cannot even be read; "" if they can."""
        self._why_not = why_not
        self.send_button.setEnabled(not why_not)
        self.send_button.setToolTip(why_not)
        self.registers.allow(why_not, why_not_read)

    def _send(self) -> None:
        text = self.field.text()
        if not text.strip():
            return
        if self._why_not:
            return self._fail(f"not sent: {self._why_not}")
        try:
            check_line(text, self._profile)
        except ValueError as exc:
            return self._fail(f"not sent: {exc}")
        self._fail("")
        self.field.is_sent()
        self.line.emit(text)

    def line_is_done(self, text: str, sent: bool, why_not: str = "") -> None:
        """One that was not sent is back in the field, unless there is something else by now."""
        if not sent and not self.field.text():
            self.field.setText(text)
        elif why_not:
            why_not = f"{text}: {why_not}"
        if why_not:
            self._fail(why_not)

    def say_nothing(self) -> None:
        """What went wrong before does not matter any more."""
        self._fail("")

    def _fail(self, why: str) -> None:
        self.failure.setText(why)
        self.failure.setVisible(bool(why))

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.failure.setStyleSheet(colours.style("red", self._dark))
        self.warning.setStyleSheet(colours.style("muted", self._dark))
        self.view.apply_theme(self._dark)
        self.registers.apply_theme(self._dark)
