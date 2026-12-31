"""The rows of an I/O board: one for each output, input and command. They know nothing of the board but what they are given
to show, and send nothing themselves: a click calls what they were made with."""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from functools import partial

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from ..auxio.profile import Action, Channel, Output
from ..auxio.types import OutputView, Reading, Value, shown
from .. import colours
from .rows import BAR_WIDTH, READOUT, Bar, Column, OneLine, Side, bar_colour, row_style, side_style
from .setup_form import NoWheelCombo

SIDE_BY_SIDE = 4                # so many values get a button each; more of them are in a list
_FIELD_WIDTH = 104              # as in the rows of a supply
_NUMBER = "-8888.88"
_UNITS = {"degC": "°C", "degF": "°F"}       # as a description file may write them, and as the other tabs do


def unit_shown(unit: str) -> str:
    return _UNITS.get(unit, unit)


def with_unit(value: Value | None, unit: str) -> str:
    return f"{shown(value)} {unit_shown(unit)}".rstrip()


def is_at_its_safe_value(out: OutputView) -> bool:
    """As far as the board can say. (One that cannot report itself has been told so.)"""
    return out.state == "safe" or out.state == "sent" and out.asked == out.safe


def _limits(channel: Channel) -> str:
    return f"{shown(channel.min)} to {shown(channel.max)}"


# ---- what somebody enters ------------------------------------------------------------------------------------------
class _Choice(NoWheelCombo):
    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        """As wide as a field, and as its longest name."""
        return self.sizeHint().expandedTo(QSize(_FIELD_WIDTH, 0))


class _Number(QLineEdit):
    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.clear()
            return
        super().keyPressEvent(event)


class Entry(QWidget):
    """A field for a number, or a list of names. Nothing is sent by typing or choosing: `entered` is the Enter key."""

    entered = Signal()

    def __init__(self, channel: Channel) -> None:
        super().__init__()
        self.channel = channel
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.unit = QLabel(unit_shown(channel.unit))
        self.box: QLineEdit | NoWheelCombo
        if channel.values is None:
            self.box = _Number()
            self.box.setMinimumWidth(_FIELD_WIDTH)
            self.box.setPlaceholderText(_limits(channel))
            self.box.setAlignment(Qt.AlignRight)
            self.box.returnPressed.connect(self.entered)
        else:
            self.box = _Choice()
            self.box.addItems(list(channel.values))
            self.box.setPlaceholderText("Choose…")
            self.box.setCurrentIndex(-1)
        self.box.setMaximumWidth(2 * _FIELD_WIDTH)
        self.box.setAccessibleName(f"{channel.name} to set")
        row.addWidget(self.box)
        if channel.unit:
            row.addWidget(self.unit)

    def value(self) -> Value:
        """`ValueError`: what is wrong with it, for whoever has entered it."""
        name = self.channel.name
        if self.channel.values is not None:
            if self.box.currentIndex() < 0:
                raise ValueError(f"choose a value for {name} first")
            return self.channel.wanted(self.box.currentText())
        try:
            return self.channel.wanted(self.box.text())
        except ValueError:
            raise ValueError(f"{name} must be {_limits(self.channel)} {self.unit.text()}".rstrip()) from None

    def apply_theme(self, dark: bool) -> None:
        self.unit.setStyleSheet(colours.style("muted", dark))


# ---- the rows ------------------------------------------------------------------------------------------------------
class _Row(QFrame):
    """A name at the left; below it, if something has failed, what. `names`: of all rows, so that they get one column."""

    def __init__(self, name: str, names: list[str]) -> None:
        super().__init__()
        self.name = name
        self.setObjectName("ioRow")
        self.title = Column(name, *names)
        self.failure = QLabel()
        self.failure.setTextFormat(Qt.PlainText)
        self.failure.setWordWrap(True)
        self.failure.hide()
        self.line = QHBoxLayout()
        self.line.setSpacing(10)
        self.line.addWidget(self.title)
        whole = QVBoxLayout(self)
        whole.setContentsMargins(10, 4, 0, 4)
        whole.setSpacing(2)
        whole.addLayout(self.line)
        whole.addWidget(self.failure)

    def fail(self, why: str) -> None:
        self.failure.setText(why)
        self.failure.setVisible(bool(why))

    def apply_theme(self, dark: bool) -> None:
        self.setStyleSheet(row_style("ioRow", bar_colour(dark)))
        self.title.setStyleSheet("font-size: 10pt; font-weight: 600;")
        self.title.updateGeometry()
        self.failure.setStyleSheet(colours.style("red", dark))


