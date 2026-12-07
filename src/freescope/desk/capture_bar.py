"""The capture bar's Name and notes: what the next capture in the library is called, and what it says.

Shared by the Capture tab (the Hantek) and the Fluke panels. It must never import `capture_tab`: the Hantek's
tab imports this module, not the other way round.
"""
from __future__ import annotations

import re

from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QWidget

DEFAULT_NAME = "Capture 1"
NAME_TIP = "Name of the next capture in the library. A number at the end counts up after each capture."
NOTES_PLACEHOLDER = "notes (optional)"


def next_name(name: str) -> str:
    """The name after `name`: 'Capture 1' -> 'Capture 2', 'run 009' -> 'run 010', 'scope' -> 'scope 2'."""
    m = re.match(r"^(.*?)(\d+)$", name)
    if not m:
        return f"{name} 2" if name else DEFAULT_NAME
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
