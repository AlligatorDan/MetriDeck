"""The capture bar's Name and notes: what the next capture in the library is called, and what it says.

Shared by the Capture tab (the Hantek) and the Fluke panels. It must never import `capture_tab`: the Hantek's
tab imports this module, not the other way round.
"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QProgressBar, QSizePolicy, QWidget

from .. import colours

DEFAULT_NAME = "Capture 1"
NAME_TIP = "Name of the next capture in the library. A number at the end counts up after each capture."
NOTES_PLACEHOLDER = "notes (optional)"
STATUS_HEIGHT = 44      # the progress / message row never changes height: the plot doesn't jump


def next_name(name: str) -> str:
    """The name after `name`: 'Capture 1' -> 'Capture 2', 'run 009' -> 'run 010'. A name with no number at its
    end does not count up ('scope' stays 'scope'), on the Hantek's page and on a meter's alike."""
    m = re.match(r"^(.*?)(\d+)$", name)
    if not m:
        return name
    head, num = m.groups()
    return f"{head}{int(num) + 1:0{len(num)}d}"


class CaptureMeta(QWidget):
    """'Name' and 'notes' on one row: the name of the next capture and the words that go with it."""

    def __init__(self, default_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._default = default_name
        self.name_edit = QLineEdit(default_name)
        self.name_edit.setToolTip(NAME_TIP)
        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText(NOTES_PLACEHOLDER)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("Name"))
        row.addWidget(self.name_edit, 2)
        row.addWidget(self.notes_edit, 3)

    def take(self) -> tuple[str, str]:
        """The name (stripped; the default when blank) and the notes, as a capture is requested."""
        return self.name_edit.text().strip() or self._default, self.notes_edit.text()

    def advance(self, saved_name: str) -> None:
        """After `saved_name` is saved: the field counts up - unless the person has typed something else since."""
        if self.name_edit.text().strip() == saved_name:
            self.name_edit.setText(next_name(saved_name))


class StatusRow(QWidget):
    """The bar's last row: what the meter or scope is doing (a busy bar with no number), or what went wrong.

    One row of fixed height, so the plot below it never moves. `clear()` leaves it empty."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._dark = True
        self._tone: str | None = None           # the colour of the message, when it is an error
        self.setFixedHeight(STATUS_HEIGHT)
        self.label = QLabel()
        self.label.setTextFormat(Qt.PlainText)
        self.label.setWordWrap(True)
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)            # indeterminate: the meter does not say how far it is
        self.progress.setTextVisible(False)
        self.progress.hide()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.label, 1)
        row.addWidget(self.progress, 1)

    def show_busy(self, text: str) -> None:
        self._tone = None
        self.label.setStyleSheet("")
        self.label.setText(text)
        self.progress.setRange(0, 0)
        self.progress.show()

    def show_error(self, text: str) -> None:
        self._tone = "red"
        self.progress.hide()
        self.label.setText(text)
        self.label.setStyleSheet(colours.style("red", self._dark))

    def clear(self) -> None:
        self._tone = None
        self.progress.hide()
        self.label.setStyleSheet("")
        self.label.setText("")

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        if self._tone is not None:
            self.label.setStyleSheet(colours.style(self._tone, dark))