class _Readout(Column):
    """What the board says, large, always in the same column: as wide as the longest that one of `channels` may say."""

    def __init__(self, text: str, channels: list[Channel]) -> None:
        super().__init__(text, "UNKNOWN", *(with_unit(name, "") for c in channels for name in c.values or ()),
                         *(with_unit(_NUMBER, c.unit) for c in channels if c.values is None))
        self.setTextFormat(Qt.PlainText)
        self._look: tuple[str | None, bool] | None = None
        self._dark = True

    def say(self, text: str, key: str | None = None, *, large: bool = True) -> None:
        """`key`: the colour of a word that is no value."""
        self.setText(text)
        if (key, large) != self._look:
            self._look = key, large
            self._paint()

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self._paint()

    def _paint(self) -> None:
        key, large = self._look or (None, True)
        self.setStyleSheet((READOUT if large else "") + colours.style(key, self._dark))


class _Sends(_Row):
    """A row that somebody can change something with. `allow`: why not just now, or nothing."""

    def __init__(self, name: str, names: list[str]) -> None:
        super().__init__(name, names)
        self._why_not = ""
        self.senders: list[QPushButton] = []

    @property
    def why_not(self) -> str:
        return self._why_not

    def sender(self, text: str, click: Callable[[], None]) -> QPushButton:
        button = QPushButton(text)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda: click())
        self.senders.append(button)
        return button

    def allow(self, why_not: str) -> None:
        self._why_not = why_not
        self._show_whether_it_may_be()

    def _show_whether_it_may_be(self) -> None:
        for button in self.senders:
            if self.why_not and button.isDown():            # (from here on that is no click any more)
                self.fail(f"not sent: {self.why_not}")
            button.setEnabled(not self.why_not)
            button.setToolTip(self.why_not)

    def may_send(self) -> bool:
        """(The Enter key works in a field whose button is off.)"""
        self.fail(f"not sent: {self.why_not}" if self.why_not else "")
        return not self.why_not


class OutputRow(_Sends):
    """`send(value)`: somebody wants it to be that."""

    def __init__(self, spec: Output, names: list[str], channels: list[Channel], send: Callable[[Value], None]) -> None:
        super().__init__(spec.name, names)
        self.spec, self._send = spec, send
        self._view: OutputView | None = None
        self._wanted: Value | None = None               # asked for, and no answer yet
        self.reading = _Readout("UNKNOWN", channels)
        self.bar = None if spec.values is not None else Bar(spec.min, spec.max)
        self.away, self.pending = QLabel(), OneLine()
        self.away.setTextFormat(Qt.PlainText)
        self.away.setWordWrap(True)
        self.sides: dict[str, Side] = {}
        self.entry: Entry | None = None
        self.line.addWidget(self.reading)
        if any(c.values is None for c in channels):         # (the same place in every row)
            self.line.addWidget(self.bar) if self.bar is not None else self.line.addSpacing(BAR_WIDTH + self.line.spacing())
        if spec.values is not None and len(spec.values) <= SIDE_BY_SIDE:
            self._add_sides(list(spec.values))
        for label in (self.away, self.pending):
            self.line.addWidget(label)
        self.line.addStretch(1)
        if not self.sides:
            self.entry = Entry(spec)
            self.entry.entered.connect(self._set)
            self.line.addWidget(self.entry)
            self.line.addWidget(self.sender("Set", self._set))
        self.field = self.entry and self.entry.box
        self.show_output(None)

    def _add_sides(self, values: list[str]) -> None:
        row = QHBoxLayout()
        row.setSpacing(0)
        for value in values:
            side = self.sides[value] = Side(value, "off" if value == self.spec.safe else "on")
            side.setAccessibleName(f"{self.name} {value}")
            side.clicked.connect(partial(self._ask_for, value))
            self.senders.append(side)
            row.addWidget(side)
        self.line.addLayout(row)

    # ---- what somebody wants -----------------------------------------------------------------------------------
    def _set(self) -> None:
        if self.may_send():
            try:
                value = self.entry.value()
            except ValueError as exc:
                return self.fail(str(exc))
            self._ask_for(value)

    def _ask_for(self, value: Value, _checked: bool = False) -> None:
        self.fail("")
        self._wanted = value
        self._show_what_is_pending()
        self._send(value)

    def is_done(self, why_not: str) -> None:
        """What was asked for last is done, or not (`why_not`)."""
        self._wanted = None
        self.fail(why_not)
        self._show_what_is_pending()

    def _show_what_is_pending(self) -> None:
        self.pending.say("" if self._wanted is None else f"setting {with_unit(self._wanted, self.spec.unit)}…")
        self.pending.setVisible(self._wanted is not None)

    # ---- what is so --------------------------------------------------------------------------------------------
    def show_output(self, out: OutputView | None) -> None:
        """None: nobody can say."""
        self._view, unit = out, self.spec.unit
        value = None if out is None or out.state == "sent" else out.value
        if out is not None and out.state == "sent":
            self.reading.say(f"told {with_unit(out.asked, unit)}, cannot report itself", "amber", large=False)
        else:
            self.reading.say("UNKNOWN", "amber") if value is None else self.reading.say(with_unit(value, unit))
        if self.bar is not None:
            self.bar.show_value(value if isinstance(value, float) else None)
        away = out is not None and not is_at_its_safe_value(out)
        for name, side in self.sides.items():
            side.setChecked(name == value and not (away and name == self.spec.safe))
        reads_safe = value is not None and self.spec.same(value, self.spec.safe)     # (once, or although it was switched on)
        self.away.setText("" if not away else "not confirmed" if reads_safe else f"safe: {with_unit(self.spec.safe, unit)}")
        self.away.setVisible(away)

    def apply_theme(self, dark: bool) -> None:
        super().apply_theme(dark)
        self.reading.apply_theme(dark)
        self.away.setStyleSheet(colours.style("amber", dark))
        self.pending.setStyleSheet(colours.style("muted", dark))
        for part in (self.bar, self.entry):
            if part is not None:
                part.apply_theme(dark)
        for at, side in enumerate(self.sides.values()):
            side.setStyleSheet(side_style(side.property("side"), dark, first=at == 0, last=at == len(self.sides) - 1))


