"""The strip of instruments at the top of a tab."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from metrideck.desk import colours  # noqa: E402
from metrideck.desk.strip import Strip  # noqa: E402

from .looks import buttons, press, seen  # noqa: E402

ITEMS = {"psu": ("Siglent SPD3303X-E (PSU)", "COM7"), "load": ("Siglent SDL1020X-E (Load)", "COM8")}
TEXTS = {"psu": "Siglent SPD3303X-E (PSU) · COM7", "load": "Siglent SDL1020X-E (Load) · COM8"}


@pytest.fixture
def strip(qtbot):
    s = Strip("+ Add instrument…")
    qtbot.addWidget(s)
    s.set_items(ITEMS)
    s.resize(1000, 42)
    s.show()
    return s


def chip(strip: Strip, ident: str) -> QPushButton:
    return next(b for b in seen(strip, QPushButton) if b.text() == TEXTS[ident])


def dot(strip: Strip, ident: str) -> str:
    return chip(strip, ident).icon().pixmap(14, 14).toImage().pixelColor(7, 7).name()


def test_a_chip_for_each_in_their_order_and_one_to_add(strip):
    assert buttons(strip) == [*TEXTS.values(), "+ Add instrument…"]


def test_a_click_says_which_one_or_that_one_is_to_be_added(strip, qtbot):
    with qtbot.waitSignal(strip.selected) as came:
        press(strip, TEXTS["load"])
    assert came.args == ["load"]
    with qtbot.waitSignal(strip.add_requested):
        press(strip, "+ Add instrument…")


def test_only_the_one_that_is_selected_is_marked(strip):
    strip.select("load")
    assert [chip(strip, ident).isChecked() for ident in ITEMS] == [False, True]
    press(strip, TEXTS["psu"])                              # (the page decides, and says so)
    assert [chip(strip, ident).isChecked() for ident in ITEMS] == [False, True]
    strip.select(None)
    assert [chip(strip, ident).isChecked() for ident in ITEMS] == [False, False]


def test_the_dot_says_how_it_is_and_the_tooltip_in_words(strip):
    strip.show_state("psu", "amber", "Controlled by ripple_test.py (PID 4120)")
    assert dot(strip, "psu") == colours.trace("amber", True) and dot(strip, "load") == colours.trace("grey", True)
    assert chip(strip, "psu").toolTip() == f"{TEXTS['psu']}: Controlled by ripple_test.py (PID 4120)"


def test_what_is_known_stays_when_the_list_changes(strip):
    strip.select("load")
    strip.show_state("load", "red", "not connected")
    strip.set_items({"load": ITEMS["load"]})
    QApplication.processEvents()
    assert buttons(strip) == [TEXTS["load"], "+ Add instrument…"]
    assert chip(strip, "load").isChecked() and dot(strip, "load") == colours.trace("red", True)


def test_the_same_list_again_leaves_the_chips_alone(strip):
    """The keyboard's focus stays where it is."""
    before = chip(strip, "psu")
    strip.set_items(dict(ITEMS))
    assert strip.chip("psu") is before
    strip.set_items(dict(reversed(ITEMS.items())))
    QApplication.processEvents()
    assert buttons(strip)[:2] == [TEXTS["load"], TEXTS["psu"]]


def test_one_that_is_not_there_is_not_selected_and_has_no_state(strip):
    strip.select("late")
    strip.show_state("late", "green", "")
    strip.set_items({**ITEMS, "late": ("Late", "")})
    QApplication.processEvents()
    assert buttons(strip)[2] == "Late" and not any(b.isChecked() for b in seen(strip, QPushButton))
    assert [b.toolTip() for b in seen(strip, QPushButton)][2] == "Late"
    assert next(b for b in seen(strip, QPushButton) if b.text() == "Late").icon().pixmap(14, 14).toImage().pixelColor(
        7, 7).name() == colours.trace("grey", True)


def test_a_long_name_is_cut_off_and_the_address_stays(strip):
    name, address = "The fixture on the left-hand side of the second bench", "tcp://fixture-2.calibration.example.com:5025"
    strip.set_items({"long": (name, "COM7"), "far": ("Relays", address)})
    strip.show_state("long", "green", "connected")
    QApplication.processEvents()
    long, far, _add = seen(strip, QPushButton)
    assert long.text() == "The fixture on the left-hand si… · COM7" and long.toolTip() == f"{name} · COM7: connected"
    assert far.text() == "Relays · tcp://fixture-2.calibration.examp…" and far.toolTip() == f"Relays · {address}"
    assert strip.chip("far") is far


def test_one_that_was_away_begins_anew(strip):
    strip.select("psu")
    strip.show_state("psu", "red", "not connected")
    strip.set_items({"load": ITEMS["load"]})
    strip.set_items(ITEMS)
    QApplication.processEvents()
    assert not chip(strip, "psu").isChecked() and dot(strip, "psu") == colours.trace("grey", True)


@pytest.mark.parametrize("dark", [True, False])
def test_it_looks_like_the_one_in_waveforms(strip, qtbot, dark):
    from metrideck.desk.instruments_page import InstrumentList
    from metrideck.instruments.registry import InstrumentConfig

    other = InstrumentList()
    qtbot.addWidget(other)
    other.set_instruments([InstrumentConfig("psu", "siglent-spd3303x", "COM7")])
    for s in (strip, other):
        s.apply_theme(dark)
    strip.select("psu")
    assert strip.styleSheet() == other.styleSheet()
    hantek, plain, add = (other._entries[row][2] for row in (1, 2, 3))
    assert [b.styleSheet() for b in (chip(strip, "psu"), chip(strip, "load"))] == [hantek.styleSheet(), plain.styleSheet()]
    assert seen(strip, QPushButton)[-1].styleSheet() == add.styleSheet()
