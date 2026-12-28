"""The Supplies & Loads tab: every power supply and electronic load on one page."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect, QSize, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget  # noqa: E402

from metrideck.desk import supplies_page  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.meter_deck import MeterTileConfig  # noqa: E402
from metrideck.desk.supplies_page import SuppliesPage, is_supply  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402
from metrideck.service.theme import apply_dark  # noqa: E402

from .looks import buttons, press, seen  # noqa: E402
from .output_rig import LOAD, SCRIPT_PID, SUPPLY, Panel  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402

ADDRESS = "tcp://192.168.1.50:5025"


def config(ident: str = SUPPLY, model: str = SUPPLY, address: str | None = None) -> InstrumentConfig:
    if address is None:                 # one of its own for every name: the instrument list wants that
        address = ADDRESS if ident == SUPPLY else f"tcp://{ident}.bench:5025"
    return InstrumentConfig(ident, model, address=address)


@pytest.fixture
def bench(monkeypatch, spd, sdl):
    """One simulated supply and one load; every supply and load in the list is one of the two."""
    monkeypatch.setattr(REGISTRY, "open_driver", lambda model, *a, **k: {SUPPLY: spd, LOAD: sdl}[model].open())
    monkeypatch.setattr(supplies_page, "READ_EVERY_S", 0.25)        # once a second would make these tests slow
    return spd, sdl


@pytest.fixture
def make_page(qtbot, tmp_path, bench):
    def make(*items: InstrumentConfig) -> SuppliesPage:
        page = SuppliesPage(DeskConfig(path=tmp_path / "cfg.json"))
        qtbot.addWidget(page, before_close_func=lambda w: qtbot.waitUntil(w.shutdown, timeout=5000))
        page.resize(900, 500)
        page.show()
        page.set_instruments(list(items))
        return page
    return make


@pytest.fixture
def make_window(qtbot, tmp_path, bench):
    """`make_window(*configs)`: the desktop's window, with these in the instrument list."""
    def ends(win: MainWindow) -> None:
        win.supplies_page.set_instruments([])           # so that closing has nothing to ask about
        qtbot.waitUntil(win.supplies_page.shutdown, timeout=5000)

    def make(*items: InstrumentConfig) -> MainWindow:
        for item in items:
            registry.add_instrument(item.model, id=item.id, address=item.address)
        win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(win, before_close_func=ends)
        win.resize(1000, 600)
        win.show()
        return win
    yield make
    apply_dark(QApplication.instance())


def top(page: SuppliesPage, ident: str) -> int:
    """Where an instrument's card begins, in pixels below the upper edge of what can be seen of the page."""
    QApplication.processEvents()
    return page.panels[ident].mapTo(page, QPoint(0, 0)).y()


def in_sight(page: SuppliesPage, ident: str) -> bool:
    return page.isVisible() and 0 <= top(page, ident) < page.height() / 2


def said(win: MainWindow, text: str) -> int:
    return sum(text in message for _at, message in win.messages)


def readings(inst) -> int:
    """How often its first output was asked what it measures."""
    return sum(cmd in ("MEASure:VOLTage? CH1", ":MEASure:VOLTage:DC?") for cmd in list(inst.sent))


def is_read(qtbot, inst) -> bool:
    """It is read again and again."""
    before = readings(inst)
    try:
        qtbot.waitUntil(lambda: readings(inst) >= before + 2, timeout=2000)
    except Exception:  # noqa: BLE001 - pytest-qt's own timeout
        return False
    return True


# ---- what is on the page ---------------------------------------------------------------------------------
@pytest.mark.parametrize("model,yes", [(SUPPLY, True), (LOAD, True), ("owon-spe6103", True), ("fluke123", False),
                                       ("openlcr", False), ("owon-xdm1041", False), ("hantek", False),
                                       ("no-such-model", False)])
def test_what_counts_as_a_supply(model, yes):
    assert is_supply(model) is yes


def test_a_supply_and_a_load_are_here_in_the_lists_order_and_not_in_meters(make_window):
    win = make_window(config("load", LOAD), config("psu"))
    page = win.supplies_page
    assert list(page.panels) == ["load", "psu"]
    win.tabs.setCurrentWidget(page)
    assert top(page, "load") < top(page, "psu")
    assert win.meters_page.panels == {} and win.meters_page.ordered_ids() == []
    assert win.tabs.tabText(win.tabs.indexOf(page)) == "Supplies && Loads", "Qt shows && as one &"
    assert any(line.split(maxsplit=1) == ["Ctrl+3", "Supplies & Loads tab"] for line in win.shortcut_lines())


