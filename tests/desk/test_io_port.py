"""A terminal for what has no working description file: "Open a port…", and "Terminal only" of a board of the list. In the
I/O tab, against a real service."""
from __future__ import annotations

import os
import threading
import time

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from metrideck.auxio.profile import io_profile_from_text  # noqa: E402
from metrideck.desk import colours  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.io_page import ADD_LABEL, OPEN_LABEL  # noqa: E402
from metrideck.desk.io_port import ONLY, OpenPortDialog, PortTerminal, PortWorker  # noqa: E402
from metrideck.desk.io_terminal import WARNING  # noqa: E402
from metrideck.desk.window import desk_stylesheet  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.errors import ExchangeFailed  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.service import bare_port  # noqa: E402
from metrideck.service.bare_port import PortSettings  # noqa: E402
from metrideck.service.bench import ask_the_service  # noqa: E402
from metrideck.service.theme import apply_dark, apply_light  # noqa: E402

from auxio.rig import MODBUS, TEXT, described  # noqa: E402
from service.conftest import board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)
from service.io_rig import TcpBoard  # noqa: E402
from service.test_bare_port import SAFE, Quiet, away, peer, serial_ports  # noqa: E402,F401  (fixtures)

from .looks import buttons, cut, fonts, press, says  # noqa: E402,F401  (fixture)
from .test_io_closing import BoardDesk, make_desk  # noqa: E402,F401  (fixture)
from .test_io_page import chips, connected, dot_of, make_page, page  # noqa: E402,F401  (fixtures)
from .test_output_closing import CANCEL, NO, YES  # noqa: E402

DEFAULTS = PortSettings("text", "")
BOARD = "Bench fixture (Mega) · COM7"           # its chip


@pytest.fixture(autouse=True)
def computer_ports(monkeypatch):
    """What this computer has. (None of them is opened: `serial_ports`.)"""
    found = ["COM7", "COM9", "com9", "COM4"]
    monkeypatch.setattr(registry, "_computer_ports", lambda: found)
    return found


def fill(window: OpenPortDialog, place: str, **settings) -> None:
    window.show_settings(PortSettings(**{"kind": "text", "endpoint": place, **settings}))


@pytest.fixture
def opens(qtbot):
    """`opens(page, peer, kind="modbus")`: as a person does, from the button in the strip."""
    def do(page, to: object, **settings) -> PortTerminal:  # noqa: F811
        address = getattr(to, "address", to)
        press(page.strip, OPEN_LABEL)
        fill(page.port_window, address, **settings)
        press(page.port_window, "Open")
        qtbot.waitUntil(lambda: page.port_window.isHidden(), timeout=5000)
        assert page.current() == f"Terminal {address}"
        return page.terminals[page.current()]
    return do


@pytest.fixture
def until(qtbot):
    return lambda done, timeout=5000: qtbot.waitUntil(done, timeout=timeout)


def sends(terminal: PortTerminal, line: str) -> None:
    terminal.terminal.field.setText(line)
    terminal.terminal.field.returnPressed.emit()


# ---- one that is open ----------------------------------------------------------------------------------------------------
def test_what_is_typed_goes_out_and_what_comes_is_shown(page, opens, peer, until):  # noqa: F811
    port = opens(page, peer)
    assert chips(page) == [BOARD, f"Terminal · {peer.address}", ADD_LABEL, OPEN_LABEL]
    assert page.state() == ("green", "open") and dot_of(page, page.current()) == colours.trace("green", True)
    assert ONLY == ("Terminal only: MetriDeck does not know what is switched on here, and makes nothing safe.")
    assert ONLY in says(port) and WARNING not in says(port)
    assert "Hide routine polling" not in [b.text() for b in (port.terminal.hide_routine,) if b.isVisibleTo(port)]
    sends(port, "HELLO")
    until(lambda: peer.received == b"HELLO\n")
    assert port.terminal.field.text() == ""
    peer.sends(b"OK\nbo\x00ot")
    until(lambda: "ot" in port.terminal.text())
    lines = [line[13:].split(maxsplit=2) for line in port.terminal.text().splitlines()]
    assert lines == [[">", "HELLO"], ["<", "OK"], ["<", "bo\\x00ot", "no line end"]]


def test_each_message_is_shown_once(page, opens, peer, until):  # noqa: F811
    port = opens(page, peer)
    for n in range(30):
        peer.sends(b"%d\n" % n)
        time.sleep(0.02)
        QApplication.processEvents()
    until(lambda: len(port.terminal.text().splitlines()) >= 30)
    assert [line.split()[-1] for line in port.terminal.text().splitlines()] == [str(n) for n in range(30)]


