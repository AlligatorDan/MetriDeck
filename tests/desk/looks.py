"""What can be seen in a widget, for the tests of the pages."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox, QLabel, QPushButton, QToolButton, QWidget

from metrideck.desk.rows import OneLine
from metrideck.desk.strip import StripFrame


def seen(widget: QWidget, kind: type) -> list:
    return [w for w in widget.findChildren(kind) if w.isVisibleTo(widget)]


def says(widget: QWidget) -> str:
    """In full, also what is cut off for want of room (`rows.OneLine`)."""
    return " | ".join(filter(None, (getattr(label, "full", label.text()) for label in seen(widget, QLabel))))


def buttons(widget: QWidget) -> list[str]:
    """What the buttons that can be seen in it say, from left to right."""
    return [b.text() for b in sorted(seen(widget, QPushButton), key=lambda b: b.mapTo(widget, QPoint(0, 0)).x())]


def press(widget: QWidget, text: str) -> None:
    next(b for b in seen(widget, QPushButton) if b.text() == text).click()


def closes(qtbot, win: QWidget) -> None:
    """MetriDeck's window, really: it looks at the supplies first, and waits for its threads."""
    qtbot.waitUntil(win.close, timeout=20000)


def in_strip(widget: QWidget) -> bool:
    """In the row of instruments at the top of a tab, which scrolls sideways once it is full."""
    while widget is not None and not isinstance(widget, StripFrame):
        widget = widget.parentWidget()
    return widget is not None


def cut(widget: QWidget) -> list[str]:
    """What cannot be read in full, not even as a tooltip, or does not fit in `widget`."""
    bad = []
    for w in (w for kind in (QLabel, QAbstractButton, QAbstractSpinBox, QComboBox) for w in seen(widget, kind)):
        text = w.currentText() if isinstance(w, QComboBox) else w.text()
        if isinstance(w.parentWidget(), (QAbstractSpinBox, QComboBox)) or not text:
            continue
        shrinks = isinstance(w, QLabel) and w.wordWrap() or isinstance(w, OneLine) and w.full in (w.text(), w.toolTip())
        needs = (w.fontMetrics().size(0, text) if isinstance(w, QToolButton) else       # (without a frame: a sign, no more)
                 w.minimumSizeHint() if shrinks else w.sizeHint())
        right = w.mapTo(widget, QPoint(w.width(), 0)).x()
        if w.width() < needs.width() or w.height() < needs.height() or right > widget.width() and not in_strip(w):
            bad.append(f"{type(w).__name__} {text!r}: {w.width()}x{w.height()} at {right}, needs {needs.width()}x"
                       f"{needs.height()}")
    return bad


@pytest.fixture
def fonts(qapp):
    """The fonts of the desktop. The offscreen platform has none on Windows, and then takes a box for each letter."""
    folder = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
    files = ("segoeui.ttf", "segoeuib.ttf", "seguisb.ttf", "consola.ttf", "consolab.ttf") if os.name == "nt" else ()
    loaded = [QFontDatabase.addApplicationFont(str(folder / name)) for name in files]
    if not QFontDatabase.families():
        pytest.skip("no fonts here: nothing to measure")
    initial = qapp.font().toString()
    yield QFont("Segoe UI", 9) if loaded else QFont()
    for number in loaded:
        QFontDatabase.removeApplicationFont(number)
    as_before = QFont()                         # a new one: the old one would go on measuring with what was just removed
    as_before.fromString(initial)
    qapp.setFont(as_before)