def test_a_supply_added_between_two_others_stands_between_them(make_page):
    page = make_page(config("a"), config("c"))
    kept = page.panels["c"]
    page.set_instruments([config("a"), config("b"), config("c")])
    assert top(page, "a") < top(page, "b") < top(page, "c")
    assert page.panels["c"] is kept, "what did not change keeps its card and its connection"


def test_a_multimeter_stays_in_meters(make_window):
    win = make_window(config("dmm", "siglent-sdm3045x"), config("psu"))
    assert list(win.meters_page.panels) == ["dmm"] and list(win.supplies_page.panels) == ["psu"]


def test_without_a_supply_the_page_says_so_and_offers_to_add_one(qtbot, make_window):
    win = make_window()
    page = win.supplies_page
    win.tabs.setCurrentWidget(page)
    assert page.empty.isVisible()
    assert [label.text() for label in page.empty.findChildren(QLabel)] == [
        "No power supply or electronic load yet."]
    assert page.add_button.text() == "+ Add instrument…"
    page.add_button.click()
    assert win.instruments_page.add_dialog is not None and win.instruments_page.add_dialog.isVisible()
    win.instruments_page.add_dialog.close()
    page.set_instruments([config()])
    assert not page.empty.isVisible() and page.panels[SUPPLY].isVisible()


def test_a_supply_that_only_the_service_names_is_here_too(qtbot, bench, make_window):
    spd, _sdl = bench
    win = make_window()
    everything = {"usb": "ok", "holder": None, "clients": [], "instruments": {SUPPLY: spd.published()}}
    win._on_service_status(everything)
    qtbot.waitUntil(lambda: SUPPLY in win.supplies_page.panels, timeout=3000)
    assert win.supplies_page.panels[SUPPLY].config.address == ADDRESS
    win._on_service_status({**everything, "instruments": {}})
    qtbot.waitUntil(lambda: not win.supplies_page.panels, timeout=3000)


def test_a_new_address_makes_a_new_card(qtbot, bench, make_page):
    page = make_page(config())
    page.on_tab_entered()
    old = page.panels[SUPPLY]
    page.set_instruments([config(address="tcp://192.168.1.99:5025")])
    assert page.panels[SUPPLY] is not old and page.panels[SUPPLY].config.address == "tcp://192.168.1.99:5025"
    assert is_read(qtbot, bench[0]), "the new one is read as well, the tab is open"


# ---- when it is read -------------------------------------------------------------------------------------
def test_the_readouts_refresh_while_the_tab_is_open(qtbot, bench, make_window):
    spd, sdl = bench
    win = make_window(config("psu"), config("load", LOAD))
    assert not is_read(qtbot, spd), "nothing is asked before the tab is opened"
    win.tabs.setCurrentWidget(win.supplies_page)
    assert is_read(qtbot, spd) and is_read(qtbot, sdl)
    win.tabs.setCurrentWidget(win.log_tab)
    qtbot.wait(100)
    assert not is_read(qtbot, spd)


def test_they_refresh_once_a_second():
    assert supplies_page.READ_EVERY_S == 1.0


def test_a_status_does_not_put_off_the_next_reading(qtbot, bench, make_page):
    """The service may publish something every few milliseconds: the page is read all the same."""
    spd, _sdl = bench
    page = make_page(config())
    page.on_tab_entered()
    before = readings(spd)
    for _ in range(20):
        page.set_status({"instruments": {SUPPLY: spd.published()}}, os.getpid())
        qtbot.wait(50)
    assert readings(spd) >= before + 2


def test_a_watched_supply_is_read_while_meters_is_shown(qtbot, bench, make_window):
    spd, _sdl = bench
    win = make_window(config("psu"))
    deck = win.meters_page.deck
    assert "psu" in {tile.instrument for tile in deck.tiles()}
    win.tabs.setCurrentWidget(win.meters_page)              # which starts Live
    assert is_read(qtbot, spd)
    tile = next(w for t, w in zip(deck.tiles(), deck.tile_widgets()) if t.reading == "CH1.voltage")
    qtbot.waitUntil(lambda: tile.snapshot_live_state()["last_value"] is not None, timeout=3000)
    assert tile.snapshot_live_state()["last_unit"] == "V"
    win.meters_page.pause_live_all()
    qtbot.wait(100)
    assert not is_read(qtbot, spd), "Live is off"
    win.meters_page.start_live_all()
    assert is_read(qtbot, spd)
    for watched in list(deck.tiles()):
        deck.remove_tile(watched)
    qtbot.wait(100)
    assert not is_read(qtbot, spd), "no tile shows it any more"
    deck.add_tile(MeterTileConfig("psu", "CH1.voltage"))
    assert is_read(qtbot, spd)
    win.tabs.setCurrentWidget(win.log_tab)
    qtbot.wait(100)
    assert not is_read(qtbot, spd), "Meters is not shown any more"


