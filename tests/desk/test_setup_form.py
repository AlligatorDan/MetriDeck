"""The shared setup-form helpers the Fluke panel and the Hantek page both build on, lifted out of capture_tab.py
without changing either page's behaviour: the step field, the choice combo, the read-back flash and the
channel-coloured group box."""
from __future__ import annotations

from decimal import Decimal
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import (QApplication, QComboBox, QFormLayout, QGroupBox, QLabel, QLineEdit,  # noqa: E402
                               QWidget)

from metrideck.desk import capture_tab as ct  # noqa: E402
from metrideck.desk import setup_form as sf  # noqa: E402


def test_capture_tab_reexports_the_shared_helpers():
    """The Hantek page keeps using them through its own names; its tests were written against them."""
    assert ct.FLASH_MS == sf.FLASH_MS
    assert ct._OK_STYLE == sf._OK_STYLE
    assert ct._DIFF_STYLE == sf._DIFF_STYLE
    assert ct.NoWheelCombo is sf.NoWheelCombo
    assert ct.StepCombo is sf.StepCombo
    assert ct.flash is sf.flash
    assert ct.titled is sf.titled
    assert ct.tone_label is sf.tone_label
    assert ct.edit is sf.edit
    assert ct.combo is sf.combo


def test_step_combo_lists_and_accepts_typed_values(qtbot):
    """The same editable 1-2-5 list the Hantek page uses, with the same text/value interface."""
    combo = sf.StepCombo("V", (0.001, 0.002, 0.005, 0.01, 0.5))
    assert [combo.itemText(i) for i in range(combo.count())][:4] == ["1 mV", "2 mV", "5 mV", "10 mV"]
    assert combo.currentText() == ""                 # blank until the read fills it
    combo.setText("5 mV")
    assert combo.text() == "5 mV" and combo.currentText() == "5 mV"
    combo.setText("300 mV")                          # a typed value is allowed
    assert combo.text() == "300 mV"
    assert combo.value_text() == "300 m"


def test_no_wheel_combo_is_blank_until_a_value_is_set_and_steps_only_when_focused(qtbot):
    """Scrolling the panel past a combo never changes a setting by accident: the wheel steps only with focus."""
    combo = sf.NoWheelCombo()
    combo.addItems(["DC", "AC", "Ext"])
    combo.setCurrentIndex(-1)
    assert combo.currentText() == ""                 # blank until the read fills it
    assert combo.focusPolicy() == Qt.StrongFocus
    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120), Qt.NoButton,
                     Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(combo, ev)
    assert combo.currentIndex() == -1                # unfocused: the wheel is ignored
    combo.setCurrentIndex(0)
    QApplication.sendEvent(combo, ev)
    assert combo.currentIndex() == 0                 # still nothing without focus
    combo.hasFocus = lambda: True                    # offscreen grants no real focus; the handler only asks
    QApplication.sendEvent(combo, ev)
    assert combo.currentIndex() != 0                 # focused: the wheel steps


def test_flash_gives_green_then_amber_then_plain(qtbot):
    """A confirmed change flashes green; one the meter chose flashes amber for four times as long."""
    label = QLabel("x")
    combo = QComboBox()
    combo.setEditable(True)
    combo.addItem("a")
    assert label.styleSheet() == "" and combo.lineEdit() is not None
    sf.flash(label, True)
    assert label.styleSheet() == sf._OK_STYLE
    sf.flash(label, False, "the meter chose another value")
    assert label.styleSheet() == sf._DIFF_STYLE and label.toolTip() == "the meter chose another value"
    sf.flash(combo, True)                            # the combo's own line edit carries the flash
    assert combo.lineEdit().styleSheet() == sf._OK_STYLE


def test_flash_clears_itself_after_its_timer(qtbot, monkeypatch):
    """The colour is brief: green clears after FLASH_MS, amber (the meter chose) after four times as long."""
    assert sf.FLASH_MS == 1500
    monkeypatch.setattr(sf, "FLASH_MS", 50)
    label = QLabel("x")
    sf.flash(label, True)
    assert label.styleSheet() == sf._OK_STYLE
    qtbot.waitUntil(lambda: label.styleSheet() == "", timeout=sf.FLASH_MS + 3000)
    sf.flash(label, False)
    assert label.styleSheet() == sf._DIFF_STYLE
    qtbot.waitUntil(lambda: label.styleSheet() == "", timeout=4 * sf.FLASH_MS + 3000)


def test_titled_box_colours_its_title_and_follows_the_theme(qtbot):
    """A titled box shows its title in the channel's colour and follows a theme switch."""
    box = QGroupBox()
    sf.titled(box, "CH1", "ch1")
    assert box.title() == "CH1"
    assert box.styleSheet() == "QGroupBox::title { color: #f2c744; }"
    sf.titled(box, "CH1", "ch1", dark=False)
    assert box.styleSheet() == "QGroupBox::title { color: #8a6500; }"


def test_tone_label_colours_a_label_and_can_be_plain(qtbot):
    label = QLabel("warning")
    sf.tone_label(label, "amber", True)
    assert label.styleSheet() == "color: #f5a623;"
    sf.tone_label(label, None, True)
    assert label.styleSheet() == ""