def test_what_comes_is_shown_soon(page, opens, peer, until):  # noqa: F811
    port = opens(page, peer)
    until(lambda: peer.connected == 1)
    time.sleep(0.3)
    peer.sends(b"OK\n")
    until(lambda: "OK" in port.terminal.text(), 1000)


def test_the_window_goes_on_while_the_port_is_busy(page, opens, monkeypatch, until):  # noqa: F811
    """What is typed waits for its turn, and nothing is lost."""
    go, written = threading.Event(), []

    class Slow(Quiet):
        def write(self, data: bytes) -> None:
            go.wait(10)
            written.append(data)
    monkeypatch.setattr(bare_port, "open_stream", lambda _profile, _endpoint: Slow())
    port, began = opens(page, "COM9"), time.perf_counter()
    for line in ("A", "B"):
        sends(port, line)
    assert time.perf_counter() - began < 1.0 and written == []
    go.set()
    until(lambda: written == [b"A\n", b"B\n"])


def test_what_was_still_waiting_when_it_broke_was_not_sent(page, opens, monkeypatch, until):  # noqa: F811
    go, written = threading.Event(), []

    class Breaks(Quiet):
        def write(self, data: bytes) -> None:
            written.append(data)
            go.wait(10)
            raise ExchangeFailed("COM9 has gone", kind="lost")
    monkeypatch.setattr(bare_port, "open_stream", lambda _profile, _endpoint: Breaks())
    port = opens(page, "COM9")
    for line in ("A", "B"):
        sends(port, line)
    go.set()
    until(lambda: port.why_closed == "COM9 has gone" and "B: not sent: COM9 has gone" in says(port))
    assert written == [b"A\n"] and port.terminal.field.text() == "A"


def test_registers(page, opens, until):  # noqa: F811
    board = TcpBoard(io_profile_from_text(yaml.safe_dump(described(MODBUS, connection="modbus-tcp")), source="module.yaml"))
    try:
        port = opens(page, board, kind="modbus")
        form = port.terminal.registers
        assert form.isVisibleTo(port) and not port.terminal.field.isVisibleTo(port) and ONLY in says(port)
        form.address.setText("4")
        form.value.setText("400")
        form.write_button.click()
        until(lambda: form.said.text().startswith("written at"))
        assert board.outputs["heater"] == 40.0
        form.read_button.click()
        until(lambda: form.table.rowCount() == 1)
        assert [form.table.item(0, n).text() for n in range(4)] == ["4", "40005", "0190", "400"]
        assert form.table.isColumnHidden(4)                             # ("In the file": there is none)
        form.device.setText("9")
        form.read_button.click()
        until(lambda: "no reply within" in form.said.text())
        # The register result and the transcript arrive on separate updates.
        until(lambda: "read register 4 of device 9" in port.terminal.text())
        assert page.state() == ("green", "open")
    finally:
        board.switch_off()


# ---- its end -------------------------------------------------------------------------------------------------------------
def test_close_frees_the_port_and_the_board_is_back(page, opens, peer, connected, until):  # noqa: F811
    port = opens(page, peer)
    assert not page.panels["fixture"].worker._watching                  # (only what is shown is looked at)
    press(port, "Close")
    until(lambda: peer.gone == 1)
    assert page.terminals == {} and chips(page) == [BOARD, ADD_LABEL, OPEN_LABEL]
    connected(page)


def test_one_that_breaks_says_why_and_can_be_opened_again(page, opens, peer, until):  # noqa: F811
    port = opens(page, peer)
    assert "Open again" not in buttons(port)
    peer.sends(b"HELLO\n")
    until(lambda: "HELLO" in port.terminal.text())
    peer.hangs_up()
    until(lambda: page.state() == ("red", "closed"))
    assert port.why_closed and port.why_closed in says(port) and port.why_closed in port.terminal.text()
    assert not port.terminal.send_button.isEnabled()
    sends(port, "K1 1")
    assert port.terminal.field.text() == "K1 1" and f"not sent: {port.why_closed}" in says(port)
    press(port, "Open again")
    until(lambda: page.state() == ("green", "open"))
    assert peer.connected == 2 and "Open again" not in buttons(port) and "HELLO" in port.terminal.text()
    assert "not sent" not in says(port)
    sends(port, "K1 1")
    until(lambda: peer.received == b"K1 1\n")
    assert port.why_closed == "" and "not sent" not in says(port)


