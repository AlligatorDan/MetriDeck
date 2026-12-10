"""The setup-form helpers both pages build on: the step field, the choice combo, the read-back flash and the
channel-coloured group box. Moved out of `capture_tab` unchanged, so the Hantek page keeps the same look and
behaviour (its tests stay green) and the Fluke panel's settings form builds the same kind of controls."""
from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QComboBox, QFormLayout, QGroupBox, QLineEdit

from . import colours
from .quantities import eng  # quantities.eng, not units.format_eng: the Hantek's own formatting (µ, no-prefix units)

SETUP_COLUMN_W = 320        # the setup column's width in px, the Hantek page's own: both pages size their
                            # fields from it, so the two forms' controls are the same width side by side (I1)
PLAIN_UNITS = frozenset({"div"})     # a count, not a measured quantity: '0 div', never '0 mdiv'


def show(value: float, unit: str) -> str:
    """One value in the form's words, for a listed step and for a read-back that is not on the list alike:
    engineering with an SI prefix for a measured unit ('500 mV', '1 ms'), plain with a suffix word for a count
    ('0 div', '-0.8 div'). Never a bare `str(value)` - the Hantek page shows every value with its unit."""
    if unit in PLAIN_UNITS:
        return f"{value:g} {unit}"
    return eng(value, unit)


class NoWheelCombo(QComboBox):
    """The mouse wheel changes the value only when the box has focus: scrolling the panel past a combo box never
    changes a scope setting by accident."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.setFocusPolicy(Qt.StrongFocus)          # the wheel does not give it focus either

    def wheelEvent(self, e) -> None:
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class StepCombo(NoWheelCombo):
    """An editable list of 1-2-5 steps with units ('500 mV'); a typed value is allowed too. The mouse wheel
    steps only when the list has focus (scrolling the panel never changes a setting by accident)."""

    def __init__(self, unit: str, values) -> None:
        super().__init__()
        self.unit = unit
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setFocusPolicy(Qt.StrongFocus)
        self.set_values(values)
        self.setCurrentIndex(-1)
        self.lineEdit().setPlaceholderText("")

    def set_values(self, values) -> None:
        text = self.currentText()
        self.blockSignals(True)
        self.clear()
        for v in values:
            self.addItem(show(v, self.unit), v)
        self.setEditText(text)
        self.blockSignals(False)

    def value_text(self) -> str:
        """The text with the unit removed, for parse_eng ('500 mV' -> '500m')."""
        t = self.currentText().strip().replace("µ", "u")
        if self.unit and t.endswith(self.unit):
            t = t[: -len(self.unit)]
        return t.strip()

    def text(self) -> str:                          # the same interface as a QLineEdit for populate/tests
        return self.currentText()

    def setText(self, text: str) -> None:
        i = self.findText(text)
        if i >= 0:
            self.setCurrentIndex(i)
        else:
            self.setEditText(text)


FLASH_MS = 1500
_OK_STYLE = "background-color: rgba(60, 180, 75, 90);"
_DIFF_STYLE = "background-color: rgba(245, 166, 35, 110);"


def flash(widget, ok: bool, tip: str = "") -> None:
    """Briefly colour a field after the read-back: green = applied, amber = the instrument chose another value."""
    target = widget.lineEdit() if isinstance(widget, QComboBox) else widget
    target.setStyleSheet(_OK_STYLE if ok else _DIFF_STYLE)
    widget.setToolTip(tip)
    QTimer.singleShot(FLASH_MS if ok else 4 * FLASH_MS, target, lambda: target.setStyleSheet(""))   # not after it is gone


def titled(box: QGroupBox, title: str, key: str, dark: bool = True) -> None:
    """A group box whose title is in the colour of `key` ('ch1', 'ch2', 'gen'); `apply_theme` re-colours it."""
    box.setTitle(title)
    box.setStyleSheet(f"QGroupBox::title {{ color: {colours.text(key, dark)}; }}")


def tone_label(label, key: str | None, dark: bool) -> None:
    """A label in the colour of `key` ('amber', 'red', 'gen', 'muted' or None); `apply_theme` re-colours it."""
    label.setStyleSheet(colours.style(key, dark))


def edit(form: QFormLayout, label: str, unit: str = "", steps=None, *, commit):
    """A field sent when Enter is pressed, a step is picked, or focus leaves it changed — the Hantek page's
    `_edit` body, shared so the Fluke panel's form behaves the same. `commit` is called with the field."""
    if steps is not None:
        e = StepCombo(unit, steps)
        e.editingFinished = e.lineEdit().editingFinished        # the QLineEdit interface (tests, callers)
        e.lineEdit().editingFinished.connect(lambda: commit(e))
        e.activated.connect(lambda _i: commit(e))
    else:
        e = QLineEdit()
        e.unit = unit
        e.editingFinished.connect(lambda: commit(e))
        if unit:
            e.setPlaceholderText(unit)
    e.shown = ""                                # the text last shown from the scope (or sent)
    form.addRow(label, e)
    return e


def combo(form: QFormLayout, label: str, items, *, pick):
    """A blank-until-read choice combo — the Hantek page's `_combo` body, shared. `pick` is called with the
    combo when the user picks an item."""
    c = NoWheelCombo()
    c.addItems([str(i) for i in items])
    c.setCurrentIndex(-1)                   # blank until the scope's value is known
    c.activated.connect(lambda _i: pick(c))
    form.addRow(label, c)
    return c