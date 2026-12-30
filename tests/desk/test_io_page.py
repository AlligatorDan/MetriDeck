"""The I/O tab: every I/O board, one at a time. Against a real service with simulated boards."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, QPoint, QRect, QSize, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from metrideck.auxio.profile import load_io_profile  # noqa: E402
from metrideck.auxio.sim import SimBoard  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.io_page import IoPage, is_board  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig, load_instruments  # noqa: E402
from metrideck.service import launch  # noqa: E402
from metrideck.service.theme import apply_dark  # noqa: E402

from auxio.rig import MODBUS, RealClock, profile  # noqa: E402
from outputs.rig import Pause  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)

from .looks import buttons, closes, press, says  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_io_worker import holds_up, ports, sessions  # noqa: E402
from .test_window import StubWorker  # noqa: E402

LONG = "The fixture on the left-hand side of the second bench in the calibration room"


def status_of(rig) -> dict:
    return launch.fetch_status(rig.endpoint, 5.0, protocol=2)


def tell(page: IoPage, rig) -> None:
    """What the window does whenever the service has published something."""
    status = status_of(rig)
    page.programs.set_status(status, os.getpid())
    page.set_status(status, os.getpid())


def chips(page: IoPage) -> list[str]:
    QApplication.processEvents()                # (the chips from before are gone then, and the new ones in sight)
    return buttons(page.strip)


def dot_of(page: IoPage, ident: str) -> str:
    """The colour of its dot in the strip."""
    chip = page.strip.chip(ident)
    return chip.icon().pixmap(14, 14).toImage().pixelColor(7, 7).name()


class Says(QObject):
    """A worker that reaches nothing: the test says what comes from the board."""

    described, seen, failed, done, control = Signal(object), Signal(object), Signal(str), Signal(object), Signal(bool)
    file_changed, file_gone = Signal(bool), Signal(bool)

    def __init__(self, _config) -> None:
        super().__init__()

    def watch(self, _on: bool) -> None: pass

    def shutdown(self, _timeout_s: float = 2.0) -> bool: return True


@pytest.fixture
def two(io):  # noqa: F811
    """The rig with a second board, "relays", which talks Modbus."""
    io.add_file("relays", MODBUS)
    io.register("relays", "relay-module", "COM8")
    return io


@pytest.fixture
def make_page(qtbot, tmp_path):
    made = []

    def ends(page: IoPage) -> None:
        for rig, _page in made:
            rig.board.silent, rig.board.before = False, None
        page.programs.shutdown()                    # (its popups have no window to go with)
        qtbot.waitUntil(page.shutdown, timeout=20000)

    def make(rig, *, entered: bool = True, **kw) -> IoPage:
        page = IoPage(DeskConfig(path=tmp_path / "cfg.json"), **kw)
        made.append((rig, page))
        qtbot.addWidget(page, before_close_func=ends)
        page.resize(1000, 600)
        page.show()
        page.set_instruments(load_instruments())
        if entered:
            page.on_tab_entered()
        return page
    return make


@pytest.fixture
def connected(qtbot):
    """`connected(page)`: the chosen board is, and its panel shows it."""
    def wait(page: IoPage, ident: str = "fixture"):
        panel = page.panels[ident]
        qtbot.waitUntil(lambda: page.current() == ident and panel.state() == ("green", "connected") and
                        "UNKNOWN" not in [row.reading.text() for row in panel.outputs.values()], timeout=5000)
        return panel
    return wait


@pytest.fixture
def page(make_page, io, connected):  # noqa: F811
    """The tab is open, and its board connected."""
    made = make_page(io)
    connected(made)
    return made


@pytest.fixture
def make_window(qtbot, tmp_path):
    def ends(win: MainWindow) -> None:
        win.busy.shutdown()
        qtbot.waitUntil(win.io_page.shutdown, timeout=20000)

    def make() -> MainWindow:
        win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(win, before_close_func=ends)
        win.resize(1100, 640)
        win.show()
        return win
    yield make
    apply_dark(QApplication.instance())


# ---- what is on the page -----------------------------------------------------------------------------------------
def test_what_counts_as_a_board(two):
    assert [is_board(m) for m in ("bench-fixture", "relay-module")] == [True, True]
    assert not any(map(is_board, ("siglent-spd3303x", "fluke123", "hantek", "no-such-model", None)))


def test_one_board_at_a_time_and_a_chip_for_each(make_page, two):
    page = make_page(two, entered=False)
    assert list(page.panels) == ["fixture", "relays"] and page.current() == "fixture"
    assert chips(page) == ["Bench fixture (Mega) · COM7", "Relay and probe module · COM8", "+ Add board…", "Open a port…"]
    assert [p.isVisible() for p in page.panels.values()] == [True, False]
    page.strip.chip("relays").click()
    assert [p.isVisible() for p in page.panels.values()] == [False, True] and page.current() == "relays"
    assert [page.strip.chip(ident).isChecked() for ident in page.panels] == [False, True]


def test_no_board_yet(qtbot, make_page, io):  # noqa: F811
    page = make_page(io, entered=False)
    page.set_instruments([])
    assert says(page) == "No I/O board yet." and page.current() is None
    assert buttons(page) == ["+ Add board…", "Open a port…"]
    with qtbot.waitSignal(page.add_requested, timeout=1000):
        press(page, "+ Add board…")
    page.set_instruments(load_instruments())
    assert page.panels["fixture"].isVisible() and not page.empty.isVisible()


def test_a_long_name_is_cut_off_and_its_tooltip_says_all_of_it(make_page, make_io):  # noqa: F811
    page = make_page(make_io(display_name=LONG), entered=False)
    chip = page.strip.chip("fixture")
    assert chip.text().startswith("The fixture on the left") and chip.text().endswith("… · COM7") and len(chip.text()) < 50
    assert f"{LONG} · COM7" in chip.toolTip()


# ---- when it is connected ----------------------------------------------------------------------------------------
def test_a_board_is_connected_while_the_tab_is_open(make_page, connected, io, qtbot):  # noqa: F811
    page = make_page(io, entered=False)
    time.sleep(0.4)
    assert sessions(io) == 0 and page.panels["fixture"].state() == ("grey", "not connected")
    page.on_tab_entered()
    assert page.panels["fixture"].state() == ("grey", "connecting…")
    panel = connected(page)
    assert panel.outputs["fan"].reading.text() == "100 %" and panel.inputs["lid"].reading.text() == "closed"
    page.on_tab_left()
    wait_until(lambda: sessions(io) == 0, timeout=3)
    qtbot.wait(300)
    assert panel.outputs["fan"].reading.text() != "100 %", "what was seen last is not what is so"


def test_only_the_chosen_board_is_asked(make_page, connected, two):
    page = make_page(two)
    connected(page)
    assert two.boards["relays"].received == []
    page.select("relays")
    connected(page, "relays")
    wait_until(lambda: sessions(two) == 0, timeout=3)
    page.select("no-such-board")
    assert page.current() == "relays"


def test_the_dot_and_the_words_follow_the_board(page, io, as_process, qtbot):  # noqa: F811
    seen_ = {dot_of(page, "fixture")}
    assert "connected" in page.strip.chip("fixture").toolTip()
    with as_process(OTHER_PID):
        script = io.client("ripple_test.py")
        script.set("dut_power", "on")
        qtbot.waitUntil(lambda: "controlled by ripple_test.py" in page.strip.chip("fixture").toolTip(), timeout=3000)
        script.safe_state()
    qtbot.waitUntil(lambda: page.panels["fixture"].state()[0] == "amber", timeout=3000)
    assert "locked by the Safe State of ripple_test.py" in page.strip.chip("fixture").toolTip()
    seen_.add(dot_of(page, "fixture"))
    page.on_tab_left()
    page.set_status({"unusable": {"fixture": "outputs.fan: no such key"}}, os.getpid())
    assert "its description file cannot be used: outputs.fan: no such key" in page.strip.chip("fixture").toolTip()
    seen_.add(dot_of(page, "fixture"))
    page.set_status(None, os.getpid())
    assert page.panels["fixture"].state() == ("grey", "not connected")
    seen_.add(dot_of(page, "fixture"))
    assert len(seen_) == 4


def test_beside_another_tab_the_service_says_how_it_is(make_page, io, as_process):  # noqa: F811
    page = make_page(io, entered=False)
    with as_process(OTHER_PID):
        io.client("ripple_test.py").set("dut_power", "on")
    tell(page, io)
    assert page.panels["fixture"].state() == ("green", "connected, controlled by ripple_test.py")


def test_the_page_says_when_the_state_of_the_chosen_board_is_another_one(qtbot, make_page, connected, two):
    page = make_page(two, entered=False)
    heard = []
    page.state_changed.connect(lambda: heard.append((page.current(), page.state())))
    page.select("relays")
    assert heard == [("relays", ("grey", "not connected"))]
    page.on_tab_entered()
    connected(page, "relays")
    assert heard[-1] == ("relays", ("green", "connected"))
    page.set_instruments([])
    assert page.state() is None and heard[-1] == (None, None)
    assert all(a != b for a, b in zip(heard, heard[1:])), "and only then"


def test_a_board_that_comes_late_is_shown_as_the_service_says(make_page, io, as_process):  # noqa: F811
    page = make_page(io, entered=False)
    page.set_instruments([])
    with as_process(OTHER_PID):
        io.client("ripple_test.py").set("dut_power", "on")
    tell(page, io)
    page.set_instruments(load_instruments())
    assert page.state() == ("green", "connected, controlled by ripple_test.py")


def test_what_the_worker_says_reaches_the_panel_and_the_strip(make_page, io):  # noqa: F811
    page = make_page(io, make_worker=Says)
    panel = page.panels["fixture"]
    panel.worker.failed.emit("no such port: COM7")
    assert "no such port: COM7" in panel.reason.text() and page.state() == ("red", "not connected")
    panel.worker.described.emit(profile(display_name="Bench fixture 2"))
    assert panel.title == "Bench fixture 2" and chips(page)[0] == "Bench fixture 2 · COM7"
    assert "not connected" in page.strip.chip("fixture").toolTip() and page.strip.chip("fixture").isChecked()


def test_what_goes_wrong_while_the_tab_is_not_in_sight_is_a_message(page, io, qtbot):  # noqa: F811
    io.client("safe").safe_state()
    page.on_tab_left()
    page.hide()
    with qtbot.waitSignal(page.message, timeout=5000) as said:
        page.enable("fixture", io.io.view().stop_revision - 1)
    assert "fixture: " in said.args[0] and "another Safe State" in said.args[0]


# ---- what somebody does ------------------------------------------------------------------------------------------
def test_what_is_on_stays_on_while_another_tab_is_open(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    press(panel.outputs["dut_power"], "on")
    qtbot.waitUntil(lambda: panel.outputs["dut_power"].reading.text() == "on", timeout=3000)
    page.on_tab_left()
    time.sleep(1.5)
    assert io.board.outputs["dut_power"] == "on" and io.io.view().controller_name == "MetriDeck"
    page.on_tab_entered()
    qtbot.waitUntil(lambda: panel.outputs["dut_power"].reading.text() == "on", timeout=3000)
    press(panel, "All safe")
    qtbot.waitUntil(lambda: panel.outputs["dut_power"].reading.text() == "off", timeout=3000)
    wait_until(lambda: io.io.view().controller is None, timeout=5)


def test_a_change_while_a_script_has_it_opens_the_popup(page, io, as_process, qtbot):  # noqa: F811
    with as_process(OTHER_PID):
        io.client("ripple_test.py").set("fan", 40)
    tell(page, io)
    with qtbot.waitSignal(page.busy, timeout=3000) as asked:
        press(page.panels["fixture"].outputs["dut_power"], "on")
    assert asked.args == ["fixture", "dut_power"]
    popup = page.programs.popup_of("fixture")
    assert popup.isVisible() and "ripple_test.py is using fixture" in says(popup)
    press(popup, "Wait until it is done")
    assert "Waiting for ripple_test.py" in says(page.panels["fixture"].note)
    press(page.panels["fixture"].note, "Do not wait")
    assert not page.panels["fixture"].note.isVisible() and io.board.outputs["dut_power"] == "off"


def test_the_script_can_be_stopped_from_the_note_and_the_page_says_so(page, io, as_process, qtbot):  # noqa: F811
    with as_process(OTHER_PID):
        io.client("ripple_test.py").set("fan", 40)
    tell(page, io)
    press(page.panels["fixture"].outputs["dut_power"], "on")
    qtbot.waitUntil(lambda: page.programs.popup_of("fixture") is not None, timeout=3000)
    press(page.programs.popup_of("fixture"), "Wait until it is done")
    press(page.panels["fixture"].note, "Stop the script")
    qtbot.waitUntil(lambda: io.board.outputs["fan"] == 100.0, timeout=5000)
    qtbot.waitUntil(lambda: "is stopped" in says(page.programs.popup_of("fixture")), timeout=5000)
    tell(page, io)
    assert "ripple_test.py is stopped" in says(page) and "Allow again" in buttons(page)


def test_after_disconnect_it_stays_so_until_connect(page, io, connected, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    press(panel, "Disconnect")
    wait_until(lambda: ports(io) == 0, timeout=3)
    qtbot.waitUntil(lambda: "Connect" in buttons(panel), timeout=2000)
    page.on_tab_left()
    page.on_tab_entered()
    qtbot.wait(700)
    assert ports(io) == 0 and panel.state()[0] == "grey" and "Connect" in buttons(panel)
    press(panel, "Connect")
    connected(page)


def test_disconnect_does_nothing_while_something_is_on(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    press(panel.outputs["dut_power"], "on")
    qtbot.waitUntil(lambda: panel.outputs["dut_power"].reading.text() == "on", timeout=3000)
    press(panel, "Disconnect")
    qtbot.waitUntil(lambda: "dut_power" in panel.reason.text(), timeout=3000)
    assert ports(io) == 1 and "Disconnect" in buttons(panel) and io.board.outputs["dut_power"] == "on"


def test_after_a_safe_state_it_is_enabled_here_or_in_the_result_window(page, io, connected, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    for again in (lambda: press(panel, "Enable again"),
                  lambda: page.enable("fixture", io.io.view().stop_revision)):
        other = io.client("safe")
        other.safe_state()
        other.close()
        qtbot.waitUntil(lambda: "Enable again" in buttons(panel), timeout=3000)
        assert panel.state()[1].startswith("locked by the Safe State of safe at ")
        again()
        connected(page)
    page.enable("no-such-board", 1)


def test_all_errors(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    io.board.refuses["FAN 40"] = "out of range"
    row = panel.outputs["fan"]
    row.field.setText("40")
    press(row, "Set")
    qtbot.waitUntil(lambda: "out of range" in panel.last_error.full and "out of range" in says(row), timeout=3000)
    press(panel, "All errors…")
    qtbot.waitUntil(lambda: panel.errors_window is not None and panel.errors_window.isVisible(), timeout=3000)
    panel.errors_window.close()


# ---- the list changes --------------------------------------------------------------------------------------------
def test_a_board_that_stays_keeps_its_panel_and_what_was_typed(page, two, connected):
    panel = page.panels["fixture"]
    panel.outputs["fan"].field.setText("45")
    page.set_instruments(load_instruments())
    assert list(page.panels) == ["fixture", "relays"] and page.panels["fixture"] is panel
    assert panel.outputs["fan"].field.text() == "45" and page.state() == ("green", "connected")


def test_they_stand_in_the_order_of_the_list(make_page, two):
    page = make_page(two, entered=False)
    page.set_instruments(load_instruments()[::-1])
    assert list(page.panels) == ["relays", "fixture"] and chips(page)[0] == "Relay and probe module · COM8"


def test_one_with_another_address_gets_a_new_panel(page, io, connected):  # noqa: F811
    old = page.panels["fixture"]
    io.remove()
    io.register("fixture", "bench-fixture", "COM9")
    page.set_instruments(load_instruments())
    assert page.panels["fixture"] is not old and not old.isVisible() and old.worker.shutdown(3)
    assert chips(page)[0] == "Bench fixture (Mega) · COM9"
    connected(page)


def test_a_board_that_is_removed_goes_safe_and_another_one_is_shown(make_page, connected, two, qtbot):
    page = make_page(two)
    panel, board = connected(page), two.board
    press(panel.outputs["dut_power"], "on")
    qtbot.waitUntil(lambda: board.outputs["dut_power"] == "on", timeout=3000)
    two.remove("fixture")
    began = time.perf_counter()
    page.set_instruments(load_instruments())
    assert time.perf_counter() - began < 2, "the window waits for nothing"
    assert list(page.panels) == ["relays"] and not panel.isVisible()
    qtbot.waitUntil(lambda: board.outputs["dut_power"] == "off", timeout=5000)
    connected(page, "relays")


def test_a_removed_board_with_a_change_under_way_is_waited_for_at_the_end(page, io):  # noqa: F811
    pause = holds_up(io, "K1 1")
    page.panels["fixture"].worker.ask("dut_power", lambda board: board.set("dut_power", "on"))
    assert pause.inside.wait(5)
    began = time.perf_counter()
    page.set_instruments([])
    assert time.perf_counter() - began < 1.5                  # (`shutdown` waits 2 s)
    assert page.stop_workers() is False
    pause.go.set()
    wait_until(page.stop_workers, timeout=10)


# ---- it ends -----------------------------------------------------------------------------------------------------
def test_shutdown_ends_every_connection(page, io):  # noqa: F811
    press(page.panels["fixture"].outputs["dut_power"], "on")
    wait_until(lambda: io.board.outputs["dut_power"] == "on", timeout=3)
    assert page.shutdown()
    wait_until(lambda: sessions(io) == 0, timeout=3)
    assert page.shutdown()


def test_it_waits_two_seconds_for_all_of_them_together(make_page, two, connected):
    page = make_page(two)
    pauses = {ident: Pause() for ident in ("fixture", "relays")}
    for ident, pause in pauses.items():
        page.select(ident)
        connected(page, ident)
        two.boards[ident].before = lambda _n, _line, pause=pause: pause()
        page.panels[ident].worker.ask("dut_power", lambda board: board.set("dut_power", "on"))
        assert pause.inside.wait(5)
    began = time.perf_counter()
    assert page.stop_workers() is False
    assert 1.5 < time.perf_counter() - began < 3.0
    for ident, pause in pauses.items():
        two.boards[ident].before = None
        pause.go.set()
    wait_until(page.stop_workers, timeout=10)


def test_the_theme_reaches_a_board_that_comes_later_too(make_page, two):
    page = make_page(two, entered=False)
    page.apply_theme(False)
    styles = page.panels["fixture"].outputs["fan"].styleSheet()
    page.set_instruments([])
    page.set_instruments(load_instruments())
    assert page.panels["fixture"].outputs["fan"].styleSheet() == styles
    page.apply_theme(True)
    assert page.panels["fixture"].outputs["fan"].styleSheet() != styles


# ---- in the window -----------------------------------------------------------------------------------------------
def test_it_is_the_fourth_tab(make_window, io):  # noqa: F811
    win = make_window()
    assert win.tabs.tabText(3) == "I/O" and win.tabs.widget(3) is win.io_page
    assert any(line.split(maxsplit=1) == ["Ctrl+4", "I/O tab"] for line in win.shortcut_lines())
    assert list(win.io_page.panels) == ["fixture"]


def test_opening_the_tab_connects_and_leaving_it_lets_go(make_window, io, connected):  # noqa: F811
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    connected(win.io_page)
    win.tabs.setCurrentWidget(win.log_tab)
    wait_until(lambda: sessions(io) == 0, timeout=3)


def test_its_chip_in_waveforms_opens_the_tab_at_this_board(make_window, two, connected):
    win = make_window()
    chips = win.instruments_page.instrument_list
    row = chips.ids().index("relays")
    assert chips.labels()[row] == "Relay and probe module · COM8" and "(I/O tab)" in chips.item(row).toolTip()
    chips.setCurrentRow(row)
    assert win.tabs.currentWidget() is win.io_page
    connected(win.io_page, "relays")


def test_all_instruments_has_no_row_for_a_board(make_window, two):
    win = make_window()
    assert not {"fixture", "relays"} & set(win.instruments_page.bench_page.lanes)
    win.instruments_page.set_instruments(load_instruments())
    assert not {"fixture", "relays"} & set(win.instruments_page.bench_page.lanes)
    win._on_service_status(status_of(two))
    win.instruments_page.select("bench")
    assert "Relay and probe module" not in win.desk_status.text()


def test_the_status_bar_speaks_of_the_board_that_is_shown(make_window, two, connected, qtbot):
    win = make_window()
    win._on_service_status(status_of(two))
    win.show_instrument("fixture")
    assert win.desk_status.text().startswith("fixture: ")
    connected(win.io_page)
    assert (win.desk_status.text(), win.desk_status.color()) == ("fixture: connected", "green")
    win.io_page.strip.chip("relays").click()
    connected(win.io_page, "relays")
    assert win.desk_status.text() == "relays: connected"
    two.client("safe").safe_state()
    win.io_page.select("fixture")
    qtbot.waitUntil(lambda: win.desk_status.color() == "amber", timeout=3000)
    assert "locked by the Safe State of safe" in win.desk_status.text()
    assert not win.desk_status.ask_button.isVisible() and not win.desk_status.override_button.isVisible()


def test_what_the_service_publishes_reaches_the_tab(make_window, io, as_process):  # noqa: F811
    win = make_window()
    with as_process(OTHER_PID):
        io.client("ripple_test.py").set("dut_power", "on")
    win._on_service_status(status_of(io))
    assert win.io_page.panels["fixture"].state()[1] == "connected, controlled by ripple_test.py"


def test_a_board_that_is_added_comes_to_the_tab(make_window, io):  # noqa: F811
    win = make_window()
    io.add_file("relays", MODBUS)
    io.register("relays", "relay-module", "COM8")
    win.instruments_page._on_instruments_changed("")
    assert list(win.io_page.panels) == ["fixture", "relays"]
    registry.remove_instrument("fixture")
    win.instruments_page._on_instruments_changed("")
    assert list(win.io_page.panels) == ["relays"]


def test_without_a_board_the_tab_offers_to_add_one(make_window):
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    press(win.io_page, "+ Add board…")
    assert win.instruments_page.add_dialog is not None and win.instruments_page.add_dialog.isVisible()
    win.instruments_page.add_dialog.close()


def test_enable_again_in_the_result_window_reaches_the_board(make_window, io, connected):  # noqa: F811
    win = make_window()
    other = io.client("safe")
    other.safe_state()
    other.close()
    win.safe_state_window.enable.emit("fixture", io.io.view().stop_revision)
    wait_until(lambda: not io.io.view().latched, timeout=5)


def test_what_the_page_has_to_say_is_shown(make_window, io):  # noqa: F811
    win = make_window()
    win.io_page.message.emit("fixture: something")
    assert win.messages[-1][1] == "fixture: something"


def test_closing_the_window_ends_the_connections(make_window, io, connected, qtbot):  # noqa: F811
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    worker = connected(win.io_page).worker
    closes(qtbot, win)
    assert worker.shutdown(0)
    wait_until(lambda: sessions(io) == 0, timeout=3)


def test_the_window_waits_for_a_change_at_a_board_that_was_just_removed(make_window, io, connected, qtbot):  # noqa: F811
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    panel = connected(win.io_page)
    pause = holds_up(io, "FAN 40")
    panel.worker.ask("fan", lambda board: board.set("fan", 40))
    assert pause.inside.wait(5)
    win.io_page.set_instruments([])
    assert win.close() is False
    assert any("still answering" in text for _at, text in win.messages)
    pause.go.set()
    closes(qtbot, win)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_it_has_the_colours_of_the_other_tabs(make_window, io, theme):  # noqa: F811
    win = make_window()
    win.set_theme(theme)

    def colour(page: QWidget, at: QPoint) -> str:
        win.tabs.setCurrentWidget(page)
        QApplication.processEvents()
        return win.grab(QRect(page.mapTo(win, at), QSize(1, 1))).toImage().pixelColor(0, 0).name()
    log = win.log_tab
    assert colour(win.io_page, QPoint(3, win.io_page.height() - 3)) == colour(log, QPoint(3, log.height() - 3))
    assert win.io_page.strip.styleSheet() == win.supplies_page.strip.styleSheet()


# ---- description files ---------------------------------------------------------------------------------------------
def test_a_changed_file_is_used_after_a_click(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    io.edit("lid", "cover")
    qtbot.waitUntil(lambda: "Use the new file" in buttons(panel), timeout=2500)
    assert list(panel.inputs) == ["t_board", "lid"]
    press(panel, "Use the new file")
    qtbot.waitUntil(lambda: list(panel.inputs) == ["t_board", "cover"], timeout=4000)
    qtbot.waitUntil(lambda: "Use the new file" not in buttons(panel) and panel.state() == ("green", "connected"), timeout=4000)
    qtbot.waitUntil(lambda: panel.inputs["cover"].reading.text() == "closed", timeout=3000)
    assert page.panels["fixture"] is panel


def test_a_board_whose_file_has_a_mistake_is_not_simply_missing(make_window, io, qtbot, monkeypatch):  # noqa: F811
    io.add_file("relays", MODBUS.replace("safe: off", "safe: maybe"))
    io.configs.append(InstrumentConfig("relays", "relay-module", "COM8"))
    io.save()
    REGISTRY.reload()
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    assert list(win.io_page.panels) == ["fixture"]
    assert "relays cannot be used: " in says(win.io_page) and "maybe" in says(win.io_page)
    opened = []
    monkeypatch.setattr("metrideck.desk.io_panel.QDesktopServices.openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    press(win.io_page.left_out, "Edit file")
    assert [Path(f) for f in opened] == [io.folder / "relays.yaml"]
    press(win.io_page.left_out, "Look again")
    qtbot.waitUntil(lambda: "Look again" in buttons(win.io_page.left_out), timeout=5000)
    assert "relays cannot be used: " in says(win.io_page)

    io.add_file("relays", MODBUS)
    io.boards["relays"] = SimBoard(load_io_profile(io.folder / "relays.yaml"), clock=RealClock())
    press(win.io_page.left_out, "Look again")
    qtbot.waitUntil(lambda: list(win.io_page.panels) == ["fixture", "relays"], timeout=5000)
    assert not win.io_page.left_out.isVisible() and "relays" in status_of(io)["instruments"]
    win.io_page.select("relays")
    qtbot.waitUntil(lambda: win.io_page.panels["relays"].state() == ("green", "connected"), timeout=5000)


def test_a_board_whose_file_is_gone(make_window, io, qtbot):  # noqa: F811
    io.configs.append(InstrumentConfig("relays", "relay-module", "COM8"))
    io.save()
    win = make_window()
    assert "relays cannot be used: there is no description file for 'relay-module'" in says(win.io_page)
    assert buttons(win.io_page.left_out) == ["Look again"]