def test_open_again_and_it_cannot_be(page, opens, peer, until):  # noqa: F811
    port = opens(page, peer)
    peer.close()
    until(lambda: page.state() == ("red", "closed"))
    press(port, "Open again")
    until(lambda: "could not connect" in says(port), 15000)
    assert page.state() == ("red", "closed") and "Open again" in buttons(port)


def test_the_same_port_from_the_button_takes_the_place_of_the_closed_one(page, opens, peer, until):  # noqa: F811
    old = opens(page, peer)
    peer.hangs_up()
    until(lambda: page.state() == ("red", "closed"))
    new = opens(page, peer)
    assert new is not old and list(page.terminals.values()) == [new] and len(chips(page)) == 4
    until(lambda: page.findChildren(PortTerminal) == [new])


# ---- without a board -----------------------------------------------------------------------------------------------------
def test_it_needs_no_board(make_page, io, opens, peer, until):  # noqa: F811
    io.remove()
    page = make_page(io)  # noqa: F811
    assert buttons(page.empty) == [ADD_LABEL, OPEN_LABEL] and page.current() is None and page.state() is None
    press(page.empty, OPEN_LABEL)
    fill(page.port_window, peer.address)
    press(page.port_window, "Open")
    until(lambda: page.state() == ("green", "open"))
    assert chips(page) == [f"Terminal · {peer.address}", ADD_LABEL, OPEN_LABEL] and not page.empty.isVisibleTo(page)
    press(next(iter(page.terminals.values())), "Close")
    assert page.empty.isVisibleTo(page) and page.current() is None


# ---- the window that asks for the port --------------------------------------------------------------------------------------
def test_it_offers_the_ports_that_no_instrument_has(page, computer_ports):  # noqa: F811
    press(page.strip, OPEN_LABEL)
    offered = page.port_window.place
    assert [offered.itemText(n) for n in range(offered.count())] == ["COM9", "COM4"]
    computer_ports.append("COM12")                                      # (one is plugged in)
    press(page.strip, OPEN_LABEL)
    offered = page.port_window.place
    assert [offered.itemText(n) for n in range(offered.count())] == ["COM9", "COM4", "COM12"]


def test_the_ports_cannot_be_listed(page, monkeypatch):  # noqa: F811
    def fails():
        raise OSError("no such device")
    monkeypatch.setattr(registry, "_computer_ports", fails)
    press(page.strip, OPEN_LABEL)
    assert page.port_window.place.count() == 0 and "type the port" in says(page.port_window)


def test_the_port_is_opened_as_was_chosen(page, opens, serial_ports, until):  # noqa: F811
    port = opens(page, "COM9", baudrate=115200, parity="even", stopbits=2, dtr=False, end_of_line="\r\n")
    [quiet] = serial_ports["COM9"]
    chosen = quiet.profile.settings
    assert (chosen.baudrate, chosen.parity, chosen.stopbits, chosen.dtr) == (115200, "even", 2, False)
    sends(port, "HELLO")
    until(lambda: quiet.written == b"HELLO\r\n")
    assert "115200" in says(port)                                       # (whoever looks for the right speed sees which it is)


def test_it_remembers_what_was_chosen_last(page, opens, serial_ports, tmp_path, make_page, io):  # noqa: F811
    chosen = PortSettings("text", "COM9", 57600, "odd", 2, True, "\r")
    press(page.strip, OPEN_LABEL)
    assert page.port_window.settings() == DEFAULTS
    page.port_window.show_settings(chosen)
    page.port_window.reject()                                           # (and none of it, if nothing was opened)
    press(page.strip, OPEN_LABEL)
    assert page.port_window.settings() == DEFAULTS
    opens(page, "COM9", baudrate=57600, parity="odd", stopbits=2, dtr=True, end_of_line="\r")
    assert OPEN_LABEL in chips(page)
    press(page.strip, OPEN_LABEL)
    assert page.port_window.settings() == chosen
    assert OpenPortDialog(DeskConfig.load(tmp_path / "cfg.json"), lambda *_a: None).settings() == chosen


@pytest.mark.parametrize("kept", [{"baudrate": "fast"}, {"kind": "video"}, {"colour": 1}, {"endpoint": 7}, {"stopbits": 3}, {}])
def test_settings_that_cannot_be_are_not_taken(qtbot, tmp_path, kept):
    config = DeskConfig(path=tmp_path / "cfg.json", open_port={"kind": "text", "endpoint": "COM9", **kept} if kept else {})
    config.save()
    window = OpenPortDialog(DeskConfig.load(tmp_path / "cfg.json"), lambda *_a: None)
    qtbot.addWidget(window)
    assert window.settings() == DEFAULTS