# ---- getting there ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("way", ["tile", "chip", "row"])
def test_a_click_on_a_supply_opens_the_tab_at_its_card(qtbot, make_window, way):
    win = make_window(*(config(ident) for ident in ("one", "two", "three", "four")))
    page = win.supplies_page
    if way == "tile":
        win.tabs.setCurrentWidget(win.meters_page)
        deck = win.meters_page.deck
        tile = next(w for t, w in zip(deck.tiles(), deck.tile_widgets()) if t.instrument == "three")
        qtbot.mouseClick(tile, Qt.LeftButton, pos=QPoint(5, tile.height() // 2))
    elif way == "chip":
        chips = win.instruments_page.instrument_list
        chip = chips.item(chips.ids().index("three"))
        assert "(Supplies & Loads tab)" in chip.toolTip()
        chips.setCurrentRow(chips.ids().index("three"))
    else:
        win.instruments_page.bench_page.lanes["three"].selected.emit("three")
    assert win.tabs.currentWidget() is page
    qtbot.waitUntil(lambda: in_sight(page, "three"), timeout=2000)
    win.show_instrument("one")
    qtbot.waitUntil(lambda: in_sight(page, "one"), timeout=2000)


def test_all_instruments_has_a_row_for_it(qtbot, bench, make_window):
    spd, _sdl = bench
    win = make_window(config("psu"))
    person = Panel(qtbot, spd, win.supplies_page.panels["psu"])
    person.turn_on()
    bench_page = win.instruments_page.bench_page
    bench_page.refresh()
    lane = bench_page.lanes["psu"]
    assert any("CH1: ON" in label.text() for label in lane.findChildren(QLabel))
    assert "Supplies & Loads tab" in lane.plot.empty_label.text()
    person.switch(False)


def test_the_status_bar_speaks_of_the_supply_that_is_shown(bench, make_window):
    spd, _sdl = bench
    win = make_window(config())
    spd.script("ripple_test.py").set_output("CH2", True)
    win._on_service_status({"instruments": {SUPPLY: spd.published()}})
    win.show_instrument(SUPPLY)
    assert win.desk_status.text() == f"Controlled by ripple_test.py (PID {SCRIPT_PID})"
    assert win.desk_status.color() == "amber"


def test_a_click_in_the_strip_changes_what_the_status_bar_speaks_of(make_window):
    win = make_window(config("psu"), config("load", LOAD))
    win.show_instrument("psu")
    win._on_service_status({"instruments": {"psu": {"state": "free", "outputs": {}},
                                            "load": {"state": "error", "error": "no answer"}}})
    assert win.desk_status.text() == "Free"
    press(win.supplies_page.strip, f"Siglent SDL1020X-E (Load) · {config('load', LOAD).address}")
    assert win.desk_status.text() == "no answer"


# ---- when something is wrong -----------------------------------------------------------------------------
def test_removing_a_supply_that_is_on_says_so(qtbot, bench, make_window):
    spd, _sdl = bench
    win = make_window(config("psu"))
    Panel(qtbot, spd, win.supplies_page.panels["psu"]).turn_on()
    registry.remove_instrument("psu")
    win.meters_page.reload()
    assert win.supplies_page.panels == {}
    assert said(win, "CH1 is ON. MetriDeck no longer controls it.") == 1


def test_a_supply_that_does_not_answer_keeps_its_card_and_says_why(qtbot, bench, make_page):
    spd, _sdl = bench
    page = make_page(config())
    heard = []
    page.message.connect(heard.append)
    person = Panel(qtbot, spd, page.panels[SUPPLY])
    spd.cannot_open = DsoError("no answer from 192.168.1.50")
    page.on_tab_entered()
    card = page.panels[SUPPLY]
    qtbot.waitUntil(lambda: any("no answer from 192.168.1.50" in label.text() and label.isVisible()
                                for label in card.findChildren(QLabel)), timeout=3000)
    assert person.state() == "UNKNOWN" and page.panels[SUPPLY] is card
    opened = spd.opened
    qtbot.waitUntil(lambda: spd.opened >= opened + 3, timeout=5000)
    assert sum("no answer" in message for message in heard) == 1, "said once, not once a second"
    spd.cannot_open = None
    qtbot.waitUntil(lambda: person.state() == "OFF", timeout=3000)
    assert not any("no answer" in label.text() and label.isVisible() for label in card.findChildren(QLabel))
    spd.cannot_open = DsoError("no answer from 192.168.1.50")
    spd.cut = True
    qtbot.waitUntil(lambda: sum("no answer" in message for message in heard) == 2, timeout=5000)


# ---- the rest of the window ------------------------------------------------------------------------------
def test_the_theme_reaches_the_cards(make_window):
    win = make_window(config("psu"))
    win.set_theme("light")
    late = config("late")
    win.supplies_page.set_instruments([config("psu"), late])
    assert win.supplies_page.strip.styleSheet() == win.instruments_page.instrument_list.styleSheet()
    for ident in ("psu", "late"):
        card = win.supplies_page.panels[ident].card
        assert card.grab().toImage().pixelColor(card.width() - 6, card.height() // 2).name() == "#ffffff"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_the_page_has_the_colour_of_the_other_tabs(make_window, theme):
    win = make_window(config(SUPPLY))
    win.set_theme(theme)

    def colour(page: QWidget, at: QPoint) -> str:
        win.tabs.setCurrentWidget(page)
        QApplication.processEvents()
        return win.grab(QRect(page.mapTo(win, at), QSize(1, 1))).toImage().pixelColor(0, 0).name()
    page, card = win.supplies_page, win.supplies_page.panels[SUPPLY]
    win.tabs.setCurrentWidget(page)
    QApplication.processEvents()
    below, beside = card.mapTo(page, QPoint(40, card.height() + 8)), card.mapTo(page, QPoint(-4, 40))
    assert below.y() < page.height() - 20
    log = win.log_tab
    assert {colour(page, below), colour(page, beside)} == {colour(log, QPoint(3, log.height() - 3))}


# ---- the strip of instruments ----------------------------------------------------------------------------
def test_the_strip_has_a_chip_for_each_that_leads_to_its_card(qtbot, make_window):
    win = make_window(*[config(f"psu{n}") for n in range(6)])
    page = win.supplies_page
    win.tabs.setCurrentWidget(page)
    assert buttons(page.strip) == [*(f"Siglent SPD3303X-E (PSU) · tcp://psu{n}.bench:5025" for n in range(6)), "+ Add instrument…"]
    assert not in_sight(page, "psu4") and page.current() == "psu0"
    chips = [b for b in page.strip.findChildren(QPushButton) if b.isCheckable()]
    assert [b.isChecked() for b in chips] == [True, *[False] * 5]
    chips[4].click()
    qtbot.waitUntil(lambda: in_sight(page, "psu4"), timeout=2000)
    assert page.current() == "psu4" and [b.isChecked() for b in chips].index(True) == 4


def test_its_dots_say_the_same_as_those_in_waveforms(make_window):
    win = make_window(config("psu"), config("load", LOAD))
    win.tabs.setCurrentWidget(win.supplies_page)
    script = {"controller": "s-1", "controller_name": "ripple_test.py", "controller_pid": 4120}
    status = {"instruments": {"psu": {"state": "free", "outputs": script}, "load": {"state": "error", "error": "no answer"}}}
    win.supplies_page.set_status(status, 1)
    win.supplies_page.set_instruments([config("psu"), config("load", LOAD), config("late")])
    QApplication.processEvents()                            # (the chips from before are gone then)
    psu, load, late = (b for b in seen(win.supplies_page.strip, QPushButton) if b.isCheckable())
    assert "Controlled by ripple_test.py (PID 4120)" in psu.toolTip() and "no answer" in load.toolTip()
    assert "not available" in late.toolTip().lower()
    assert len({b.icon().pixmap(14, 14).toImage().pixelColor(7, 7).name() for b in (psu, load)}) == 2
    win.supplies_page.set_status({"instruments": {"psu": {"state": "free", "outputs": {}}}}, 1)
    assert psu.toolTip().endswith(": Free")


def test_the_strip_adds_an_instrument_too_and_is_not_there_without_one(make_window):
    win = make_window(config("psu"))
    page = win.supplies_page
    win.tabs.setCurrentWidget(page)
    assert page.strip.isVisible()
    press(page.strip, "+ Add instrument…")
    assert win.instruments_page.add_dialog is not None and win.instruments_page.add_dialog.isVisible()
    win.instruments_page.add_dialog.close()
    page.set_instruments([])
    assert not page.strip.isVisible() and page.empty.isVisible()


# ---- the theme -------------------------------------------------------------------------------------------