class InputRow(_Row):
    def __init__(self, spec: Channel, names: list[str], channels: list[Channel]) -> None:
        super().__init__(spec.name, names)
        self.spec = spec
        limited = spec.values is None and spec.min is not None and spec.max is not None
        self.reading = _Readout("–", channels)
        self.bar = Bar(spec.min, spec.max) if limited else None
        self.limits = QLabel(_limits(spec) if limited else "")
        self.line.addWidget(self.reading)
        if self.bar is not None:
            self.line.addWidget(self.bar)
            self.line.addWidget(self.limits)
        self.line.addStretch(1)

    def show_reading(self, r: Reading | None) -> None:
        if r is not None and r.fault is not None:
            self.reading.say(r.fault, "amber" if r.fault == "stale" else "red")
        else:
            self.reading.say("–" if r is None or r.value is None else with_unit(r.value, self.spec.unit))
        if self.bar is not None:
            self.bar.show_value(r.value if r is not None and r.fault is None and isinstance(r.value, float) else None)

    def apply_theme(self, dark: bool) -> None:
        super().apply_theme(dark)
        self.reading.apply_theme(dark)
        self.limits.setStyleSheet(colours.style("muted", dark))
        if self.bar is not None:
            self.bar.apply_theme(dark)


class CommandRow(_Sends):
    """`send(parameters)`: somebody wants it to be carried out."""

    def __init__(self, spec: Action, names: list[str], send: Callable[[dict[str, Value]], None]) -> None:
        super().__init__(spec.name, names)
        self.spec, self._send = spec, send
        self._runs = False
        self.answer = QLabel()
        self.answer.setTextFormat(Qt.PlainText)
        self.answer.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.answer.setWordWrap(True)
        self.line.addWidget(self.answer, 1)
        self.entries: dict[str, Entry] = {}
        self.labels: list[QLabel] = []
        for name, channel in spec.params.items():
            label = QLabel(name)
            entry = self.entries[name] = Entry(channel)
            entry.entered.connect(self._run)
            self.labels.append(label)
            self.line.addWidget(label)
            self.line.addWidget(entry)
        self.fields = {name: entry.box for name, entry in self.entries.items()}
        self.run_button = self.sender("Run", self._run)
        self.line.addWidget(self.run_button)

    @property
    def why_not(self) -> str:
        return self._why_not or ("it is still running" if self._runs else "")

    def _run(self) -> None:
        if not self.may_send():
            return
        try:
            params = {name: entry.value() for name, entry in self.entries.items()}
        except ValueError as exc:
            return self.fail(str(exc))
        self._runs = True
        self._show_whether_it_may_be()
        self.answer.setText("running…")
        self._send(params)

    def is_done(self, values: Mapping[str, str] | None, why_not: str) -> None:
        """`values`: from the reply of the board."""
        self._runs = False
        self._show_whether_it_may_be()
        self.fail(why_not)
        self.answer.setText("" if values is None else ", ".join(f"{name} = {value}" for name, value in values.items()) or
                            f"done at {time.strftime('%H:%M:%S')}")

    def apply_theme(self, dark: bool) -> None:
        super().apply_theme(dark)
        for label in (self.answer, *self.labels):
            label.setStyleSheet(colours.style("muted", dark))
        for entry in self.entries.values():
            entry.apply_theme(dark)
