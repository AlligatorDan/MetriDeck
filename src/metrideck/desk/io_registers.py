"""Registers and coils of a Modbus module by number, in the terminal of an I/O board: fields to read and to write them, and a
table with what stands there. It sends nothing itself: `read` and `write` say what somebody wants."""
from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..auxio.address import BITS, WRITTEN, Table
from ..auxio.profile import IoProfile
from ..auxio.registers import check_place, check_words, from_words, in_the_file, manual_number, to_words
from .. import colours
from .setup_form import NoWheelCombo

_KINDS: tuple[tuple[str, Table], ...] = (("Holding register", "register"), ("Input register", "input_register"), ("Coil", "coil"),
                                         ("Discrete input", "discrete_input"))
_TYPES = ("uint16", "int16", "uint32", "int32", "float32")
_WORD_ORDERS = (("high word first", "big"), ("low word first", "little"))
_COLUMNS = ("Address", "Manual no.", "Hex", "Value", "In the file")
_TABLE_HEIGHT = 170             # so high at most: more rows are scrolled


def _whole(field: QLineEdit) -> int:
    text, name = field.text().strip(), field.accessibleName()
    if not text:
        raise ValueError(f"{name}: a number is missing")
    try:
        return int(text, 16 if text.lower().startswith("0x") else 10)
    except ValueError:
        raise ValueError(f"{name}: {text} is no whole number") from None