def test_a_refusal_is_said_in_its_window(page, peer, until):  # noqa: F811
    press(page.strip, OPEN_LABEL)
    window = page.port_window
    fill(window, "com7", baudrate=19200)
    press(window, "Open")
    until(lambda: 'COM7 belongs to fixture: use "Terminal only" there' in says(window))
    assert window.isVisible() and page.terminals == {} and page.current() == "fixture"
    assert (window.settings().baudrate, window.open_button.isEnabled()) == (19200, True)
    fill(window, peer.address)
    press(window, "Open")
    until(lambda: len(page.terminals) == 1)
    assert not window.isVisible()


@pytest.mark.parametrize("place, speed, why", [("", "9600", "which one"), ("no port", "9600", "neither a port nor an address"),
                                               ("COM9", "fast", "fast"), ("COM9", "", "speed")])
def test_what_cannot_be_is_said_at_once(page, serial_ports, place, speed, why):  # noqa: F811
    press(page.strip, OPEN_LABEL)
    window = page.port_window
    fill(window, place)
    window.baudrate.setCurrentText(speed)
    press(window, "Open")
    assert why in says(window) and window.open_button.isEnabled() and serial_ports == {}


def test_what_means_nothing_there_cannot_be_chosen(page):  # noqa: F811
    press(page.strip, OPEN_LABEL)
    window = page.port_window
    serial = [window.baudrate, window.parity, window.stopbits, window.dtr]
    for place, on in (("COM9", True), ("192.168.1.5:5025", False), ("fixture.local", False), ("", True), ("/dev/ttyUSB0", True)):
        fill(window, place)
        assert [box.isEnabled() for box in serial] == [on] * 4, place
        assert window.end_of_line.isEnabled()
    fill(window, "COM9", kind="modbus")
    assert not window.end_of_line.isEnabled() and window.baudrate.isEnabled()


def test_cancel_while_it_is_being_opened(page, monkeypatch, until):  # noqa: F811
    go, made = threading.Event(), []

    def slow(_profile, _endpoint):
        go.wait(10)
        made.append(Quiet())
        return made[-1]
    monkeypatch.setattr(bare_port, "open_stream", slow)
    press(page.strip, OPEN_LABEL)
    window = page.port_window
    fill(window, "COM9")
    press(window, "Open")
    assert "opening" in says(window) and not window.open_button.isEnabled()
    press(window, "Cancel")
    assert not window.isVisible()
    go.set()
    until(lambda: made != [] and not made[0].is_open)
    assert page.terminals == {} and page.current() == "fixture"


def test_one_that_is_not_wanted_any_more_is_not_said_to_be_open(qtbot):
    go = threading.Event()

    class Client:
        def close(self) -> None:
            pass

    def slow(*_how) -> Client:
        go.wait(10)
        return Client()
    worker = PortWorker(DEFAULTS, connect=slow)
    with qtbot.assertNotEmitted(worker.opened, wait=100), qtbot.waitSignal(worker.closed, timeout=5000) as ended:
        worker.start()
        worker.leave("it was closed")
        go.set()
    assert ended.args == ["it was closed"]


def test_a_long_reason_has_room(page, fonts, qapp, until):  # noqa: F811
    old_font = qapp.font()
    qapp.setFont(fonts)
    try:
        press(page.strip, OPEN_LABEL)
        window = page.port_window
        before = window.height()
        fill(window, "COM9")
        window.baudrate.setCurrentText("as fast as it can, and somewhat faster than that if the cable is not too long for it")
        press(window, "Open")
        QApplication.processEvents()
        assert window.said.height() >= window.said.heightForWidth(window.said.width()) > 0
        assert window.height() > before and cut(window) == []
    finally:
        qapp.setFont(old_font)


def test_the_window_closes_while_one_is_being_opened(page, monkeypatch, until):  # noqa: F811
    go, made = threading.Event(), []

    def slow(_profile, _endpoint):
        go.wait(10)
        made.append(Quiet())
        return made[-1]
    monkeypatch.setattr(bare_port, "open_stream", slow)
    press(page.strip, OPEN_LABEL)
    fill(page.port_window, "COM9")
    press(page.port_window, "Open")
    time.sleep(0.3)
    monkeypatch.setattr("metrideck.desk.io_page.STOPS_WITHIN_S", 0.1)
    assert not page.stop_workers()                                      # (its thread is still there)
    go.set()
    until(page.stop_workers)
    assert not made[0].is_open


