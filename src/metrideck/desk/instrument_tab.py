"""What the tabs Supplies & Loads and I/O have in common: the strip of instruments at the top, the bar that names the
programs somebody has stopped, and what stands there while there is no instrument yet."""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .. import colours
from .busy_popup import Busy, StoppedBar
from ..config import DeskConfig
from .strip import Strip


class InstrumentTab(QWidget):
    """`panels` is one dictionary for good, as others look into it, too. Each panel has the signals `message`, `busy` (what
    somebody wanted to change) and `changing`, a `note` for what it waits for, and `apply_theme`."""

    message = Signal(str)
    busy = Signal(str, str)                 # instrument, what somebody wanted to change: another program controls it
    selected = Signal(str)                  # somebody has chosen this one here
    add_requested = Signal()
    more_requested = Signal()

    def __init__(self, config: DeskConfig, programs: Busy | None, content: QWidget, *, empty: str, add: str, more: str = "",
                 parent: QWidget | None = None) -> None:
        """`programs`: the window's one `Busy`. `content`: where the panels are. `empty`: what is said without one; `add`:
        what the button says that adds one; `more`: a second button beside that one, if there is one."""
        super().__init__(parent)
        self.programs = programs or Busy()
        self.panels: dict[str, Any] = {}
        self._selected: str | None = None
        self._dark = config.theme != "light"
        self._service: dict | None = None
        self._me_pid = 0
        self._open = False                      # the tab is showing
        self._content = content

        self.strip = Strip(add, more)
        self.strip.selected.connect(self._choose)
        self.strip.add_requested.connect(self.add_requested)
        self.strip.more_requested.connect(self.more_requested)
        self.empty = QWidget()
        self._empty_label = QLabel(empty)
        self._empty_label.setAlignment(Qt.AlignCenter)
        self.add_button = QPushButton(add)
        self.add_button.clicked.connect(lambda: self.add_requested.emit())
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(self.add_button)
        if more:
            self.more_button = QPushButton(more)
            self.more_button.clicked.connect(lambda: self.more_requested.emit())
            button_row.addWidget(self.more_button)
        button_row.addStretch(1)
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.addStretch(1)
        empty_layout.addWidget(self._empty_label)
        empty_layout.addLayout(button_row)
        empty_layout.addStretch(1)

        self.busy.connect(self.programs.ask)
        self.programs.changed.connect(self._show_notes)
        self._below = below = QVBoxLayout()
        below.setContentsMargins(10, 6, 10, 10)
        below.addWidget(StoppedBar(self.programs))
        below.addWidget(self.empty, 1)
        below.addWidget(content, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.strip)
        layout.addLayout(below, 1)
        self.setAutoFillBackground(True)            # the colour of the other tabs, not that of the bars around them

    def _adopt(self, ident: str, panel: Any) -> None:
        """A new panel: what it says goes on from here."""
        panel.message.connect(self.message)
        panel.busy.connect(lambda what: self.busy.emit(ident, what))
        panel.changing.connect(lambda: self.programs.forget(ident))
        panel.note.stop.connect(lambda: self.programs.stop(ident))
        panel.note.do_not_wait.connect(lambda: self.programs.do_not_wait(ident))
        panel.apply_theme(self._dark)

    @Slot()
    def _show_notes(self) -> None:
        for ident, panel in self.panels.items():
            self.programs.show_on(panel.note, ident)

    def _in_strip(self) -> dict[str, Any]:
        """Whatever has a chip: `title`, `config.endpoint`, `apply_theme`."""
        return self.panels

    def _show_what_there_is(self) -> None:
        shown = self._in_strip()
        self.empty.setVisible(not shown)
        self._content.setVisible(bool(shown))
        self.strip.setVisible(bool(shown))
        self.strip.set_items({ident: (panel.title, panel.config.endpoint) for ident, panel in shown.items()})
        self.strip.select(self.current())
        self._show_states()

    def _show_states(self) -> None:
        for ident in self._in_strip():
            self.strip.show_state(ident, *self.state_of(ident))

    def state_of(self, ident: str) -> tuple[str, str]:
        """The colour of its dot, and the same in words."""
        raise NotImplementedError

    # ---- the one that is meant -------------------------------------------------------------------------------
    def current(self) -> str | None:
        """What the status bar speaks of: the one selected last, or else the first."""
        shown = self._in_strip()
        return self._selected if self._selected in shown else next(iter(shown), None)

    def select(self, ident: str) -> None:
        raise NotImplementedError

    @Slot(str)
    def _choose(self, ident: str) -> None:
        self.select(ident)
        self.selected.emit(ident)

    # ---- the service's status, and the theme -----------------------------------------------------------------
    def _published(self, ident: str) -> dict | None:
        return ((self._service or {}).get("instruments") or {}).get(ident)

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.strip.apply_theme(self._dark)
        self._empty_label.setStyleSheet(colours.style("muted", self._dark))
        for panel in self._in_strip().values():
            panel.apply_theme(self._dark)
