"""What the rows of supplies, loads and boards are made of, so that they look alike (docs/design-system.md 4.7)."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QWidget

from .. import colours

READOUT = "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 12pt; font-weight: 700;"
_LEAST_SIDE = 47            # pixels
# a value that is so: (fill, text) in the light and in the dark theme
_MARKED = {"on": {False: (colours.LIVE_FILL, "#ffffff"), True: (colours.LIVE_FILL, "#ffffff")},
           "off": {False: ("#d5dbe6", "#181c24"), True: ("#414959", "#ffffff")}}
# a button in a row: fill, text under the mouse, border, text of one that does nothing now, border with the keyboard's focus
_BUTTON = {True: ("#262b35", "#d7dce6", "#3a4050", "#5b6475", "#3b82f6"),
           False: ("#f2f4f8", "#222733", "#cfd5df", "#aab2bf", "#1f6fbf")}


def bar_colour(dark: bool) -> str:
    """Of what is no channel of a scope."""
    return _BUTTON[dark][2]


def row_style(name: str, bar: str) -> str:
    """A row with this object name: a coloured bar at its left edge."""
    return f"#{name} {{ border: none; border-left: 3px solid {bar}; }}"


def side_style(kind: str, dark: bool, *, first: bool, last: bool) -> str:
    """One of several buttons that stand side by side, each for a value. `kind`: "on" or "off", for its colour while that is
    the value."""
    fill, over, border, not_now, focus = _BUTTON[dark]
    marked, text = _MARKED[kind][dark]
    corners = " ".join(f"border-{edge}-radius: 5px;" for at, edges in ((first, ("top-left", "bottom-left")),
                                                                     (last, ("top-right", "bottom-right"))) if at
                       for edge in edges)
    return (f"QPushButton {{ background: {fill}; color: {colours.muted(dark)}; padding: 4px 0px; "
            f"border: 1px solid {border}; border-radius: 0px; {corners} {'' if last else 'border-right: none; '}}}"
            f"QPushButton:hover {{ color: {over}; }}"
            f"QPushButton:disabled {{ color: {not_now}; }}"
            f"QPushButton:checked {{ background: {marked}; color: {text}; font-weight: 700; }}"
            f"QPushButton:focus {{ border: 1px solid {focus}; }}")


class Column(QLabel):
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


class Side(QPushButton):
    """One value of an output. It is marked (checked) when the output is so, as painted: a click alone marks nothing."""

    def __init__(self, text: str, which: str) -> None:
        super().__init__(text)
        self.setObjectName("scpiSide")
        self.setProperty("side", which)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        """(And never narrower than that, so no word is ever cut.)"""
        return (super().sizeHint() + QSize(14, 0)).expandedTo(QSize(_LEAST_SIDE, 0))

    def nextCheckState(self) -> None:  # noqa: N802 - Qt's name
        pass


def shortened(text: str, most: int) -> str:
    return text if len(text) <= most else f"{text[:most - 1].rstrip()}…"


class OneLine(QLabel):
    """One line, cut off where there is no room for it; then the whole of it (`full`) is the tooltip."""

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.full = ""
        self.setTextFormat(Qt.PlainText)
        self.say(text)

    def say(self, text: str) -> None:
        if text != self.full:
            self.full = text
            self.updateGeometry()
            self._fit()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return QSize(self.fontMetrics().horizontalAdvance(self.full) + 4, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return QSize(min(60, self.sizeHint().width()), super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        shown = self.fontMetrics().elidedText(self.full, Qt.ElideRight, self.width())
        if shown != self.text():
            self.setText(shown)
        self.setToolTip(self.full if shown != self.full else "")


class Bar(QWidget):
    """Where a value is between its limits. `part`: 0 to 1, None without a value."""

    def __init__(self, least: float, most: float) -> None:
        super().__init__()
        self._least, self._most, self._dark = least, most, True
        self.part: float | None = None
        self.setFixedSize(BAR_WIDTH, 8)

    def show_value(self, value: float | None) -> None:
        part = None if value is None else min(1.0, max(0.0, (value - self._least) / (self._most - self._least)))
        if part != self.part:
            self.part = part
            self.update()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt's name
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(bar_colour(self._dark)))
        p.drawRoundedRect(self.rect(), 3, 3)
        if self.part:
            p.setBrush(QColor(colours.muted(self._dark)))
            p.drawRoundedRect(0, 0, max(6, round(self.width() * self.part)), self.height(), 3, 3)
        p.end()


BAR_WIDTH = 90
