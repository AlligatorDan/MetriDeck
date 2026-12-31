"""The multimeter of a handheld oscilloscope in the Meters tab (Hantek 2C/2D with hantek2xx2-fw).

The instrument is an oscilloscope or a multimeter, one at a time, and its oscilloscope has its own page in Waveforms.
So everything here that repeats by itself asks first which of the two is selected and changes nothing. Only the button
"Switch to multimeter" stops the oscilloscope.
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from ..drivers.loader import REGISTRY
from ..drivers.protocols import Measurement
from ..instruments.registry import InstrumentConfig
from ..instruments.scpi_scopes import Hantek2xx2
from .scpi_panel import ScpiInstrumentPanel

MULTIMETER = "DMM"
_SELECTED = {"SCOP": "The oscilloscope is selected.", "GEN": "The signal generator is selected."}
_SWITCH, _BACK = "Switch to multimeter", "Back to oscilloscope"


class HandheldMeterPanel(ScpiInstrumentPanel):
    """The same card as for a bench multimeter, and the way from one half of the instrument to the other."""

    scope_stops = Signal()          # the person asked for the multimeter: the oscilloscope is about to stop

    def __init__(self, config: InstrumentConfig, parent: QWidget | None = None, *, fake: bool = False,
                 driver: Hantek2xx2 | None = None) -> None:
        self._mode: str | None = None           # "SCOP", "DMM" or "GEN", as last seen; None: not known
        self._picked = False                    # a function was chosen in the list and not sent yet
        super().__init__(config, parent, fake=fake, driver=driver)

    # ---- what is there -----------------------------------------------------------------------------------------
    def _meter_functions(self) -> list[str]:
        return list(Hantek2xx2.functions)

    def _build_meter_section(self, parent_layout: QVBoxLayout) -> None:
        super()._build_meter_section(parent_layout)
        for button in self._field_buttons.values():     # there is only one reading
            button.hide()
        self._meter_field_label.setText("MULTIMETER")
        self._func_combo.activated.connect(self._on_picked)
        self.switch_button = QPushButton(_SWITCH)
        self.switch_button.setCursor(Qt.PointingHandCursor)
        self.switch_button.clicked.connect(self.request_switch)
        self._pill_buttons.append(self.switch_button)
        self._meter_row.insertWidget(self._meter_row.indexOf(self._set_mode_button) + 1, self.switch_button)
        self._mode_note = QLabel()
        self._mode_note.setWordWrap(True)
        self._muted_labels.append(self._mode_note)
        self._meter_card.layout().addWidget(self._mode_note)
        self._show_mode(None)

    def _on_picked(self, _index: int) -> None:
        self._picked = True

    def _show_mode(self, mode: str | None) -> None:
        self._mode = mode
        on = mode == MULTIMETER
        self.switch_button.setText(_BACK if on else _SWITCH)
        self.switch_button.setToolTip("The oscilloscope runs again" if on else
                                      "Stops the oscilloscope and measures with the function chosen here")
        self._set_mode_button.setEnabled(on)
        note = "" if on else f"{_SELECTED.get(mode or '', '')} The instrument does one at a time.".strip()
        self._mode_note.setText(note)
        self._mode_note.setVisible(bool(note))

    # ---- the driver --------------------------------------------------------------------------------------------
    def _open_driver(self) -> Hantek2xx2:
        opened = REGISTRY.open_driver(self.config.model, self.config.endpoint, fake=self._fake,
                                      options=self.config.options_dict,
                                      instrument_id=None if self._fake else self.config.id)
        if not isinstance(opened, Hantek2xx2):
            raise RuntimeError(f"expected the driver of a handheld for {self.config.model!r}")
        return opened

    # ---- reading -----------------------------------------------------------------------------------------------
    @Slot()
    def request_read(self, *, kind: str = "read") -> None:
        self._enqueue(kind, _read_if_selected, self._on_meter_read_done)

    def _on_meter_read_done(self, result: Any, error: str) -> None:
        if error:
            super()._on_meter_read_done(None, error)
            return
        mode, measurement = result
        if mode != self._mode:
            self._show_mode(mode)
            if mode != MULTIMETER:
                self._forget_reading()
        if measurement is None:
            self._meter_badge_label.setText("Off")
            return
        super()._on_meter_read_done((self._selected_field, measurement), "")
        self._meter_field_label.setText("MULTIMETER")
        self._meter_badge_label.setText(measurement.mode)
        function = measurement.mode.partition(" ")[0]
        if not self._picked and self._func_combo.findText(function) >= 0:
            with QSignalBlocker(self._func_combo):      # somebody may have pressed a key of the instrument
                self._func_combo.setCurrentText(function)

    # ---- what a person asks for --------------------------------------------------------------------------------
    @Slot()
    def request_set_function(self) -> None:
        function = self._func_combo.currentText()

        def choose(scope: Hantek2xx2) -> str:
            with scope.hold():
                if scope.selected() != MULTIMETER:      # since the last look: this button must not stop a scope
                    raise RuntimeError(f"the multimeter is not selected any more. Click {_SWITCH}")
                scope.set_function(function)
            return function

        self._enqueue("change", choose, self._on_function_set)

    def _on_function_set(self, res: Any, err: str) -> None:
        super()._on_function_set(res, err)
        self._meter_field_label.setText("MULTIMETER")
        if not err:
            self._picked = False
        self.request_read()

    @Slot()
    def request_switch(self) -> None:
        """To the multimeter with the function chosen, or back to the oscilloscope."""
        if self._mode == MULTIMETER:
            self._enqueue("change", lambda scope: scope.run(), self._on_switched)
            return
        self.scope_stops.emit()
        function = self._func_combo.currentText()
        self._enqueue("change", lambda scope: scope.set_function(function), self._on_switched)

    def _on_switched(self, _result: Any, error: str) -> None:
        self._forget_reading()                  # after an error, too: it may have switched all the same
        if not error:
            self._picked = False
        self.request_read()


def _read_if_selected(scope: Hantek2xx2) -> tuple[str, Measurement | None]:
    with scope.hold():
        mode = scope.selected()
        return mode, scope.read_measurement() if mode == MULTIMETER else None


__all__ = ["HandheldMeterPanel"]
