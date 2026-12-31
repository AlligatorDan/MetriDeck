"""The setup-form helpers both pages build on: the step field, the choice combo, the read-back flash and the
channel-coloured group box. Moved out of `capture_tab` unchanged, so the Hantek page keeps the same look and
behaviour (its tests stay green) and the Fluke panel's settings form builds the same kind of controls."""
from __future__ import annotations

from decimal import Decimal, DecimalException, ROUND_HALF_UP
import re

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QComboBox, QFormLayout, QGroupBox, QLineEdit, QPushButton, QScrollArea,
                               QSizePolicy, QSplitter, QWidget)

from .. import colours
from ..quantities import eng  # quantities.eng, not units.format_eng: the Hantek's own formatting (µ, no-prefix units)

SETUP_COLUMN_W = 360        # the setup column's width in px: both pages size their fields from it so the
                            # two forms' columns are the same width side by side, and a Fluke column fits
                            # without a horizontal scrollbar (I1)
PLAIN_UNITS = frozenset({"div"})     # a count, not a measured quantity: '0 div', never '0 mdiv'
SI_PREFIXES = {
    "k": Decimal("1e3"),
    "m": Decimal("1e-3"),
    "u": Decimal("1e-6"),
    "µ": Decimal("1e-6"),
    "\u03bc": Decimal("1e-6"),
    "n": Decimal("1e-9"),
}
_FIELD_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)\s*$")
_MIN_MAG = Decimal("1e-12")
_MAX_MAG = Decimal("1e6")


def parse_field(text: str, unit: str, steps=None, grid=None) -> Decimal:
    """Parse a typed field value using Decimal-only arithmetic (R7-10, R7-13).

    Accepts SI prefixes (m, u, µ, n, k) and an optional unit matching `unit` ('V', 's', or 'div').
    Rejects wrong units, NaN, Inf, empty text, DecimalException, and magnitudes outside [1e-12, 1e6]
    in base units (except exact zero) with a person-readable ValueError.
    With `steps`, snaps to the nearest step; with `grid`, snaps to the grid (ROUND_HALF_UP).
    """
    raw = text.strip()
    if not raw:
        raise ValueError(f"Enter a number{f' in {unit}' if unit else ''}")
    m = _FIELD_RE.match(raw)
    if m is None:
        raise ValueError(f"{raw!r} is not a valid {unit or 'number'} value")
    num_str, suffix = m.group(1), m.group(2)
    try:
        val = Decimal(num_str)
    except DecimalException as exc:
        raise ValueError(f"{raw!r} is not a valid {unit or 'number'} value") from exc
    if not val.is_finite():
        raise ValueError(f"{raw!r} is not a finite number")

    scale = Decimal(1)
    if suffix:
        if unit in PLAIN_UNITS:
            if suffix.lower() != unit.lower():
                raise ValueError(f"{raw!r} has the wrong unit; expected {unit}")
            scale = Decimal(1)
        elif suffix in SI_PREFIXES:
            scale = SI_PREFIXES[suffix]
        elif unit and suffix.lower() == unit.lower():
            scale = Decimal(1)
        elif unit and len(suffix) >= 2 and suffix[0] in SI_PREFIXES and suffix[1:].lower() == unit.lower():
            scale = SI_PREFIXES[suffix[0]]
        else:
            raise ValueError(f"{raw!r} has the wrong unit; expected {unit or 'a plain number'}")

    try:
        if val != 0:
            abs_val = val.copy_abs()
            if abs_val > _MAX_MAG / scale or abs_val < _MIN_MAG / scale:
                raise ValueError(f"{raw!r} is outside the allowed range")
        if scale != 1:
            val = val * scale
        if grid is not None:
            g = grid if isinstance(grid, Decimal) else Decimal(str(grid))
            val = (val / g).to_integral_value(rounding=ROUND_HALF_UP) * g
        if steps is not None:
            step_list = [s if isinstance(s, Decimal) else Decimal(str(s)) for s in steps]
            if step_list:
                val = min(step_list, key=lambda s: (abs(s - val), -abs(s)))
    except DecimalException as exc:
        raise ValueError(f"{raw!r} is not a valid {unit or 'number'} value") from exc
    return val


def scroll_column(widget: QWidget, *, object_name: str = "") -> QScrollArea:
    """Shared setup-column scroll container (I1): identical frame, margins, and scrollbar reservation so
    both pages' forms and fields have the exact same width regardless of window height."""
    if widget.layout() is not None:
        widget.layout().setContentsMargins(6, 6, 6, 6)
    scroll = QScrollArea()
    if object_name:
        scroll.setObjectName(object_name)
    scroll.setFrameShape(QScrollArea.NoFrame)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
    scroll.setWidgetResizable(True)
    scroll.setWidget(widget)
    return scroll


