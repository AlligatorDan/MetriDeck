"""The Supplies & Loads tab: every power supply and electronic load on one page, a card for each.

The page owns their panels and decides when they are read. Which ones there are the window tells it
(`set_instruments`), in the order of the instrument list. The watch deck in Meters can show what they measure, too: it
says which ones it wants (`set_watched`) and gets the values from `readings_updated`."""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig
from .busy_popup import Busy
from ..config import DeskConfig
from .instrument_tab import InstrumentTab
from .notice import see_through
from .scpi_panel import ScpiInstrumentPanel
from .status import instrument_view

READ_EVERY_S = 1.0
EMPTY = "No power supply or electronic load yet."
ADD_LABEL = "+ Add instrument…"


def is_supply(model: object) -> bool:
    """A power supply or an electronic load: an instrument with outputs (or an input) that can be switched."""
    desc = get_model(model) if isinstance(model, str) else None
    return desc is not None and bool(desc.capabilities & {"power_stimulus", "electronic_load"})


class SuppliesPage(InstrumentTab):
    """One card for each supply and load."""

    panels: dict[str, ScpiInstrumentPanel]
    readings_updated = Signal(str, dict)    # instrument, {"CH1.voltage": (5.0, "V"), ...}
    instruments_changed = Signal()
    panel_leaving = Signal(str)
    panel_closing = Signal(str)

    def __init__(self, config: DeskConfig, programs: Busy | None = None, parent: QWidget | None = None) -> None:
        """`programs`: the window's one `Busy`, whose notes the cards show."""
        super().__init__(config, programs, QScrollArea(), empty=EMPTY, add=ADD_LABEL, parent=parent)
        self._content.setFrameShape(QFrame.NoFrame)
        self._content.setWidgetResizable(True)
        cards = QWidget()
        self._cards = QVBoxLayout(cards)
        self._cards.setContentsMargins(0, 0, 0, 0)
        self._cards.setSpacing(10)
        self._cards.addStretch(1)
        self._content.setWidget(cards)
        see_through(self._content)
        self._closing: list[ScpiInstrumentPanel] = []       # taken away, with something still under way
        self._watched: set[str] = set()         # the watch deck in Meters shows them, and is live
        self._read: set[str] = set()            # what is read every `READ_EVERY_S` now
        self._show_what_there_is()

    # ---- which ones ------------------------------------------------------------------------------------------
    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        """The supplies and loads among `items`, in their order. One that is new gets a card, one that went away or
        has another address loses its own; the others keep theirs, with the connection and what has been typed."""
        wanted = {config.id: config for config in items if is_supply(config.model)}
        for ident, panel in list(self.panels.items()):
            new, old = wanted.get(ident), panel.config
            if new is None or (new.model, new.endpoint) != (old.model, old.endpoint):
                self._close_panel(ident)
        for place, (ident, config) in enumerate(wanted.items()):
            panel = self.panels.pop(ident, None) or self._new_panel(config)
            self.panels[ident] = panel                      # last, so that `panels` has the order of the list
            if self._cards.indexOf(panel) != place:
                self._cards.insertWidget(place, panel)
        self._show_what_there_is()
        self._read_what_is_shown()
        self.instruments_changed.emit()

    def _new_panel(self, config: InstrumentConfig) -> ScpiInstrumentPanel:
        panel = ScpiInstrumentPanel(config)
        panel.readings_updated.connect(lambda values: self.readings_updated.emit(config.id, values))
        self._adopt(config.id, panel)
        panel.set_status(self._published(config.id), self._me_pid)
        return panel

    def state_of(self, ident: str) -> tuple[str, str]:
        state = instrument_view(self._published(ident), self._me_pid)
        return state.color, state.text

    def _close_panel(self, ident: str) -> None:
        """What its panel has already answered still counts; what is on is said, as nobody here watches it any more.
        The panel itself goes once nothing it started is under way."""
        panel = self.panels[ident]
        self.panel_leaving.emit(ident)
        self.programs.forget(ident)
        panel.stop_polling()
        self._read.discard(ident)
        QCoreApplication.sendPostedEvents()
        if left := panel.outputs_left_on():
            self.message.emit(f"{panel.title}: {', '.join(left)}. MetriDeck no longer controls it.")
        panel.shutdown()
        self.panel_closing.emit(ident)
        del self.panels[ident]
        self._cards.removeWidget(panel)
        panel.hide()
        panel.setParent(None)
        self._closing.append(panel)
        panel.saves_finished.connect(self._let_go_of_the_closed, Qt.QueuedConnection)
        self._let_go_of_the_closed()

    @Slot()
    def _let_go_of_the_closed(self) -> None:
        for panel in [panel for panel in self._closing if not panel.saves_pending()]:
            self._closing.remove(panel)
            panel.deleteLater()

    def enable(self, ident: str, revision: int) -> None:
        """Again, after the Safe State with this number (`SafeStateWindow.enable`)."""
        if ident in self.panels:
            self.panels[ident].enable_again(revision)

    # ---- the one that is meant -------------------------------------------------------------------------------
    def select(self, ident: str) -> None:
        """Bring its card into sight."""
        if ident not in self.panels:
            return
        self._selected = ident
        self.strip.select(ident)
        QTimer.singleShot(0, self, self._scroll_to_selected)    # once the page has been laid out

    def _scroll_to_selected(self) -> None:
        panel = self.panels.get(self._selected)
        if panel is not None:
            self._cards.activate()
            self._content.verticalScrollBar().setValue(panel.y())

    def panel_for(self, ident: str) -> ScpiInstrumentPanel | None:
        return self.panels.get(ident)

    # ---- reading them ----------------------------------------------------------------------------------------
    def on_tab_entered(self) -> None:
        self._open = True
        self._read_what_is_shown()

    def on_tab_left(self) -> None:
        self._open = False
        self._read_what_is_shown()

    def set_watched(self, idents: set[str]) -> None:
        """These are read although the tab is not showing: their tiles in Meters are."""
        self._watched = set(idents)
        self._read_what_is_shown()

    def _read_what_is_shown(self) -> None:
        for ident, panel in self.panels.items():
            wanted = self._open or ident in self._watched
            if wanted and ident not in self._read:          # starting again would put the next reading off
                self._read.add(ident)
                panel.start_polling(READ_EVERY_S)
            elif not wanted and ident in self._read:
                self._read.discard(ident)
                panel.stop_polling()

    # ---- closing: fence, look, ask, switch off, confirm ------------------------------------------------------
    def _every_panel(self) -> list[ScpiInstrumentPanel]:
        return [*self.panels.values(), *self._closing]

    def outputs_left_on(self, *, unconfirmed: bool = True) -> list[str]:
        """Each supply or load with an output that is on, or may be: "Siglent SPD3303X-E: CH1 is ON". What another
        program switched on says which program."""
        return [f"{panel.title}: {', '.join(left)}" for panel in self._every_panel()
                if (left := panel.outputs_left_on(unconfirmed=unconfirmed))]

    def which_are_left_on(self) -> set[tuple[object, str]]:
        """The same outputs, each by its panel and channel: to tell whether another one has come on since."""
        return {(panel, ch) for panel in self._every_panel() for ch in panel.channels_left_on()}

    def outputs_to_confirm(self) -> list[str]:
        """Each output that cannot report itself and needs a person's word that it is off: "...: CH3"."""
        return [f"{panel.title}: {ch}" for panel in self._every_panel() for ch in panel.outputs_to_confirm()]

    def fence_outputs(self) -> None:
        for panel in self._every_panel():
            panel.fence()

    def unfence_outputs(self) -> None:
        for panel in self._every_panel():
            panel.unfence()

    def assess_outputs(self) -> None:
        """Look again at every supply and load, once what each is doing has ended."""
        for panel in self._every_panel():
            panel.assess()

    def assessing_outputs(self) -> bool:
        return any(panel.assessing() for panel in self._every_panel())

    def switch_outputs_off(self) -> None:
        """An ordinary OFF for every output that is on or may be, whoever switched it on."""
        for panel in self._every_panel():
            panel.switch_off_for_closing()

    def confirm_outputs_off(self) -> None:
        for panel in self._every_panel():
            panel.confirm_for_closing()

    def switching_outputs_off(self) -> bool:
        return any(panel.switching_off() for panel in self._every_panel())

    # ---- service status and shutdown -------------------------------------------------------------------------
    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._service, self._me_pid = status, me_pid
        for ident, panel in self.panels.items():
            panel.set_status(self._published(ident), me_pid)
        self._show_states()

    def stop_workers(self) -> bool:
        """Nothing is read any more. (A supply has no thread of its own that would have to stop.)"""
        self._open, self._watched = False, set()
        self._read_what_is_shown()
        return True

    def shutdown(self) -> bool:
        """Close every connection. False: something is still under way, an OFF for example; ask again."""
        self.stop_workers()
        idle = [panel.shutdown() for panel in self._every_panel()]
        QCoreApplication.sendPostedEvents()
        self._let_go_of_the_closed()
        return all(idle)
