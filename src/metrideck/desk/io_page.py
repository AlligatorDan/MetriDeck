"""The I/O tab: every I/O board, one at a time, and the ports that are open as terminals (`io_port.py`).

The page owns their panels and workers. Which boards there are the window tells it (`set_instruments`), in the order of
the instrument list. Only the board that is chosen is connected, and only while the tab is open; what is on there keeps the
connection that switched it on (`io_worker.py`)."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from functools import partial
from typing import Any

from PySide6.QtCore import QCoreApplication, Qt, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from ..auxio.files import LeftOut
from ..auxio.profile import CAPABILITY, IoProfile
from ..drivers.loader import REGISTRY
from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig
from ..service.bare_port import PortSettings
from .. import colours
from .busy_popup import Busy
from ..config import DeskConfig
from .instrument_tab import InstrumentTab
from .io_closing import LeftOn
from .io_panel import IoPanel, open_file
from .io_port import OpenPortDialog, PortTerminal, PortWorker
from .io_worker import BoardWorker
from .status import board_of

EMPTY = "No I/O board yet."
ADD_LABEL, OPEN_LABEL = "+ Add board…", "Open a port…"
STOPS_WITHIN_S = 2.0            # all of them together


def is_board(model: object) -> bool:
    desc = get_model(model) if isinstance(model, str) else None
    return desc is not None and CAPABILITY in desc.capabilities


class LeftOutBar(QWidget):
    """At the top of the tab: which boards of the instrument list cannot be used, and why."""

    look_again = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._boards: list[LeftOut] = []
        self._dark = True
        self._rows = QVBoxLayout(self)
        self._rows.setContentsMargins(0, 0, 0, 6)
        self._rows.setSpacing(4)
        self.hide()

    def show_boards(self, boards: list[LeftOut]) -> None:
        self._boards = boards
        while (item := self._rows.takeAt(0)) is not None:
            item.widget().hide()
            item.widget().deleteLater()
        for board in boards:
            self._rows.addWidget(self._row(board, last=board is boards[-1]))
        self.setVisible(bool(boards))

    def _row(self, board: LeftOut, *, last: bool) -> QWidget:
        line, label = QWidget(), QLabel(f"{board.ident} cannot be used: {board.why}")
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        label.setStyleSheet(colours.style("amber", self._dark))
        row = QHBoxLayout(line)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(label, 1)
        if board.file is not None:
            edit = QPushButton("Edit file")
            edit.clicked.connect(lambda: self._edit(board, label))
            row.addWidget(edit)
        if last:
            again = QPushButton("Look again")
            again.setToolTip("Read the description files again.")
            again.clicked.connect(lambda: self.look_again.emit())
            row.addWidget(again)
        return line

    @staticmethod
    def _edit(board: LeftOut, label: QLabel) -> None:
        if (why_not := open_file(board.file)):
            label.setText(f"{board.ident} cannot be used: {board.why}\n{why_not}")

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.show_boards(self._boards)


def _with_its_options(profile: IoProfile, config: InstrumentConfig) -> IoProfile:
    try:
        return profile.with_options(config.options_dict)
    except ValueError:                                  # (they do not fit its file any more, as `left_out` says)
        return profile


def _started(config: InstrumentConfig) -> BoardWorker:
    return BoardWorker(config).start()


class IoPage(InstrumentTab):
    panels: dict[str, IoPanel]
    profiles_changed = Signal()
    state_changed = Signal()                # `state()` is another one
    look_again = Signal()                   # somebody has corrected the file of a board that is left out

    def __init__(self, config: DeskConfig, programs: Busy | None = None,
                 make_worker: Callable[[InstrumentConfig], BoardWorker] | None = None,
                 parent: QWidget | None = None) -> None:
        """`programs`: the window's one `Busy`. `make_worker`: gives a board's worker, started."""
        super().__init__(config, programs, QStackedWidget(), empty=EMPTY, add=ADD_LABEL, more=OPEN_LABEL, parent=parent)
        self._config, self._make_worker = config, make_worker or _started
        self._closing: list[BoardWorker] = []       # of boards that were taken away: their threads have not ended yet
        self._looked_at: str | None = None
        self.terminals: dict[str, PortTerminal] = {}        # by their names, which no instrument can have
        self.port_window: OpenPortDialog | None = None
        self._port_workers: list[PortWorker] = []           # of all ports whose threads have not ended yet
        self.more_requested.connect(self._ask_for_a_port)
        self._left_on = LeftOn()
        self._said: tuple = ()
        self.left_out = LeftOutBar()
        self.left_out.look_again.connect(self.look_again)
        self._below.insertWidget(1, self.left_out)
        self._show_what_there_is()

    # ---- which ones ------------------------------------------------------------------------------------------
    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        """The boards among `items`, in their order. One that is new gets a panel, one that went away or has another
        address loses its own; the others keep theirs, with the connection and what has been typed."""
        wanted = {config.id: config for config in items if is_board(config.model)}
        for ident, panel in list(self.panels.items()):
            new, old = wanted.get(ident), panel.config
            if new is None or (new.model, new.endpoint) != (old.model, old.endpoint):
                self._close_panel(ident)
        for ident, config in wanted.items():
            self.panels[ident] = self.panels.pop(ident, None) or self._new_panel(config)    # (in the order of the list)
        self._show_what_there_is()
        self._show_the_chosen()

    def profiles(self) -> dict[str, IoProfile]:
        """The description of every board: the one that is in force as far as that is known, else the one in its file."""
        return {ident: panel.profile for ident, panel in self.panels.items() if panel.profile is not None}

    def _new_panel(self, config: InstrumentConfig) -> IoPanel:
        worker = self._make_worker(config)
        panel = IoPanel(config, worker)
        self._adopt(config.id, panel)
        known = REGISTRY.get(config.model)
        if known is not None and known.io is not None:
            panel.set_profile(_with_its_options(known.io, config))      # (what the service goes by comes with the connection)
        worker.described.connect(panel.set_profile)
        worker.described.connect(self._is_described)
        worker.seen.connect(panel.show_watched)
        worker.failed.connect(panel.show_failure)
        worker.done.connect(panel.show_done)
        worker.file_changed.connect(panel.show_file_changed)
        worker.file_gone.connect(panel.show_file_gone)
        panel.state_changed.connect(self._state_has_changed)
        panel.terminal_only.connect(partial(self._ask_for_the_port_of, config.id))
        self._tell(config.id, panel)
        self._content.addWidget(panel)
        return panel

    @Slot(object)
    def _is_described(self, _profile: object) -> None:
        self._show_what_there_is()                      # (it may have another name now)
        self.profiles_changed.emit()

    def _close_panel(self, ident: str) -> None:
        """The service puts a board that is removed at its safe values, as soon as nobody is connected to it."""
        panel = self.panels.pop(ident)
        self.programs.forget(ident)
        if self._looked_at == ident:
            self._looked_at = None
        panel.stop_the_check()
        self._closing.append(panel.worker)
        self._let_go_of_the_closed()
        self._content.removeWidget(panel)
        panel.hide()
        panel.deleteLater()

    def _let_go_of_the_closed(self) -> None:
        self._closing = [worker for worker in self._closing if not worker.shutdown(0)]

    # ---- ports without a working description -----------------------------------------------------------------
    def _in_strip(self) -> dict[str, Any]:
        return {**self.panels, **self.terminals}

    @Slot()
    def _ask_for_a_port(self) -> None:
        self._open_port_window(OpenPortDialog(self._config, self._new_terminal, parent=self))

    def _ask_for_the_port_of(self, ident: str) -> None:
        """"Terminal only". If it is open already, it is shown."""
        for name, terminal in self.terminals.items():
            if terminal.instrument == ident and not terminal.why_closed:
                return self.select(name)
        panel = self.panels[ident]
        self._open_port_window(OpenPortDialog(self._config, self._new_terminal, panel.config, panel.profile, parent=self))

    def _open_port_window(self, window: OpenPortDialog) -> None:
        self._drop_port_window()
        self.port_window = window
        window.opened.connect(self._show_terminal)
        window.show()
        window.raise_()

    def _drop_port_window(self) -> None:
        if self.port_window is not None:
            self.port_window.reject()                   # (what is being opened is closed again)
            self.port_window.deleteLater()
            self.port_window = None

    def _new_terminal(self, settings: PortSettings, ident: str | None, profile: IoProfile | None) -> PortTerminal:
        return PortTerminal(settings, self._new_port_worker, ident, profile)

    def _new_port_worker(self, settings: PortSettings, ident: str | None) -> PortWorker:
        self._port_workers = [worker for worker in self._port_workers if not worker.has_ended()]
        self._port_workers.append(PortWorker(settings, ident))
        return self._port_workers[-1]

    @Slot(object)
    def _show_terminal(self, terminal: PortTerminal) -> None:
        name = f"Terminal {terminal.config.endpoint}"
        if name in self.terminals:                      # (it was closed: else the service had refused this one)
            self._take_away(name)
        self.terminals[name] = terminal
        terminal.closes.connect(partial(self._close_terminal, name))
        terminal.state_changed.connect(self._state_has_changed)
        terminal.apply_theme(self._dark)
        self._content.addWidget(terminal)
        self._show_what_there_is()
        self.select(name)

    def _take_away(self, name: str) -> PortTerminal:
        terminal = self.terminals.pop(name)
        terminal.leave("it was closed")
        self._content.removeWidget(terminal)
        terminal.hide()
        terminal.deleteLater()
        return terminal

    def _close_terminal(self, name: str) -> None:
        self._selected = self._take_away(name).instrument       # (its board, which is MetriDeck's again)
        self._show_what_there_is()
        self._show_the_chosen()

    # ---- the one that is shown -------------------------------------------------------------------------------
    def select(self, ident: str) -> None:
        if ident in self._in_strip():
            self._selected = ident
            self.strip.select(ident)
            self._show_the_chosen()

    def on_tab_entered(self) -> None:
        self._open = True
        self._show_the_chosen()

    def on_tab_left(self) -> None:
        self._open = False
        self._show_the_chosen()

    def _show_the_chosen(self) -> None:
        """It is in sight; and if it is a board and the tab is open, it is connected, and no other one is."""
        chosen = self.current()
        if chosen is not None:
            self._content.setCurrentWidget(self._in_strip()[chosen])
        wanted = chosen if self._open and chosen in self.panels else None
        if wanted != self._looked_at:
            before, self._looked_at = self._looked_at, wanted
            for ident, on in ((before, False), (wanted, True)):
                if ident is not None:
                    self.panels[ident].worker.watch(on)
                    self.panels[ident].set_looking(on)
        self._state_has_changed()

    def enable(self, ident: str, revision: int) -> None:
        """Again, after the Safe State with this number (`SafeStateWindow.enable`)."""
        if ident in self.panels:
            self.panels[ident].enable_again(revision)

    def set_left_out(self, boards: list[LeftOut]) -> None:
        """Those of the instrument list that nobody can use, because their description files are gone or have a mistake."""
        self.left_out.show_boards(boards)

    # ---- how they are ----------------------------------------------------------------------------------------
    def state_of(self, ident: str) -> tuple[str, str]:
        return self._in_strip()[ident].state()

    def state(self) -> tuple[str, str] | None:
        """Of the one that is shown: the colour of its dot, and the same in words."""
        chosen = self.current()
        return None if chosen is None else self.state_of(chosen)

    @Slot()
    def _state_has_changed(self) -> None:
        self._show_states()
        now = self.current(), self.state()
        if now != self._said:
            self._said = now
            self.state_changed.emit()

    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._service, self._me_pid = status, me_pid
        for ident, panel in self.panels.items():
            self._tell(ident, panel)

    def _tell(self, ident: str, panel: IoPanel) -> None:
        unusable = ((self._service or {}).get("unusable") or {}).get(ident, "")
        panel.set_status(board_of(self._published(ident)), self._me_pid, unusable)

    def apply_theme(self, dark: bool) -> None:
        super().apply_theme(dark)
        self.left_out.apply_theme(dark)

    # ---- closing: as for the supplies and loads, whose page has the same ten ---------------------------------
    def _workers(self) -> dict[str, BoardWorker]:
        return {ident: panel.worker for ident, panel in self.panels.items()}

    def fence_outputs(self) -> None:
        """A terminal of a board is closed first: only then MetriDeck can see how that one is, and make it safe."""
        for panel in self.panels.values():
            panel.fence(True)
        self._drop_port_window()
        for terminal in self.terminals.values():
            if terminal.instrument is not None:
                terminal.leave("MetriDeck was about to close")

    def unfence_outputs(self) -> None:
        for panel in self.panels.values():
            panel.fence(False)

    def assess_outputs(self) -> None:
        """See how every board is, once what is under way there has ended."""
        self._left_on.look(self._workers(), self._me_pid or os.getpid(),
                           [worker.wait_until_closed for worker in self._port_workers if worker.leaves])

    def assessing_outputs(self) -> bool:
        return self._left_on.busy()

    def outputs_left_on(self, *, unconfirmed: bool = True) -> list[str]:
        """What this window, or a program that has ended, has left away from its safe value. Not `unconfirmed`: what
        `switch_outputs_off` could not make safe."""
        return self._left_on.left_on() if unconfirmed else self._left_on.not_safe()

    def which_are_left_on(self) -> set[tuple[object, str]]:
        """The same outputs, each by its board and name."""
        return self._left_on.which()

    def switch_outputs_off(self) -> None:
        """Every output of these boards to its safe value."""
        self._left_on.make_safe(self._workers())

    def switching_outputs_off(self) -> bool:
        return self._left_on.busy()

    def outputs_to_confirm(self) -> list[str]:
        """What was told to go to its safe value and cannot report itself: somebody has to look at it."""
        return self._left_on.to_look_at()

    def confirm_outputs_off(self) -> None:
        self._left_on.looked_at()

    # ---- the end ---------------------------------------------------------------------------------------------
    def stop_workers(self) -> bool:
        """Every connection ends; what is on stays on. False: a change is still under way somewhere, ask again."""
        for panel in self.panels.values():
            panel.stop_the_check()
        workers = [*(panel.worker for panel in self.panels.values()), *self._closing, *self._port_workers]
        until = time.monotonic() + STOPS_WITHIN_S
        for worker in workers:
            worker.shutdown(0)
        ended = [worker.shutdown(max(0.0, until - time.monotonic())) for worker in workers]
        QCoreApplication.sendPostedEvents()
        return all(ended)

    def shutdown(self) -> bool:
        return self.stop_workers()
