"""**Check board…**: test a finished board from the window, with the same code as `metrideck io check` (`auxio/check.py`).

The window only asks what may be switched, and shows what comes of it. Its panel (`io_panel.py`) has the board do it."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import QApplication, QCheckBox, QGridLayout, QLabel, QPushButton, QWidget

from ..auxio.check import CheckResult, silence_s
from ..auxio.profile import IoProfile
from ..auxio.types import Value, shown
from ..instruments.registry import InstrumentConfig
from .. import colours
from .io_rows import Entry, with_unit
from .notice import Notice

SWITCHES = "This switches the outputs you tick."
_STOPPED = "The check was stopped."


class CheckDialog(Notice):
    """`profile`, `config`: the board as its description file and as the instrument list has it."""

    start = Signal(object)          # the values for the outputs that are ticked
    stop = Signal()                 # make everything safe, whatever is going on

    def __init__(self, profile: IoProfile, config: InstrumentConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.profile, self.config = profile, config
        self.running = False
        self._stopping = False
        self._why_not = ""                          # why there can be no check just now
        self._steps: list[str] = []
        self._wanted: dict[str, Value] = {}         # of the last check
        self._result: CheckResult | None = None
        self.setWindowTitle(f"Check {profile.display_name}")
        self.ticks: dict[str, QCheckBox] = {}
        self.entries: dict[str, Entry] = {}
        choices = self._build_choices()
        self._said, self._outcome, self._hindrance = QLabel(), QLabel(), QLabel()
        for label in (self._said, self._outcome, self._hindrance):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._hindrance.setStyleSheet(colours.style("amber", self.is_dark()))
        self._start, self._stop, self._copy, self._close = (
            self.quiet(QPushButton(text)) for text in ("Start", "Stop", "Copy result", "Close"))
        self._stop.setStyleSheet(colours.danger_button())
        self._stop.setToolTip("Every output to its safe value, at once.")
        self._copy.setToolTip("As rows for the table in the guide, “Checked on the bench”.")
        self._start.clicked.connect(self._begin)
        self._stop.clicked.connect(self._stop_it)
        self._copy.clicked.connect(lambda: QApplication.clipboard().setText(self.result_text()))
        self._close.clicked.connect(self.reject)
        for button in (self._start, self._stop, self._copy):
            self.buttons_row.addWidget(button)
        self.buttons_row.addStretch(1)
        self.buttons_row.addWidget(self._close)
        silent = (f"Then MetriDeck says nothing to the board for {silence_s(profile.settings.timeout_s):g} s, to see whether it "
                  "goes safe by itself." if profile.goes_safe_by_itself else
                  "By its file the board has no timer of its own: what is on stays on if this PC fails.")
        self.show_lines([f"Check {profile.display_name}", SWITCHES, f"Each is set and read back. {silent} At the end everything "
                         "is made safe."], ["", "amber"], more=[choices, self._said, self._outcome, self._hindrance])
        self._show_outcome("")

    def _build_choices(self) -> QWidget:
        """A line for each output: may it be switched, and to what?"""
        choices = QWidget()
        grid = QGridLayout(choices)
        grid.setContentsMargins(0, 6, 0, 6)
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(3, 1)
        for row, (name, out) in enumerate(self.profile.outputs.items()):
            tick, entry, safe = QCheckBox(name), Entry(out), QLabel(f"safe: {with_unit(out.safe, out.unit)}")
            others = [value for value in out.values or () if not out.same(value, out.safe)]
            if len(others) == 1:
                entry.box.setCurrentText(others[0])
            entry.setEnabled(False)
            entry.apply_theme(self.is_dark())
            entry.entered.connect(self._begin)
            tick.toggled.connect(entry.setEnabled)
            tick.toggled.connect(self._show)
            safe.setStyleSheet(colours.style("muted", self.is_dark()))
            for column, widget in enumerate((tick, entry, safe)):
                grid.addWidget(widget, row, column, Qt.AlignLeft | Qt.AlignVCenter)
            self.ticks[name], self.entries[name] = tick, entry
        return choices

    # ---- what it shows -----------------------------------------------------------------------------------------
    @Slot()
    def _show(self) -> None:
        ticked = [name for name, tick in self.ticks.items() if tick.isChecked()]
        for name, tick in self.ticks.items():
            tick.setEnabled(not self.running)
            self.entries[name].setEnabled(not self.running and name in ticked)
        self._start.setEnabled(bool(ticked) and not self._why_not)
        self._stop.setEnabled(not self._stopping)
        for button, there in ((self._start, not self.running), (self._stop, self.running), (self._close, not self.running),
                              (self._copy, self._result is not None)):
            button.setVisible(there)
        self._said.setText("\n".join(self._steps))
        self._said.setVisible(bool(self._steps))
        self._hindrance.setText(f"{self._why_not[:1].upper()}{self._why_not[1:]}.")
        self._hindrance.setVisible(bool(self._why_not) and not self.running)
        self.fit()

    def _show_outcome(self, text: str, key: str | None = None) -> None:
        self._outcome.setText(text)
        self._outcome.setStyleSheet(colours.style(key, self.is_dark()) + " font-weight: 600;")
        self._outcome.setVisible(bool(text))
        self._show()

    def allow(self, why_not: str) -> None:
        """`why_not`: why nothing can be changed on the board just now; "" if it can."""
        if why_not != self._why_not:
            self._why_not = why_not
            self._show()

    @Slot(str)
    def say(self, text: str) -> None:
        """One more step."""
        self._steps.append(text)
        self._show()

    def show_result(self, result: CheckResult) -> None:
        self.running, self._result = False, result
        if result.problems:
            return self._show_outcome("\n".join(result.problems), "red")
        said = ["Passed: it went safe by itself." if result.goes_safe_by_itself else
                "Whether it goes safe by itself was not looked at." if self.profile.goes_safe_by_itself else
                "Passed. It has no timer of its own: what is on stays on if this PC fails."]
        said += [f"Look at {', '.join(result.to_confirm)}: it cannot report itself."] if result.to_confirm else []
        self._show_outcome(" ".join(said), "green" if said[0].startswith("Passed") and len(said) == 1 else "amber")

    def show_error(self, why: str) -> None:
        """It came to no result."""
        self.running = False
        self._show_outcome(_STOPPED if self._stopping else why, "amber" if self._stopping else "red")

    # ---- what somebody clicks ------------------------------------------------------------------------------------
    def _begin(self) -> None:
        if not self._start.isEnabled():             # (Enter in a field)
            return
        try:
            wanted = {name: self.entries[name].value() for name, tick in self.ticks.items() if tick.isChecked()}
        except ValueError as exc:
            return self._show_outcome(str(exc), "red")
        self.running, self._stopping, self._result, self._steps, self._wanted = True, False, None, [], wanted
        self._show_outcome("")
        self.start.emit(wanted)

    def _stop_it(self) -> None:
        if self.running and not self._stopping:
            self._stopping = True
            self._show()
            self.stop.emit()

    def reject(self) -> None:
        """Closed, in whatever way. A check that is under way ends with everything safe."""
        self._stop_it()
        super().reject()

    # ---- the result, as text -------------------------------------------------------------------------------------
    def result_text(self) -> str:
        """Rows for the table in the guide ("Checked on the bench"): those that this check can answer."""
        assert self._result is not None
        kind = "serial" if self.profile.connection in ("serial", "modbus-rtu") else "network"
        asked = " ".join(f"{name}={shown(value)}" for name, value in self._wanted.items())
        rows = [("Check", f"{self.profile.display_name}, {time.strftime('%Y-%m-%d')}"), ("---", "---"),
                ("Connected by", f"{kind}, {self.config.endpoint}"),
                ("`io try`, `instruments add`, `io status`", "connected and read by the window"),
                (f"`io check {self.config.id} {asked}`", self._in_one_line(self._result))]
        return "\n".join("| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows)

    def _in_one_line(self, result: CheckResult) -> str:
        outs = self.profile.outputs
        read, told = (", ".join(f"{name} {with_unit(value, outs[name].unit)}" for name, value in result.read_back.items()
                                if outs[name].readback == can) for can in (True, False))
        said = [f"read back: {read}"] if read else []
        said += [f"told: {told} (it cannot report itself)"] if told else []
        said.append(f"FAILED: {'; '.join(result.problems)}" if result.problems else
                    "went safe by itself" if result.goes_safe_by_itself else
                    "not looked at whether it goes safe by itself" if self.profile.goes_safe_by_itself else
                    "it has no timer of its own")
        return "; ".join(said)