def split(controls: QWidget, canvas: QWidget, *, controls_on_right: bool = True) -> QSplitter:
    """Horizontal splitter with the shared setup-column width (I1).

    In Option B (Scope-First Canvas, default `controls_on_right=True`), the waveform canvas sits on the left
    (`index 0`, stretch `1`) and the collapsible controls inspector docks on the right (`index 1`, width
    `SETUP_COLUMN_W`). Pass `controls_on_right=False` for legacy left-controls placement."""
    s = QSplitter(Qt.Horizontal)
    if controls_on_right:
        s.addWidget(canvas)
        s.addWidget(controls)
        s.setStretchFactor(0, 1)
        s.setStretchFactor(1, 0)
        s.setCollapsible(0, False)
        s.setCollapsible(1, True)
        s.setSizes([880, SETUP_COLUMN_W])
    else:
        s.addWidget(controls)
        s.addWidget(canvas)
        s.setStretchFactor(0, 0)
        s.setStretchFactor(1, 1)
        s.setSizes([SETUP_COLUMN_W, 880])
    return s


def make_controls_toggle(controls: QWidget, splitter: QSplitter) -> QPushButton:
    """Shared 'Hide controls' / 'Show controls' toggle button for any scope workspace (Hantek, Fluke, plugins)."""
    btn = QPushButton("Hide controls")
    btn.setCheckable(True)
    btn.setChecked(True)
    btn.setToolTip("Show or collapse the right-hand instrument controls inspector")
    saved_width = [SETUP_COLUMN_W]

    def _toggle(show: bool) -> None:
        if show:
            controls.show()
            btn.setText("Hide controls")
            total = max(sum(splitter.sizes()), 880 + SETUP_COLUMN_W)
            w = max(240, min(saved_width[0], max(240, total - 400)))
            idx = splitter.indexOf(controls)
            splitter.setSizes([w, total - w] if idx == 0 else [total - w, w])
        else:
            idx = splitter.indexOf(controls)
            if 0 <= idx < len(splitter.sizes()) and splitter.sizes()[idx] > 0:
                saved_width[0] = splitter.sizes()[idx]
            controls.hide()
            btn.setText("Show controls")

    btn.toggled.connect(_toggle)
    return btn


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
        t = self.currentText().strip().replace("µ", "u").replace("μ", "u")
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
    """A group box whose title (and left accent border via dynamic property) uses `key` ('ch1', 'ch2', 'gen')."""
    box.setTitle(title)
    box.setProperty("accent", key)
    box.setStyleSheet(f"QGroupBox::title {{ color: {colours.text(key, dark)}; }}")
    style = box.style()
    if style is not None:
        style.unpolish(box)
        style.polish(box)


def tone_label(label, key: str | None, dark: bool) -> None:
    """A label in the colour of `key` ('amber', 'red', 'gen', 'muted' or None); `apply_theme` re-colours it."""
    label.setStyleSheet(colours.style(key, dark))


def edit(form: QFormLayout, label: str, unit: str = "", steps=None, *, commit):
    """A field sent when Enter is pressed, a step is picked, or focus leaves it changed — the Hantek page's
    `_edit` body, shared so the Fluke panel's form behaves the same. `commit` is called with the field."""
    if steps is not None:
        e = StepCombo(unit, steps)
        e.picked = False
        e.editingFinished = e.lineEdit().editingFinished        # the QLineEdit interface (tests, callers)
        e.lineEdit().editingFinished.connect(lambda: (setattr(e, "picked", False), commit(e)))
        e.activated.connect(lambda _i: (setattr(e, "picked", True), commit(e)))
    else:
        e = QLineEdit()
        e.unit = unit
        e.editingFinished.connect(lambda: commit(e))
        if unit:
            e.setPlaceholderText(unit)
    e.shown = ""                                # the text last shown from the scope (or sent)
    e.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
    form.addRow(label, e)
    return e


def combo(form: QFormLayout, label: str, items, *, pick):
    """A blank-until-read choice combo — the Hantek page's `_combo` body, shared. `pick` is called with the
    combo when the user picks an item."""
    c = NoWheelCombo()
    c.addItems([str(i) for i in items])
    c.setCurrentIndex(-1)                   # blank until the scope's value is known
    c.activated.connect(lambda _i: pick(c))
    c.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
    form.addRow(label, c)
    return c