class RegisterForm(QWidget):
    """`read(device, table, address, count)`: so many registers or coils. `write(device, table, address, words)`."""

    read = Signal(int, str, int, int)
    write = Signal(int, str, int, object)

    def __init__(self) -> None:
        super().__init__()
        self.profile: IoProfile | None = None
        self._why_not = self._why_not_read = ""
        self._stands: tuple[int, Table, int, list[int]] | None = None     # what was read last, and where
        self._labels: list[QLabel] = []
        self._dark = True
        self.device, self.address = self._field("device", 44), self._field("address", 64)
        self.count, self.value = self._field("count", 52), self._field("value", 104)
        self.kind, self.type, self.word_order = NoWheelCombo(), NoWheelCombo(), NoWheelCombo()
        for text, table in _KINDS:
            self.kind.addItem(text, table)
        self.type.addItems(_TYPES)
        for text, order in _WORD_ORDERS:
            self.word_order.addItem(text, order)
        for box, name in ((self.kind, "kind"), (self.type, "type"), (self.word_order, "word order")):
            box.setAccessibleName(name)
            box.currentIndexChanged.connect(self._another_kind)
        self.count.setToolTip("How many values, one after the other. One with 32 bits takes two registers.")
        self.read_button, self.write_button = self._button("Read", self._read), self._button("Write", self._write)
        for field in (self.device, self.address, self.count):
            field.returnPressed.connect(self._read)
        self.value.returnPressed.connect(self._write)
        self.said = QLabel()
        self.said.setTextFormat(Qt.PlainText)
        self.said.setWordWrap(True)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setMaximumHeight(_TABLE_HEIGHT)
        whole = QVBoxLayout(self)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.setSpacing(6)
        whole.addLayout(self._row(self._label("Device"), self.device, self.kind, self._label("Address"), self.address))
        whole.addLayout(self._row(self._label("Count"), self.count, self.type, self.word_order, last=self.read_button))
        whole.addLayout(self._row(self._label("Value"), self.value, last=self.write_button))
        whole.addWidget(self.said)
        whole.addWidget(self.table)
        self.address.setText("0")
        self.count.setText("1")
        self._say("")
        self._another_kind()

    # ---- what it is made of ------------------------------------------------------------------------------------
    @staticmethod
    def _field(name: str, width: int) -> QLineEdit:
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setAlignment(Qt.AlignRight)
        field.setFixedWidth(width)
        return field

    @staticmethod
    def _button(text: str, click: Callable[[], None]) -> QPushButton:
        button = QPushButton(text)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda: click())
        return button

    def _label(self, text: str) -> QLabel:
        self._labels.append(QLabel(text))
        return self._labels[-1]

    @staticmethod
    def _row(*widgets: QWidget, last: QWidget | None = None) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        for widget in widgets:
            row.addWidget(widget)
        row.addStretch(1)
        if last is not None:
            row.addWidget(last)
        return row

    def use(self, profile: IoProfile) -> None:
        """The description that is in force. What somebody has entered stays."""
        self.profile = profile
        if not self.device.text():
            self.device.setText(str(profile.settings.device_id))
        self.table.setColumnHidden(len(_COLUMNS) - 1, not (profile.outputs or profile.inputs))
        self._show_table()

    # ---- what is entered -----------------------------------------------------------------------------------------
    @property
    def _table(self) -> Table:
        return self.kind.currentData()

    @property
    def _registers_each(self) -> int:
        return 2 if self._table not in BITS and self.type.currentText().endswith("32") else 1

    def _another_kind(self, _index: int = 0) -> None:
        self.type.setEnabled(self._table not in BITS)
        self.word_order.setVisible(self._registers_each == 2)
        self._show_what_may_be()
        self._show_table()

    def _read(self) -> None:
        if self._why_not_read:
            return self._say(f"not sent: {self._why_not_read}", "red")
        try:
            device, address, count = _whole(self.device), _whole(self.address), _whole(self.count) * self._registers_each
            check_place(self.profile, device, self._table, address, count)
        except ValueError as exc:
            return self._say(str(exc), "red")
        self._say("reading…")
        self.read.emit(device, self._table, address, count)

    def _write(self) -> None:
        if why_not := self._why_not_write():
            return self._say(f"not sent: {why_not}", "red")
        try:
            device, address = _whole(self.device), _whole(self.address)
            words = to_words(self.value.text(), "bit" if self._table in BITS else self.type.currentText(),
                             self.word_order.currentData())
            check_place(self.profile, device, self._table, address, len(words))
        except ValueError as exc:
            return self._say(str(exc), "red")
        self._say("writing…")
        self.write.emit(device, self._table, address, words)

    # ---- what may be done just now -------------------------------------------------------------------------------
    def allow(self, why_not: str, why_not_read: str) -> None:
        self._why_not, self._why_not_read = why_not, why_not_read
        self._show_what_may_be()

    def _why_not_write(self) -> str:
        if self._table not in WRITTEN:
            try:
                check_words(self._table, [0])
            except ValueError as exc:
                return str(exc)
        return self._why_not

    def _show_what_may_be(self) -> None:
        for button, why_not in ((self.read_button, self._why_not_read), (self.write_button, self._why_not_write())):
            button.setEnabled(not why_not)
            button.setToolTip(why_not)

    # ---- what became of it ---------------------------------------------------------------------------------------
    def _say(self, text: str, key: str = "muted") -> None:
        self._key = key
        self.said.setText(text)
        self.said.setVisible(bool(text))
        self.said.setStyleSheet(colours.style(key, self._dark))

    def show_words(self, device: int, table: Table, address: int, words: Sequence[int]) -> None:
        """What stands there."""
        self._stands = device, table, address, list(words)
        self._say("")
        self._show_table()

    def read_failed(self, why: str) -> None:
        self._stands = None
        self._say(why, "red")
        self._show_table()

    def write_is_done(self, written: bool, why_not: str = "") -> None:
        self._say(f"written at {time.strftime('%H:%M:%S')}" if written else why_not, "muted" if written else "red")

    def _show_table(self) -> None:
        rows = [] if self._stands is None or self.profile is None else self._rows(*self._stands)
        self.table.setRowCount(len(rows))
        for at, row in enumerate(rows):
            for column, text in enumerate(row):
                item = QTableWidgetItem(text)
                if column < len(_COLUMNS) - 1:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(at, column, item)
        self.table.setVisible(bool(rows))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

    def _rows(self, device: int, table: Table, address: int, words: list[int]) -> list[tuple[str, ...]]:
        """One for each value. Another type shows the same words anew."""
        bits = table in BITS
        kind = "bit" if bits else self.type.currentText()
        each = 2 if kind.endswith("32") else 1
        rows = []
        for n in range(0, len(words), each):
            some = words[n:n + each]
            value = "–" if len(some) < each else f"{from_words(some, kind, self.word_order.currentData()):.10g}"
            rows.append((str(address + n), manual_number(table, address + n), " ".join(f"{w}" if bits else f"{w:04X}" for w in some),
                         value, in_the_file(self.profile, device, table, address + n, words[n:])))
        return rows

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        for label in self._labels:
            label.setStyleSheet(colours.style("muted", self._dark))
        self.said.setStyleSheet(colours.style(self._key, self._dark))
