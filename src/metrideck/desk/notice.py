"""A small window that says what is or what happened: a headline, some lines, a row of buttons. It blocks nothing."""
from __future__ import annotations

from collections.abc import Iterable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from .. import colours

WIDTH = 480
_AT_MOST = 360          # so high the lines get; more of them are scrolled


def see_through(area: QScrollArea) -> None:
    """What stands in it is seen on the colour of the window. (`setWidget` gives it a background of its own: another grey.)"""
    area.widget().setAutoFillBackground(False)
    area.viewport().setAutoFillBackground(False)


class Notice(QDialog):
    """`buttons`: the row at the bottom, for those who derive from this."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setModal(False)
        self.setMinimumWidth(WIDTH)
        self._lines: list[str] = []
        self._head = QLabel()
        self._head.setWordWrap(True)
        self._body = QVBoxLayout()
        self._body.setSpacing(4)
        self._body.setContentsMargins(0, 0, 0, 0)
        self._body.setAlignment(Qt.AlignTop)
        inner = QWidget()
        inner.setLayout(self._body)
        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setWidget(inner)
        see_through(self._scroll)
        self.buttons_row = QHBoxLayout()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        layout.addWidget(self._head)
        layout.addWidget(self._scroll, 1)
        layout.addLayout(self.buttons_row)

    def is_dark(self) -> bool:
        return self.palette().window().color().lightness() < 128

    @staticmethod
    def quiet(button: QPushButton) -> QPushButton:
        """Enter in this window does not press it."""
        button.setAutoDefault(False)
        return button

    def show_lines(self, lines: Iterable[str], keys: Sequence[str | None] = (), more: Iterable[QWidget] = ()) -> None:
        """The first line is the headline; empty ones are left out. `keys`: a colour for each line (`colours`). `more`: what
        stands below the lines."""
        given = [(line, keys[at] if at < len(keys) else None) for at, line in enumerate(lines)]
        given = [(line, key) for line, key in given if line]
        self._lines = [line for line, _key in given]
        while (item := self._body.takeAt(0)) is not None:
            item.widget().hide()
            item.widget().deleteLater()
        dark = self.is_dark()
        head, key = given[0]
        self._head.setText(head)
        self._head.setStyleSheet("font-size: 11pt; font-weight: 600; " + colours.style(key, dark))
        for line, key in given[1:]:
            label = QLabel(line)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            if key is not None:
                label.setStyleSheet(colours.style(key, dark) + " font-weight: 600;")
            self._put(label)
        for widget in more:
            self._put(widget)
        self.fit()

    def _put(self, widget: QWidget) -> None:
        self._body.addWidget(widget)
        widget.show()                                       # (now: how high it is counts in `fit`)

    def fit(self) -> None:
        """As high as what it shows. The person may have made it wider."""
        width, layout = max(self.width(), WIDTH), self.layout()
        margins = layout.contentsMargins()
        inside = width - margins.left() - margins.right()
        height = self._body.heightForWidth(inside) if self._body.hasHeightForWidth() else self._body.minimumSize().height()
        self._scroll.setMinimumHeight(min(_AT_MOST, height))
        layout.activate()
        self.resize(width, layout.minimumHeightForWidth(width))

    def bring_up(self) -> None:
        self.show()
        self.raise_()

    def text(self) -> str:
        return "\n".join(self._lines)
