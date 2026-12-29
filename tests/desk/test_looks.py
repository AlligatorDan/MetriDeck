"""The whole window at a size that small screens have: nothing is cut off, and Safe State is in sight wherever one is."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget  # noqa: E402

from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.window import TABS, MainWindow  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.service.theme import apply_dark  # noqa: E402

from service.conftest import board_text, make_io  # noqa: E402,F401  (fixtures)

from .looks import cut, fonts, in_strip, seen  # noqa: E402,F401
from .output_rig import LOAD, SUPPLY  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_supplies_page import bench  # noqa: E402,F401
from .test_window import StubWorker  # noqa: E402

LONG = "The fixture on the left-hand side of the second bench in the calibration room"
WIDTH, HEIGHT = 1280, 800


def _switch(n: int) -> dict:
    return {"send": f"R{n} {{value}}", "reply": "OK", "values": {"off": 0, "constant_current": 1, "sweep": 2}, "safe": "off"}


BOARDS = {
    "one board": {},
    "fifty channels": dict(
        inputs={f"input_{n}": {"unit": "V", "min": 0, "max": 10} for n in range(48)},
        reads=[{"send": "STATUS?", "reply": "K1={dut_power} FAN={fan}"},
               {"send": "INPUTS?", "reply": " ".join(f"I{n}={{input_{n}}}" for n in range(48))}]),
    "long names": dict(
        display_name=LONG, outputs={f"relay_for_the_supply_of_slot_{n:02d}": _switch(n) for n in range(4)}, inputs={},
        reads=[{"send": "RS?", "reply": " ".join(f"{{relay_for_the_supply_of_slot_{n:02d}}}" for n in range(4))}]),
}


@pytest.fixture
def make_window(qtbot, tmp_path, bench, fonts, qapp):  # noqa: F811
    """With one supply, one load and what the rig has as a board, in this theme."""
    def ends(win: MainWindow) -> None:
        win.supplies_page.set_instruments([])           # (so that closing has nothing to ask about)
        qtbot.waitUntil(lambda: win.supplies_page.shutdown() and win.io_page.shutdown(), timeout=20000)

    def make(theme: str) -> MainWindow:
        qapp.setFont(fonts)
        for n, model in enumerate((SUPPLY, LOAD)):
            registry.add_instrument(model, id=model, address=f"tcp://192.168.1.{50 + n}:5025")
        win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", theme=theme), StubWorker(), make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(win, before_close_func=ends)
        win.resize(WIDTH, HEIGHT)
        win.show()
        return win
    yield make
    apply_dark(QApplication.instance())


def scrolls_across(page: QWidget) -> list[str]:
    """Which parts of it can only be seen by scrolling to the right."""
    return [area.widget().objectName() or type(area.widget()).__name__ for area in seen(page, QScrollArea)
            if area.widget() is not None and area.horizontalScrollBar().maximum() > 0 and not in_strip(area)]


def stays_cut_off(qtbot, page: QWidget) -> list[str]:
    """What cannot be read once the page has settled. The values of a board arrive in steps, and a row that gets wider
    ("not confirmed") needs some rounds of events until its panel has made room."""
    for _ in range(100):
        if not (wrong := [*scrolls_across(page), *cut(page)]):
            break
        qtbot.wait(20)
    return wrong


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("board", BOARDS)
def test_nothing_is_cut_off_and_safe_state_is_in_sight_on_every_tab(qtbot, make_window, make_io, theme, board):  # noqa: F811
    make_io(**BOARDS[board])
    win = make_window(theme)
    assert (win.width(), win.height()) == (WIDTH, HEIGHT) and len(TABS) == win.tabs.count() == 8
    wrong = cut(win.tabs.cornerWidget())
    for at, name in enumerate(TABS):
        win.tabs.setCurrentIndex(at)
        page, button = win.tabs.currentWidget(), win.safe_state_button
        if page is win.io_page:
            qtbot.waitUntil(lambda: page.state() == ("green", "connected"), timeout=10000)
        QApplication.processEvents()
        left, right = (button.mapTo(win, QPoint(x, 0)).x() for x in (0, button.width()))
        assert button.isVisible() and 0 <= left < right <= win.width(), name
        wrong += [f"{name}: {what}" for what in stays_cut_off(qtbot, page)]
    assert not wrong, "\n".join(wrong)