# ---- "Terminal only" of a board --------------------------------------------------------------------------------------------
@pytest.fixture
def served(make_io):  # noqa: F811
    return make_io(connection="tcp", served=TcpBoard, baudrate=115200)


@pytest.fixture
def stranger(served):
    """It does not say what its file expects."""
    served.edit("reply: bench-fixture\n", "reply: bench-fixture-2\n")
    served.service.reload_instruments()
    return served


@pytest.fixture
def only(until):
    """"Terminal only" of the board that is shown, as a person opens it."""
    def do(page, ident: str = "fixture", **settings) -> PortTerminal:  # noqa: F811
        page.panels[ident].terminal_only.emit()
        window = page.port_window
        if settings:
            window.show_settings(PortSettings(**{**vars(window.settings()), **settings}))
        press(window, "Open")
        until(lambda: page.current() in page.terminals)
        return page.terminals[page.current()]
    return do


def test_a_board_without_contact_offers_it(make_page, stranger, until):  # noqa: F811
    page = make_page(stranger)  # noqa: F811
    panel = page.panels["fixture"]
    until(lambda: "Terminal only…" in buttons(panel), 15000)
    assert panel.state()[0] == "red"
    press(panel, "Terminal only…")
    window = page.port_window
    assert window.isVisible() and "fixture" in window.windowTitle()
    assert not window.place.isEnabled() and window.settings().endpoint == stranger.board.address
    assert window.settings().baudrate == 115200                         # (as in its file)


def test_and_one_with_contact_has_it_in_its_menu(make_page, served, connected):  # noqa: F811
    page = make_page(served)  # noqa: F811
    panel = connected(page)
    assert "Terminal only…" not in buttons(panel)
    action = next(a for a in panel.more_button.menu().actions() if a.text() == "Terminal only…")
    action.trigger()
    assert page.port_window.isVisible() and not page.port_window.place.isEnabled()


def test_what_is_typed_there_is_made_safe_afterwards(make_page, served, connected, only, until, tmp_path):  # noqa: F811
    page = make_page(served)  # noqa: F811
    connected(page)
    port = only(page, end_of_line="\r\n")
    assert chips(page)[1:] == [f"Terminal of fixture · {served.board.address}", ADD_LABEL, OPEN_LABEL]
    assert ONLY in says(port)
    sends(port, "K1 1")
    until(lambda: served.board.outputs["dut_power"] == "on" and "OK" in port.terminal.text())
    assert away(served) == {"dut_power", "fan"}
    assert DeskConfig.load(tmp_path / "cfg.json").open_port == {}       # (that is for the ports without a board)
    press(port, "Close")
    assert page.current() == "fixture" and page.terminals == {}
    until(lambda: served.board.outputs == SAFE and away(served) == set())
    connected(page)


def test_meanwhile_the_board_says_who_has_its_port(make_page, served, connected, only, until):  # noqa: F811
    page = make_page(served)  # noqa: F811
    panel = connected(page)
    port = only(page)
    page.select("fixture")
    until(lambda: "The MetriDeck window has its port open as a terminal." in says(panel))
    panel.terminal_only.emit()                                          # once more: that one is shown
    assert page.current() in page.terminals and page.terminals[page.current()] is port
    assert not page.port_window.isVisible()


def test_it_is_refused_while_something_is_on(make_page, served, connected, until):  # noqa: F811
    page = make_page(served)  # noqa: F811
    panel = connected(page)
    panel.worker.ask("dut_power", lambda board: board.set("dut_power", "on"))
    until(lambda: served.board.outputs["dut_power"] == "on")
    panel.terminal_only.emit()
    press(page.port_window, "Open")
    until(lambda: "MetriDeck needs the port to make dut_power safe" in says(page.port_window))
    assert page.terminals == {} and page.current() == "fixture"
    panel.worker.make_safe(lock=False)
    until(lambda: served.board.outputs == SAFE)


def test_a_safe_state_takes_the_port_back_and_the_terminal_says_so(make_page, served, connected, only, until):  # noqa: F811
    page = make_page(served)  # noqa: F811
    connected(page)
    port = only(page)
    sends(port, "K1 1")
    until(lambda: served.board.outputs["dut_power"] == "on")
    asking = threading.Thread(target=ask_the_service, args=("bench",))
    asking.start()
    until(lambda: page.state() == ("red", "closed"))
    asking.join()
    assert "the Safe State of bench needs the port" in says(port) and served.board.outputs == SAFE
    press(port, "Open again")
    until(lambda: "locked by the Safe State of bench" in says(port))


