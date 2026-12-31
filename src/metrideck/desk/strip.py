"""The strip of instruments at the top of a tab: a chip for each, with a dot that says how it is, and one to add another."""
from __future__ import annotations

from collections.abc import Mapping
from functools import partial

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QScrollArea, QSizePolicy, QWidget

from .. import colours
from .rows import shortened

HEIGHT = 42
_NAME, _ADDRESS = 32, 34                # so many letters of each are on a chip

_STRIP = {True: ("#15171c", "#282c36", "#323744"), False: ("#e6e9ef", "#cfd5df", "#c2c9d6")}
# kind: (fill, text, border, how the border is drawn, padding, weight), then fill and text under the mouse
_CHIP = {
    ("add", True): ("transparent", "#949cab", "#3d4352", "dashed", "4px 10px", 500, "#232730", "#e6e9ef"),
    ("add", False): ("transparent", "#5c6474", "#aeb6c4", "dashed", "4px 10px", 500, "#ffffff", "#181c24"),
    ("active", True): ("#242d3e", "#ffffff", "#3b82f6", "solid", "4px 11px", 600, None, None),
    ("active", False): ("#e8f1fc", "#0f3d7a", "#1f6fbf", "solid", "4px 11px", 600, None, None),
    ("plain", True): ("#1e2128", "#c4cad6", "#2e3340", "solid", "4px 11px", 500, "#262b35", "#ffffff"),
    ("plain", False): ("#ffffff", "#2b3240", "#cfd5df", "solid", "4px 11px", 500, "#f4f6fa", "#11151d"),
}


def chip_style(kind: str, dark: bool) -> str:
    """`kind`: "active" for the one that is showing, "plain" for the others, "add" for the one that adds another."""
    fill, text, border, line, padding, weight, over, over_text = _CHIP[kind, dark]
    style = (f"QPushButton {{ background: {fill}; color: {text}; border: 1px {line} {border}; border-radius: 6px; "
             f"padding: {padding}; font-weight: {weight}; }}")
    return style if over is None else style + f"QPushButton:hover {{ background: {over}; color: {over_text}; }}"


def chip_text(name: str, address: str) -> tuple[str, str]:
    """What stands on the chip of an instrument, and the same in full."""
    return (" · ".join(filter(None, (shortened(name, _NAME), shortened(address, _ADDRESS)))),
            " · ".join(filter(None, (name, address))))


def dot(colour: str, dark: bool) -> QPixmap:
    """The dot of a status, in the colours that the status bar uses."""
    pm = QPixmap(14, 14)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(colours.trace(colour, dark)))
    p.setPen(Qt.NoPen)
    p.drawEllipse(1, 1, 12, 12)
    p.end()
    return pm


class StripFrame(QFrame):
    """The strip itself: a row that scrolls sideways once it is full. What stands in it, `_row_layout`, is up to whoever
    derives from this."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._dark = True
        self.setObjectName("instrumentStrip")
        self.setFrameShape(QFrame.NoFrame)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setFixedHeight(HEIGHT)
        inner = QWidget()
        self._row_layout = QHBoxLayout(inner)
        self._row_layout.setContentsMargins(10, 5, 10, 5)
        self._row_layout.setSpacing(6)
        self._row_layout.addStretch(1)
        self._scroll.setWidget(inner)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)
        self._paint_strip()

    def _paint_strip(self) -> None:
        fill, border, separator = _STRIP[self._dark]
        self.setStyleSheet(
            f"#instrumentStrip {{ background-color: {fill}; border-bottom: 1px solid {border}; }}"
            f"#instrumentStrip QScrollArea, #instrumentStrip QScrollArea > QWidget > QWidget {{ background: transparent; }}"
            f"#stripSep {{ background-color: {separator}; }}")

    def _empty_the_row(self) -> None:
        while self._row_layout.count():
            widget = self._row_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    @staticmethod
    def _chip(text: str) -> QPushButton:
        button = QPushButton(text)
        button.setCursor(Qt.PointingHandCursor)
        button.setFocusPolicy(Qt.StrongFocus)
        return button


class Strip(StripFrame):
    """The instruments of one tab. A click only says which one is meant: the page answers with `select`. `more`: what a second
    button beside `add` says, if there is one."""

    selected = Signal(str)
    add_requested = Signal()
    more_requested = Signal()

    def __init__(self, add: str, more: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._add_text, self._more_text = add, more
        self._chips: dict[str, QPushButton] = {}
        self._full: dict[str, str] = {}
        self._items: list[tuple[str, tuple[str, str]]] | None = None
        self._states: dict[str, tuple[str, str]] = {}
        self._current: str | None = None
        self.set_items({})

    def set_items(self, items: Mapping[str, tuple[str, str]]) -> None:
        """What is in the strip, by id: the name and the address of each."""
        if list(items.items()) == self._items:
            return                                  # (the chips stay, and with them the keyboard's focus)
        self._items = list(items.items())
        self._empty_the_row()
        self._states = {ident: state for ident, state in self._states.items() if ident in items}
        self._current = self._current if self._current in items else None
        self._chips = {}
        for ident, item in items.items():
            text, self._full[ident] = chip_text(*item)
            chip = self._chips[ident] = self._chip(text)
            chip.setCheckable(True)
            chip.clicked.connect(partial(self._clicked, ident))
            self._row_layout.addWidget(chip)
        self._buttons = []
        for text, signal in ((self._add_text, self.add_requested), (self._more_text, self.more_requested)):
            if text:
                self._buttons.append(button := self._chip(text))
                button.clicked.connect(partial(self._asked_for, signal))
                self._row_layout.addWidget(button)
        self._row_layout.addStretch(1)
        self._paint()

    @staticmethod
    def _asked_for(signal, _checked: bool = False) -> None:
        signal.emit()

    def chip(self, ident: str) -> QPushButton:
        return self._chips[ident]

    def _clicked(self, ident: str, _checked: bool = False) -> None:
        self._paint()                               # (Qt has marked it already)
        self.selected.emit(ident)

    def select(self, ident: str | None) -> None:
        self._current = ident if ident in self._chips else None
        self._paint()

    def show_state(self, ident: str, colour: str, text: str) -> None:
        """How it is: the colour of its dot, and the same in words."""
        if ident in self._chips and self._states.get(ident) != (colour, text):
            self._states[ident] = (colour, text)
            self._paint()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self._paint_strip()
        self._paint()

    def _paint(self) -> None:
        for ident, chip in self._chips.items():
            colour, text = self._states.get(ident, ("grey", ""))
            chip.setChecked(ident == self._current)
            chip.setStyleSheet(chip_style("active" if ident == self._current else "plain", self._dark))
            chip.setIcon(QIcon(dot(colour, self._dark)))
            chip.setToolTip(": ".join(filter(None, (self._full[ident], text))))
        for button in self._buttons:
            button.setStyleSheet(chip_style("add", self._dark))