def test_edit_row_builds_a_step_field_and_a_plain_field(qtbot):
    """The Hantek page's `_edit` body, shared: a StepCombo over steps or a plain line edit, added to the form."""
    form = QFormLayout()
    box = QWidget()
    box.setLayout(form)
    commits = []
    e = sf.edit(form, "V/div", unit="V", steps=(0.001, 0.002, 0.005),
                commit=lambda w: commits.append(w.text()))
    assert isinstance(e, sf.StepCombo) and e.unit == "V" and e.shown == ""
    assert form.rowCount() == 1 and form.labelForField(e).text() == "V/div"
    e.setText("5 mV")
    e.editingFinished.emit()
    assert commits == ["5 mV"]                       # committed when Enter is pressed or focus leaves
    line = sf.edit(form, "Position", unit="div", commit=lambda w: commits.append(w.text()))
    assert isinstance(line, QLineEdit) and line.unit == "div" and line.placeholderText() == "div"
    line.setText("2 div")
    line.editingFinished.emit()
    assert commits[-1] == "2 div"


def test_combo_row_is_blank_until_a_pick(qtbot):
    """The Hantek page's `_combo` body, shared: blank until the scope's value is known; the pick is reported."""
    form = QFormLayout()
    box = QWidget()
    box.setLayout(form)
    picks = []
    c = sf.combo(form, "Coupling", ("DC", "AC"), pick=lambda w: picks.append(w.currentText()))
    assert isinstance(c, sf.NoWheelCombo)
    assert c.currentText() == "" and c.currentIndex() == -1     # blank until the read fills it
    assert form.rowCount() == 1
    c.setCurrentIndex(0)
    c.activated.emit(0)
    assert picks == ["DC"]


@pytest.mark.parametrize("text, unit, steps, grid, expected", [
    ("500 mV", "V", None, None, Decimal("0.5")),
    ("0.36m", "V", None, None, Decimal("0.00036")),
    ("200 µs", "s", None, None, Decimal("0.0002")),
    ("200 us", "s", None, None, Decimal("0.0002")),
    ("50 ns", "s", None, None, Decimal("5e-8")),
    ("1.5 kV", "V", None, None, Decimal("1500")),
    ("1.25", "div", None, Decimal("0.04"), Decimal("1.24")),
    ("-0.18 div", "div", None, Decimal("0.04"), Decimal("-0.20")),
    ("0.18", "div", None, Decimal("0.04"), Decimal("0.20")),
    ("3 mV", "V", (Decimal("0.002"), Decimal("0.005")), None, Decimal("0.002")),
    ("7 ns", "s", (Decimal("5e-9"), Decimal("1e-8")), None, Decimal("5e-9")),
])
def test_parse_field_accepts_si_units_and_snaps_with_decimal(text, unit, steps, grid, expected):
    """R7-10: Decimal-only parsing, SI prefixes, matching unit, and ROUND_HALF_UP snapping."""
    assert sf.parse_field(text, unit, steps=steps, grid=grid) == expected


def test_parse_field_level_0_36m_at_2mv_div_rounds_half_up_to_0_20_div():
    """R7-10: 0.36m at 2 mV/div is 0.18 div, halfway between 0.16 and 0.20; Decimal ROUND_HALF_UP gives +0.20 div."""
    volts = sf.parse_field("0.36m", "V")
    divs = volts / Decimal("0.002")
    snapped = sf.parse_field(str(divs), "div", grid=Decimal("0.04"))
    assert snapped == Decimal("0.20")


@pytest.mark.parametrize("text, unit", [
    ("1 s", "V"),
    ("1 ms", "V"),
    ("NaN", "V"),
    ("nan", "div"),
    ("inf", "s"),
    ("-inf", "V"),
    ("abc", "V"),
    ("abc", "div"),
    ("1 div", "V"),
    ("1 V", "div"),
    ("", "V"),
    ("   ", "div"),
])
def test_parse_field_rejects_wrong_unit_non_finite_and_garbage(text, unit):
    """R7-10: wrong unit, NaN, inf, empty text and non-numbers raise ValueError."""
    with pytest.raises(ValueError):
        sf.parse_field(text, unit)


@pytest.mark.parametrize("text, unit, grid", [
    ("1e999999 div", "div", Decimal("0.04")),
    ("1e9999999999 V", "V", None),
    ("1e7 V", "V", None),
    ("-2e6 V", "V", None),
    ("1000000.00000000000000000000001 V", "V", None),
    ("-1000000.00000000000000000000001 V", "V", None),
    ("0.99999999999999999999999999999e-12 V", "V", None),
    ("-0.99999999999999999999999999999e-12 V", "V", None),
    ("1e-13 V", "V", None),
    ("1e-4 nV", "V", None),
    ("1e4 kV", "V", None),
])
def test_parse_field_catches_decimal_exceptions_and_enforces_range(text, unit, grid):
    """R7-13 (N7): DecimalException (Overflow, InvalidOperation, ...) and magnitudes outside
    [1e-12, 1e6] base units raise ValueError instead of DecimalException."""
    with pytest.raises(ValueError):
        sf.parse_field(text, unit, grid=grid)


@pytest.mark.parametrize("text, unit, expected", [
    ("0", "V", Decimal("0")),
    ("0 V", "V", Decimal("0")),
    ("0 div", "div", Decimal("0")),
    ("0.0 mV", "V", Decimal("0")),
    ("1e6 V", "V", Decimal("1e6")),
    ("-1e6 V", "V", Decimal("-1e6")),
    ("1e-12 V", "V", Decimal("1e-12")),
    ("-1e-12 V", "V", Decimal("-1e-12")),
])
def test_parse_field_allows_exact_zero_and_boundary_magnitudes(text, unit, expected):
    """R7-13: exact zero and boundary values [1e-12, 1e6] are accepted."""
    assert sf.parse_field(text, unit) == expected