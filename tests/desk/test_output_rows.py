"""A supply or load is one card, with one row for each output. What a click does is in `test_output_clicks.py` and
`test_output_panel.py`; here is what stands where."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QAbstractSpinBox,
    QComboBox,
    QLabel,
    QPushButton,
    QWidget,
)

from metrideck.desk.scpi_panel import _Side  # noqa: E402
from metrideck.drivers.scpi_profile import LOAD_INPUT  # noqa: E402

from .output_rig import LOAD, SUPPLY, Panel  # noqa: E402
from .test_supplies_page import bench, config, make_window  # noqa: E402,F401  (fixtures)

OUTPUTS = ("CH1", "CH2", "CH3")


def buttons(widget: QWidget) -> list[str]:
    """What the buttons that can be seen in it say, from left to right."""
    return [b.text() for b in sorted(seen(widget, QPushButton), key=lambda b: b.mapTo(widget, QPoint(0, 0)).x())]


def seen(widget: QWidget, kind: type) -> list:
    return [w for w in widget.findChildren(kind) if w.isVisibleTo(widget)]


def says(widget: QWidget) -> str:
    return " | ".join(label.text() for label in seen(widget, QLabel) if label.text())


def marked(panel: Panel, ch: str = "CH1") -> list[str]:
    """Which of `OFF` and `ON` is marked as the one that is true."""
    return [b.text() for b in seen(panel.w.row_of(ch), QPushButton) if b.isChecked()]


def cut(widget: QWidget) -> list[str]:
    """What cannot be read in full, or does not fit in `widget`."""
    bad = []
    for w in (w for kind in (QLabel, QAbstractButton, QAbstractSpinBox, QComboBox) for w in seen(widget, kind)):
        if isinstance(w.parentWidget(), (QAbstractSpinBox, QComboBox)):
            continue
        needs = w.minimumSizeHint() if isinstance(w, QLabel) and w.wordWrap() else w.sizeHint()
        right = w.mapTo(widget, QPoint(w.width(), 0)).x()
        if w.width() < needs.width() or w.height() < needs.height() or right > widget.width():
            text = w.text() if hasattr(w, "text") else w.currentText()
            bad.append(f"{type(w).__name__} {text!r}: {w.width()}x{w.height()} at {right}, needs {needs.width()}x"
                       f"{needs.height()}")
    return bad


# ---- what is in a row ------------------------------------------------------------------------------------------
def test_a_supply_is_one_card_with_a_row_for_each_output(panel):
    assert len(panel.w._cards) == 1
    rows = [panel.w.row_of(ch) for ch in OUTPUTS]
    assert len({id(row) for row in rows}) == 3 and all(panel.w._cards[0].isAncestorOf(row) for row in rows)
    for ch, row in zip(OUTPUTS, rows, strict=True):
        assert says(row).startswith(ch) and "UNKNOWN" in says(row)
    assert [buttons(row) for row in rows] == [["OFF", "ON", "Apply"], ["OFF", "ON", "Apply"], ["OFF", "ON"]]


def test_off_and_on_stand_side_by_side(panel):
    panel.w.resize(1240, 200)
    panel.w.show()
    off, on = panel.button("off"), panel.button("toggle")
    assert off.geometry().top() == on.geometry().top() and 0 <= on.geometry().left() - off.geometry().right() <= 1


def test_the_one_that_is_true_is_marked(panel, spd):
    assert marked(panel) == []                              # nobody has looked yet
    panel.read()
    assert marked(panel) == ["OFF"]
    panel.switch(True)
    assert marked(panel) == ["ON"] and marked(panel, "CH2") == ["OFF"]
    panel.click("off")
    assert marked(panel) == ["OFF"]


def test_a_click_alone_marks_nothing(qtbot):
    side = _Side("OFF", "off")
    qtbot.addWidget(side)
    qtbot.mouseClick(side, Qt.LeftButton)
    assert not side.isChecked()
    side.setChecked(True)
    qtbot.mouseClick(side, Qt.LeftButton)
    assert side.isChecked()


def test_off_is_marked_only_once_the_supply_has_said_so(panel, spd):
    panel.turn_on()
    pause = spd.hold("OUTPut CH1,OFF")
    panel.click("off", wait=False)
    assert pause.inside.wait(5)
    assert marked(panel) == ["ON"], "OFF was only asked for"
    pause.go.set()
    panel.settle()
    assert marked(panel) == ["OFF"]


def test_nothing_is_marked_once_the_connection_has_gone(panel, spd):
    panel.turn_on()
    spd.cut = True
    panel.read()
    assert "UNKNOWN" in panel.state() and marked(panel) == [] == marked(panel, "CH2")


def test_an_output_that_cannot_report_itself_is_never_marked_off(panel):
    panel.read()
    panel.click("off", "CH3")
    assert marked(panel, "CH3") == [], "OFF was sent: that is all anybody knows"


def test_the_readouts_and_the_boxes_are_in_the_row(panel, spd):
    panel.turn_on()
    row = panel.w.row_of("CH1")
    volts, amps, watts = (label.text() for label in panel.button("readout").labels)
    assert volts.endswith(" V") and amps.endswith("A") and watts.endswith("W")
    assert all(row.isAncestorOf(w) for w in (*panel.button("readout").labels, panel.box("v"), panel.box("i")))
    assert panel.box("v").accessibleName() == "CH1 voltage to set"
    assert panel.box("i").accessibleName() == "CH1 current to set"


def test_an_output_that_can_only_be_switched_says_so_and_has_no_readout(panel):
    row = panel.w.row_of("CH3")
    assert "cannot report itself" in says(row) and " V" not in says(row)
    assert not seen(row, QAbstractSpinBox)


def test_a_load_has_its_mode_and_its_level(load):
    row = load.w.row_of(LOAD_INPUT)
    assert says(row).startswith("Load") and buttons(row) == ["OFF", "ON", "Apply"]
    assert all(row.isAncestorOf(w) for w in (load.w._load_mode_combo, load.w._load_level_spin))
    load.read()
    assert load.state() == "OFF" and marked(load, LOAD_INPUT) == ["OFF"]


def test_row_of_an_output_it_does_not_have(panel):
    with pytest.raises(KeyError):
        panel.w.row_of("CH9")


# ---- the head --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("which", "safe"), [("panel", "All outputs OFF (Safe State)"),
                                             ("load", "Input OFF (Safe State)")])
def test_one_read_and_one_safe_state_in_the_head(request, which, safe):
    p = request.getfixturevalue(which)
    everything = buttons(p.w)
    assert everything.count("Read") == 1 and everything.count(safe) == 1
    in_rows = [text for ch in p.w._outputs for text in buttons(p.w.row_of(ch))]
    assert "Read" not in in_rows and safe not in in_rows


def test_read_looks_at_every_output(qtbot, panel, spd):
    panel.read()
    spd.cut = True
    panel.read()                                            # nothing is known any more
    assert [panel.button("readout", ch).text().count("–") for ch in ("CH1", "CH2")] == [3, 3]
    spd.did(volts=7.0, amps=0.2, on=True)
    qtbot.mouseClick(panel.w.read_button, Qt.LeftButton)
    panel.settle()
    assert [panel.state(ch) for ch in ("CH1", "CH2")] == ["ON", "OFF"]
    first, second = ([label.text() for label in panel.button("readout", ch).labels] for ch in ("CH1", "CH2"))
    assert first[0] == "7 V" and second == ["0 V", "0 A", "0 W"], (first, second)


def test_read_looks_at_a_load(qtbot, load):
    qtbot.mouseClick(load.w.read_button, Qt.LeftButton)
    load.settle()
    assert load.state() == "OFF" and "–" not in load.w._load_readout_label.text()


def test_after_a_safe_state_the_head_says_who_and_when(panel, spd):
    panel.turn_on()
    with spd.script(name="ripple_test.py") as script:
        script.safe_state()
    panel.read()
    text = panel.w._latch_label.text()
    assert "Safe State by ripple_test.py" in text and " at " in text and ":" in text.split(" at ")[1]
    assert panel.offers("rearm") and panel.w.rearm_button.text() == "Enable outputs again"
    first = panel.w.row_of("CH1").mapTo(panel.w, QPoint(0, 0)).y()
    assert panel.w.rearm_button.mapTo(panel.w, QPoint(0, 0)).y() < first or not panel.w.isVisible()


@pytest.mark.parametrize(("which", "ch"), [("panel", "CH1"), ("load", LOAD_INPUT)])
def test_until_then_neither_on_nor_apply_can_be_pressed(request, which, ch):
    p = request.getfixturevalue(which)
    p.read()

    def offered() -> dict[str, bool]:
        return {b.text(): b.isEnabled() for b in seen(p.w.row_of(ch), QPushButton)}
    assert offered() == {"OFF": True, "ON": True, "Apply": True}
    p.safe_state()
    assert offered() == {"OFF": True, "ON": False, "Apply": False}
    p.w.rearm_button.click()
    p.settle()
    assert offered() == {"OFF": True, "ON": True, "Apply": True}


def test_confirm_off_is_in_the_row_it_is_about(panel):
    panel.read()
    panel.switch(True, "CH3")
    panel.click("off", "CH3")
    assert "Confirm OFF" in buttons(panel.w.row_of("CH3"))
    assert not any("Confirm OFF" in buttons(panel.w.row_of(ch)) for ch in ("CH1", "CH2"))


# ---- at 1280 x 800 ---------------------------------------------------------------------------------------------
@pytest.fixture
def fonts(qapp):
    """The fonts of the desktop. The offscreen platform has none on Windows, and then takes a box for each letter."""
    folder = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
    files = ("segoeui.ttf", "segoeuib.ttf", "seguisb.ttf", "consola.ttf", "consolab.ttf") if os.name == "nt" else ()
    loaded = [QFontDatabase.addApplicationFont(str(folder / name)) for name in files]
    if not QFontDatabase.families():
        pytest.skip("no fonts here: nothing to measure")
    yield QFont("Segoe UI", 9) if loaded else QFont()
    for number in loaded:
        QFontDatabase.removeApplicationFont(number)


@pytest.fixture
def window(fonts, qtbot, make_window, bench):  # noqa: F811
    win = make_window(config(SUPPLY), config(LOAD, LOAD))
    win.setFont(fonts)
    win.resize(1280, 800)
    win.tabs.setCurrentWidget(win.supplies_page)
    panels = {ident: Panel(qtbot, inst, win.supplies_page.panels[ident]) for ident, inst in zip((SUPPLY, LOAD), bench,
                                                                                               strict=True)}
    for p in panels.values():
        p.w.stop_polling()                      # a reading of its own would change what is being measured here
        p.read()
    qtbot.wait(20)
    return win, panels


def x_of(panels: dict[str, Panel], widget: QWidget) -> int:
    return widget.mapTo(widget.window(), QPoint(0, 0)).x()


def test_a_supply_fits_at_1280_x_800(qtbot, window):
    win, panels = window
    card = panels[SUPPLY].w
    assert card.minimumSizeHint().width() <= 1240, card.minimumSizeHint()
    assert card.height() <= 200, card.height()
    assert not cut(card) and not cut(panels[LOAD].w)
    assert win.supplies_page._scroll.horizontalScrollBar().maximum() == 0


def test_the_longest_texts_fit_at_1280_x_800(qtbot, window):
    """Every row with its longest state, `Confirm OFF`, a reason, a Safe State and another program in control."""
    win, panels = window
    p = panels[SUPPLY]
    for ch in OUTPUTS:
        label = p.w._psu_controls[ch]["state"]
        label.setText("UNKNOWN (OFF sent: look at it)")
        p.w._psu_controls[ch]["confirm"].setVisible(True)
    for ch in ("CH1", "CH2"):
        p.w._psu_controls[ch]["readout"].show_values("-31.99 V", "-999.9 mA", "-102.4 W")
        p.box("v", ch).setValue(p.box("v", ch).maximum())
        p.box("i", ch).setValue(p.box("i", ch).maximum())
    qtbot.wait(20)
    assert not cut(p.w), cut(p.w)
    assert win.supplies_page._scroll.horizontalScrollBar().maximum() == 0


def test_volts_amps_and_watts_stand_in_the_same_columns_in_every_row(qtbot, window):
    _win, panels = window
    supply, load = panels[SUPPLY], panels[LOAD]

    def columns() -> list[list[int]]:
        readouts = [supply.button("readout"), supply.button("readout", "CH2"), load.w._load_readout_label]
        return [[x_of(panels, label) + label.width() for label in readout.labels] for readout in readouts]
    before = columns()
    assert before[0] == before[1] == before[2] and len(before[0]) == 3
    supply.turn_on()                            # other states, other figures, `SWITCHING ON…` on the way
    supply.w._psu_controls["CH2"]["state"].setText("UNKNOWN (OFF sent: look at it)")
    supply.button("confirm", "CH2").setVisible(True)
    qtbot.wait(20)
    assert columns() == before


@pytest.mark.parametrize("dark", [True, False])
def test_what_is_on_stands_out_from_what_is_off(window, dark):
    _win, panels = window
    p = panels[SUPPLY]
    p.w.apply_theme(dark)
    p.turn_on()
    on, off = p.button("toggle"), p.button("off", "CH2")
    assert on.isChecked() and off.isChecked()

    def colour(button) -> tuple[int, int, int]:
        return button.grab().toImage().pixelColor(4, button.height() // 2).getRgb()[:3]
    assert colour(on) != colour(off), "ON and OFF are marked in the same colour"
    assert colour(on) != colour(p.button("off")) and colour(off) != colour(p.button("toggle", "CH2"))