def test_another_speed_from_the_board_takes_the_place_of_the_closed_one(make_page, stranger, until, only):  # noqa: F811
    page = make_page(stranger)  # noqa: F811
    until(lambda: page.panels["fixture"].state()[0] == "red", 15000)
    first = only(page, baudrate=9600)
    press(first, "Close")
    until(lambda: not stranger.io.loan.to)
    second = only(page, baudrate=19200)
    assert list(page.terminals.values()) == [second] and second.config.baudrate == 19200


def test_after_that_its_board_is_shown_and_not_the_first_one(make_page, served, connected, only):  # noqa: F811
    served.add_file("second", yaml.safe_dump(described(TEXT, id="second-board", connection="tcp"), sort_keys=False))
    REGISTRY.reload()
    served.register("second", "second-board", "")
    page = make_page(served)  # noqa: F811
    page.select("second")
    connected(page, "second")
    press(only(page, "second"), "Close")
    assert page.current() == "second"


def test_a_board_that_goes_away(make_page, served, connected, only, until):  # noqa: F811
    page = make_page(served)  # noqa: F811
    connected(page)
    port = only(page)
    served.remove()
    page.set_instruments([])
    until(lambda: page.state() == ("red", "closed"))
    assert chips(page) == [f"Terminal of fixture · {served.board.address}", ADD_LABEL, OPEN_LABEL]
    press(port, "Close")
    assert page.empty.isVisibleTo(page)


# ---- MetriDeck closes ------------------------------------------------------------------------------------------------------
def test_closing_makes_it_safe_first(make_desk, served, only, until):  # noqa: F811
    desk = make_desk(served)
    sends(only(desk.w.io_page), "K1 1")
    until(lambda: served.board.outputs["dut_power"] == "on")
    desk.closes(YES)                                                    # (it asks, or it was safe before it could)
    assert served.board.outputs == SAFE and not served.io.loan.to


def test_closing_over_one_that_cannot_be_made_safe(make_desk, stranger, only, until):  # noqa: F811
    desk = make_desk(stranger, wait=False)
    page = desk.w.io_page  # noqa: F811
    until(lambda: page.panels["fixture"].state()[0] == "red", 15000)
    port = only(page)
    sends(port, "K1 1")
    until(lambda: stranger.board.outputs["dut_power"] == "on")
    desk.close(CANCEL)
    assert "fixture: " in desk.asked[0] and "dut_power" in desk.asked[0] and desk.open
    until(lambda: "Open again" in buttons(port))                        # (it was closed, so that MetriDeck could look)
    assert "MetriDeck was about to close" in port.why_closed
    desk.closes(NO)


def test_a_port_without_a_board_is_just_closed(make_desk, served, opens, peer, until):  # noqa: F811
    desk = make_desk(served)
    opens(desk.w.io_page, peer)
    desk.closes()
    assert desk.asked == []
    until(lambda: peer.gone == 1)


# ---- its looks -------------------------------------------------------------------------------------------------------------
def test_the_status_bar_speaks_of_it(make_desk, served, opens, peer):  # noqa: F811
    desk = make_desk(served)
    opens(desk.w.io_page, peer)
    assert desk.w._shown_status().text == f"Terminal {peer.address}: open"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_everything_can_be_read(page, opens, peer, fonts, theme, qapp, until):  # noqa: F811
    apply_dark(qapp) if theme == "dark" else apply_light(qapp)
    before = qapp.styleSheet()
    try:
        qapp.setFont(fonts)
        page.setStyleSheet(desk_stylesheet(theme == "dark"))
        page.apply_theme(theme == "dark")
        port = opens(page, peer)
        peer.hangs_up()
        until(lambda: page.state() == ("red", "closed"))
        for width in (760, 1100):
            page.resize(width, 600)
            QApplication.processEvents()
            assert cut(port) == [], width
            assert port.bar.styleSheet().count(colours.text("amber", theme == "dark"))
        press(page.strip, OPEN_LABEL)
        fill(page.port_window, "", kind="text")
        press(page.port_window, "Open")
        QApplication.processEvents()
        assert cut(page.port_window) == []
    finally:
        qapp.setStyleSheet(before)
        apply_dark(qapp)
