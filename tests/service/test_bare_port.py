"""A port that is open as a terminal: MetriDeck sends what is typed, shows what comes, and knows nothing else about it."""
from __future__ import annotations

import contextlib
import logging
import re
import socket
import threading
import time
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from metrideck import drivers
from metrideck.auxio.profile import io_profile_from_text
from metrideck.cli import main
from metrideck.errors import DsoError, ExchangeFailed
from metrideck.instruments.registry import InstrumentConfig
from metrideck.service import app, bare_port, launch, server
from metrideck.service.bare_port import BarePortClient, PortSettings
from metrideck.service.bench import ask_the_service

from auxio.rig import MODBUS, described

from .conftest import call, connect, hello_header, wait_until
from .io_rig import ID, TcpBoard

SAFE = {"dut_power": "off", "fan": 100.0}


class Peer:
    """What is at the other end of the cable, by hand."""

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self._listener.getsockname()[1]}"
        self.received, self.connected, self.gone = bytearray(), 0, 0
        self._sock: socket.socket | None = None
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                self._sock = self._listener.accept()[0]
                self.connected += 1
                threading.Thread(target=self._read, args=(self._sock,), daemon=True).start()

    def _read(self, sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := sock.recv(4096):
                self.received += data
        self.gone += 1

    def sends(self, data: bytes) -> None:
        wait_until(lambda: self._sock is not None)
        self._sock.sendall(data)

    def hangs_up(self) -> None:
        # Linux keeps a socket alive while the reader is blocked in recv.
        self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):  # also wake accept on Linux
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self.hangs_up()


@pytest.fixture
def peer():
    made = Peer()
    yield made
    made.close()


@pytest.fixture
def open_port(request):
    """`open_port(peer, end_of_line="\\r")`, or with an address, or `instrument=...` for a board of the list. `rig`: the
    service, if it is not `io` (two of them would share one folder)."""
    made: list[BarePortClient] = []

    def make(to: object = "", *, instrument: str | None = None, rig=None, kind: str = "text", **settings) -> BarePortClient:
        rig = rig or request.getfixturevalue("io")
        made.append(BarePortClient(PortSettings(kind, getattr(to, "address", to), **settings), instrument, service=rig.endpoint))
        return made[-1]
    yield make
    for client in made:
        client.abort()


def shown(client: BarePortClient) -> list[tuple[str, str, str]]:
    return [(m.way, m.text, m.about) for m in client.watch(0)[0]]


def texts(client: BarePortClient) -> list[str]:
    return [m.text for m in client.watch(0)[0]]


# ---- text --------------------------------------------------------------------------------------------------------------
def test_every_byte_is_there_at_once_also_half_a_line(peer, open_port):
    port = open_port(peer)
    peer.sends(b"boot")
    began = time.perf_counter()
    wait_until(lambda: shown(port))
    assert time.perf_counter() - began < 2                              # (0.1 s, and what this PC takes)
    peer.sends(b"READY\r\nOK\n")
    wait_until(lambda: len(shown(port)) == 3)
    assert shown(port) == [("<", "boot", "no line end"), ("<", "READY\r", ""), ("<", "OK", "")]


def test_bytes_that_are_no_text_can_be_seen(peer, open_port):
    port = open_port(peer)
    peer.sends(b"\x00\xff\xfeK1=\xc2\xb0C\n")
    wait_until(lambda: shown(port))
    assert texts(port) == ["\x00\\xff\\xfeK1=°C"]


def test_a_line_that_comes_in_pieces_is_one(peer, open_port):
    port = open_port(peer)
    for piece in (b"K1", b"=1 FA", b"N=100\nK1="):
        peer.sends(piece)
        time.sleep(0.03)
    wait_until(lambda: len(shown(port)) == 2)
    assert shown(port) == [("<", "K1=1 FAN=100", ""), ("<", "K1=", "no line end")]


def test_nothing_of_a_long_line_is_lost(peer, open_port):
    port = open_port(peer)
    peer.sends(b"\xff" * 700 + b"\n" + b"x" * 20_000)
    wait_until(lambda: sum(map(len, texts(port))) == 4 * 700 + 20_000, timeout=5)
    assert all(len(text) <= 1000 for text in texts(port))


def test_one_that_never_ends_its_line_is_shown_all_the_same(peer, open_port):
    port = open_port(peer)
    until = time.perf_counter() + 1.6
    while time.perf_counter() < until:
        peer.sends(b"U")
        time.sleep(0.02)
    assert shown(port)


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r", ""])
def test_a_line_ends_as_was_chosen(peer, open_port, end):
    port = open_port(peer, end_of_line=end)
    port.send("ID?")
    wait_until(lambda: peer.received == b"ID?" + end.encode())
    peer.sends(b"A" + end.encode() + b"B" + end.encode())
    wait_until(lambda: len(shown(port)) == (3 if end else 2))
    assert shown(port) == [(">", "ID?", "")] + ([("<", "A", ""), ("<", "B", "")] if end else [("<", "AB", "no line end")])


def test_nothing_is_sent_that_nobody_has_typed(peer, open_port):
    port = open_port(peer)
    peer.sends(b"HELLO\n")
    time.sleep(0.5)
    port.close()
    wait_until(lambda: peer.gone == 1)
    assert peer.received == b""


def test_it_is_in_the_log_who_has_typed_what(peer, open_port, caplog):
    port = open_port(peer)
    with caplog.at_level(logging.INFO):
        port.send("OUTP ON")
    assert any("MetriDeck" in r.getMessage() and "'OUTP ON'" in r.getMessage() and peer.address in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("line, why", [("", "nothing to send"), ("A\nB", "one line at a time"), ("x" * 1001, "too long")])
def test_what_is_no_line_is_not_sent(peer, open_port, line, why):
    port = open_port(peer)
    with pytest.raises(ValueError, match=why):
        port.send(line)
    port.send("A")
    wait_until(lambda: peer.received == b"A\n")


def test_one_that_floods_holds_up_nobody(peer, open_port, io):
    port, script, stop = open_port(peer), io.client(), threading.Event()

    def flood() -> None:
        with contextlib.suppress(OSError):
            while not stop.is_set():
                peer.sends(b"T=25.1 K1=0\n" * 2000)
    thread = threading.Thread(target=flood, daemon=True)
    thread.start()
    try:
        wait_until(lambda: shown(port))
        slowest = 0.0
        for value in ("on", "off") * 5:
            began = time.perf_counter()
            script.set("dut_power", value)
            slowest = max(slowest, time.perf_counter() - began)
        messages, missed = port.watch(1)
        assert slowest < 1.0 and messages and missed > 0
    finally:
        stop.set()
        peer.hangs_up()
        thread.join(5)


# ---- Modbus ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def module(make_io):
    """A module that no list knows, and a service."""
    rig = make_io()
    text = yaml.safe_dump(described(MODBUS, connection="modbus-tcp"), sort_keys=False)
    board = TcpBoard(io_profile_from_text(text, source="module.yaml"))
    yield rig, board
    board.switch_off()


def test_registers_are_read_and_written_and_nothing_is_asked_besides(module, open_port):
    rig, board = module
    port = open_port(board, kind="modbus", rig=rig)
    time.sleep(0.3)
    assert board.received == []
    port.write_register(1, "register", 4, [400])
    assert port.registers(1, "register", 4, 1) == [400] and board.outputs["heater"] == 40.0
    port.write_register(1, "coil", 0, [1])
    assert board.outputs["dut_power"] == "on" and len(board.received) == 3
    sent = [(m.way, m.about) for m in port.watch(0)[0]]
    assert [way for way, _about in sent] == [">", "<"] * 3
    assert sent[2][1] == "read register 4 of device 1" and "write 400 to register 4 of device 1" in sent[0][1]


def test_a_device_that_is_not_there(module, open_port):
    rig, board = module
    port = open_port(board, kind="modbus", rig=rig)
    with pytest.raises(ExchangeFailed, match="no reply within"):
        port.registers(7, "register", 0, 1)
    assert [m.way for m in port.watch(0)[0]] == [">", "!"] and "no reply" in texts(port)[-1]
    assert port.registers(1, "register", 4, 1) == [0] and port.closed == ""
    for ask in (lambda: port.registers(1, "register", 0, 126), lambda: port.write_register(1, "discrete_input", 0, [1])):
        with pytest.raises(ValueError):
            ask()


def test_each_has_its_own(module, open_port, peer):
    rig, board = module
    with pytest.raises(ValueError, match="registers, and no lines"):
        open_port(board, kind="modbus", rig=rig).send("ID?")
    with pytest.raises(ValueError, match="lines, and no registers"):
        open_port(peer, rig=rig).registers(1, "register", 0, 1)


# ---- its end -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("end", ["close", "abort"])
def test_it_is_closed_with_its_window(peer, open_port, end):
    port = open_port(peer)
    getattr(port, end)()
    wait_until(lambda: peer.gone == 1, timeout=3)
    open_port(peer)
    wait_until(lambda: peer.connected == 2)


def test_once_it_is_closed_the_port_is_free():
    stream = Quiet()
    port = bare_port.BarePort(bare_port.profile_for(PortSettings("text", "COM9")), lambda: stream)
    time.sleep(0.05)                                                    # (it waits for bytes)
    port.close("the MetriDeck window closed it")
    assert not stream.is_open
    port.close("the service stops")                                     # what ended it is what came first
    assert port.why_closed == "the MetriDeck window closed it"
    assert [m.text for m in port.messages.after(0)[0]] == ["the MetriDeck window closed it"]


def test_nothing_goes_out_any_more_once_somebody_wants_the_port():
    stream = Quiet()
    port = bare_port.BarePort(bare_port.profile_for(PortSettings("text", "COM9")), lambda: stream)
    port.leave("the Safe State of bench needs the port")
    with pytest.raises(DsoError, match="^not sent: the Safe State of bench needs the port$"):
        port.send("K1 1")                                               # (the service had asked just before that)
    assert stream.written == b""


def test_the_connection_to_a_module_breaks(module, open_port):
    rig, board = module
    port = open_port(board, kind="modbus", rig=rig)
    port.registers(1, "coil", 0, 1)
    board.hangs_up()
    with pytest.raises(DsoError):
        port.registers(1, "coil", 0, 1)
    port.watch(0)
    assert port.closed and shown(port)[-1][:2] == ("!", port.closed)


def test_the_connection_breaks(peer, open_port):
    port = open_port(peer)
    peer.sends(b"A\n")
    wait_until(lambda: shown(port))
    peer.hangs_up()
    wait_until(lambda: (port.watch(0), port.closed)[1], timeout=3)
    assert port.closed.startswith(f"{peer.address}: ") and shown(port)[-1][:2] == ("!", port.closed)
    with pytest.raises(DsoError, match=f"^not sent: {re.escape(port.closed)}$"):
        port.send("ID?")
    time.sleep(0.5)
    assert peer.connected == 1                                          # (another program may want it now, to load firmware)


def test_as_long_as_it_is_open_the_service_stays(make_io, peer):
    rig = make_io(idle_s=0.3)
    port = BarePortClient(PortSettings("text", peer.address), service=rig.endpoint)
    time.sleep(1.0)
    assert not rig.service.is_stopped()
    port.close()
    wait_until(rig.service.is_stopped, timeout=5)


def test_it_has_nothing_to_do_with_the_scope(io, peer, open_port):
    port = open_port(peer)
    status = io.service.status_v2()
    assert io.service.status_v1()["clients"] == [] and [c["instrument"] for c in status["clients"]] == [None]
    for op, more in (("query", {"cmd": "*IDN?"}), ("acquire", {"wait_s": 0.1})):
        with pytest.raises(DsoError, match="for no instrument"):
            port._ask(op, **more)
    scope = connect(io.endpoint)
    assert call(scope, hello_header(io.endpoint, share=True))[0]["ok"]
    call(scope, {"op": "query", "cmd": "*IDN?"})
    assert io.service.status_v1()["usb"] == "open"
    scope.close()
    wait_until(lambda: io.service.status_v1()["usb"] == "closed", timeout=3)


# ---- who may ----------------------------------------------------------------------------------------------------------
def test_not_for_scripts(io, peer):
    s = connect(io.endpoint)
    refused = call(s, hello_header(io.endpoint, protocol=2, no_instrument=True))[0]
    assert not refused["ok"] and "the MetriDeck window only" in refused["message"]
    s.close()
    with io.raw(kind="gui") as ask:
        refused = ask("port_open", settings={"kind": "text", "endpoint": peer.address})
    assert not refused["ok"] and "one connection for each port" in refused["message"] and peer.connected == 0


def test_one_port_for_each_connection(peer, open_port):
    port = open_port(peer)
    with pytest.raises(DsoError, match="one connection for each port"):
        port._ask("port_open", settings={"kind": "text", "endpoint": "127.0.0.1:1"})
    port.send("A")


@pytest.mark.parametrize("settings, why", [
    ({"kind": "smoke"}, "kind"), ({"baudrate": 0}, "baudrate"), ({"baudrate": "fast"}, "baudrate"), ({"parity": "mark"}, "parity"),
    ({"stopbits": 3}, "stopbits"), ({"end_of_line": "x"}, "end_of_line"), ({"dtr": "yes"}, "dtr"), ({"endpoint": ""}, "port or an address"),
    ({"endpoint": "tcp://:80"}, "missing host"), ({"endpoint": "USB0::1::2::INSTR"}, "neither a port nor an address"),
    ({"endpoint": "the Mega"}, "neither a port nor an address")])
def test_what_no_port_can_be(peer, open_port, settings, why):
    with pytest.raises(ValueError, match=why):
        open_port(**{"to": peer.address, **{("to" if k == "endpoint" else k): v for k, v in settings.items()}})


@pytest.mark.parametrize("kind, usual", [("text", 5025), ("modbus", 502)])
def test_an_address_that_names_no_port_has_the_usual_one(kind, usual):
    assert bare_port.checked(PortSettings(kind, "10.0.0.5")).endpoint == f"10.0.0.5:{usual}"
    assert bare_port.checked(PortSettings(kind, "10.0.0.5:7000")).endpoint == "10.0.0.5:7000"


def test_one_that_cannot_be_opened_can_be_tried_again(peer, open_port, monkeypatch):
    with pytest.raises(DsoError, match="could not connect to 127.0.0.1:1"):
        open_port("127.0.0.1:1")
    with monkeypatch.context() as patched, pytest.raises(DsoError, match="could not open COM9.*another program may have it open"):
        patched.setattr(bare_port, "open_stream", _taken)
        open_port("COM9")
    open_port(peer)


def test_the_same_connection_can_try_another_one(io, peer):
    with io.raw(kind="gui", instrument=None, no_instrument=True) as ask:
        assert not ask("port_open", settings={"kind": "text", "endpoint": "127.0.0.1:1"})["ok"]
        assert io.service.status_v2()["terminals"] == []
        assert ask("port_open", settings={"kind": "text", "endpoint": peer.address})["ok"]


def _taken(_profile, endpoint):
    raise ExchangeFailed(f"could not open {endpoint}: PermissionError(13, 'Access is denied.', None, 5)", kind="lost")


class Quiet:
    """A serial port at which nothing happens."""

    def __init__(self) -> None:
        self.is_open, self.written = True, b""

    def read(self, timeout: float) -> bytes:
        time.sleep(timeout)
        return b""

    def write(self, data: bytes) -> None:
        self.written += data

    def close(self) -> None:
        self.is_open = False


@pytest.fixture
def serial_ports(monkeypatch):
    """Every serial port can be opened, and there is nobody."""
    opened: dict[str, list[Quiet]] = {}

    def open_stream(profile, endpoint):
        opened.setdefault(endpoint, []).append(Quiet())
        opened[endpoint][-1].profile = profile
        return opened[endpoint][-1]
    monkeypatch.setattr(bare_port, "open_stream", open_stream)
    return opened


def test_slow_modbus_read_yields_the_port_before_close_returns():
    stream = Quiet()
    profile = bare_port.profile_for(PortSettings("modbus", "COM9"))
    port = bare_port.BarePort(replace(profile, settings=replace(profile.settings, reply_timeout_ms=3000)), lambda: stream)

    def read():
        with contextlib.suppress(DsoError):
            port.registers(1, "register", 0, 1)
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    wait_until(lambda: stream.written)
    started = time.monotonic()
    port.close("needed")
    assert not stream.is_open and time.monotonic() - started < 2        # (the answer would take 3 s)
    thread.join(1)


def test_service_stop_notifies_a_free_port(io, open_port, serial_ports):
    open_port("COM9")
    handle = io.service._ports._open[0]
    io.service.stop()
    assert "stopping" in handle.port.why_closed and not serial_ports["COM9"][0].is_open


def test_a_serial_port_is_opened_as_was_chosen(open_port, serial_ports):
    open_port("com9", baudrate=115200, parity="even", stopbits=2, dtr=False)
    [port], settings = serial_ports["COM9"], serial_ports["COM9"][0].profile.settings
    assert port.profile.connection == "serial"
    assert (settings.baudrate, settings.parity, settings.stopbits, settings.dtr) == (115200, "even", 2, False)
    open_port("COM8", kind="modbus")
    assert serial_ports["COM8"][0].profile.connection == "modbus-rtu"


@pytest.mark.parametrize("again", ["COM9", "com9", "\\\\.\\COM9"])
def test_one_port_is_open_once(open_port, serial_ports, again, io):
    open_port("COM9")
    with pytest.raises(DsoError, match="^COM9 is open as a terminal already$"):
        open_port(again)
    assert "COM9" in io.service.status_v2()["reserved_ports"]           # (no scan touches it)
    assert io.service.status_v2()["terminals"] == ["COM9"]


def test_a_service_with_simulated_instruments_opens_no_real_port(make_service, serial_ports):
    _service, endpoint = make_service(lambda _res, _ms: None, **app._instruments(fake=True))
    with pytest.raises(DsoError, match="^COM9 was not opened: the instruments here are simulated"):
        BarePortClient(PortSettings("text", "COM9"), service=endpoint)
    assert serial_ports == {}


@pytest.mark.parametrize("written", ["COM7", "com7", "\\\\.\\com7"])
def test_the_port_of_a_board_is_used_there(open_port, serial_ports, written):
    with pytest.raises(DsoError, match="^COM7 belongs to fixture: use \"Terminal only\" there$"):
        open_port(written)
    assert serial_ports == {}


def test_the_command_line_leaves_it_alone(peer, open_port, io):
    open_port(peer)
    io.add_file("tcp", yaml.safe_dump(described(connection="tcp", id="other-board"), sort_keys=False))
    r = CliRunner().invoke(main, ["io", "try", str(io.folder / "tcp.yaml"), peer.address])
    assert r.exit_code != 0 and f"{peer.address} is in use: the MetriDeck window has it open as a terminal" in r.output
    assert peer.connected == 1


def with_instrument(rig, ident: str, model: str, port: str | None = None, address: str | None = None) -> None:
    if model == "a-visa-supply":
        supply = (Path(drivers.__file__).parent / "profiles" / "siglent_spd3303x.yaml").read_text("utf-8")
        text = supply.replace("siglent-spd3303x", model).replace("connection: tcp", "connection: visa")
        rig.add_file(model, text)
    rig.configs.append(InstrumentConfig(ident, model, port, address))
    rig.save()
    rig.service.reload_instruments()


@pytest.mark.parametrize("config, written", [
    (("fluke123", "fluke123", "COM3"), "com3"),
    (("supply", "siglent-spd3303x", None, "tcp://192.0.2.7:5025"), "192.0.2.7"),
    (("supply", "siglent-spd3303x", None, "tcp://192.0.2.7:5025"), "tcp://192.0.2.7:5025"),
    (("supply", "a-visa-supply", None, "TCPIP0::192.0.2.7::inst0::INSTR"), "192.0.2.7:5025"),
    (("supply", "a-visa-supply", None, "TCPIP0::192.0.2.7::5025::SOCKET"), "192.0.2.7:5025"),
    (("supply", "a-visa-supply", None, "ASRL3::INSTR"), "COM3")])
def test_the_port_of_another_instrument_is_not_for_terminals(io, open_port, serial_ports, config, written):
    """However somebody writes it."""
    with_instrument(io, *config)
    with pytest.raises(DsoError, match=f"belongs to the instrument {config[0]}$"):
        open_port(written)
    assert serial_ports == {}


def test_another_port_of_the_same_computer_is_free(io, open_port, serial_ports):
    with_instrument(io, "supply", "siglent-spd3303x", None, "tcp://192.0.2.7:5025")
    open_port("192.0.2.7:8080")


def test_an_instrument_that_is_added_there_gets_its_port(io, open_port, serial_ports):
    port = open_port("COM3")
    with_instrument(io, "fluke123", "fluke123", "COM3")
    wait_until(lambda: not serial_ports["COM3"][0].is_open, timeout=3)
    port.watch(0)
    assert port.closed == "fluke123 has its port now" and shown(port)[-1][:2] == ("!", port.closed)


def test_the_port_of_a_board_that_cannot_be_used_is_free(io, open_port, serial_ports):
    """Nobody else can help there. Once it can be used, the board has its port."""
    io.configs[-1] = replace(io.configs[-1], options=(("timout_s", 5),))
    io.save()
    io.service.reload_instruments()
    wait_until(lambda: ID in io.service._unusable)
    port = open_port("COM7")
    io.configs[-1] = replace(io.configs[-1], options=())
    io.save()
    io.service.reload_instruments()
    wait_until(lambda: (port.watch(0), port.closed)[1] == "fixture has its port now", timeout=3)


# ---- "Terminal only" of a board of the list ------------------------------------------------------------------------------
@pytest.fixture
def served(make_io):
    rig = make_io(connection="tcp", served=TcpBoard)
    with rig.client() as script:                                        # (it is looked after from now on)
        script.refresh()
    wait_until(lambda: not rig.io._access.sessions)
    return rig


def away(rig) -> set[str]:
    """What may be away from its safe value, by the note on disk."""
    return {name for entry in rig.note().values() for record in entry.get("records", ()) for name in record.get("outputs", ())}


@pytest.fixture
def terminal(served, open_port):
    return partial(open_port, instrument=ID, rig=served)


def test_metrideck_asks_nothing_meanwhile(served, terminal):
    port = terminal()
    before = list(served.board.received)
    with served.client("MetriDeck", kind="gui") as window:
        time.sleep(1.5)
        view = window.view()
        assert view.contact == "closed" and view.note == "The MetriDeck window has its port open as a terminal."
    assert served.board.received == before
    port.send("ID?")
    wait_until(lambda: "bench-fixture\r" in texts(port))
    assert served.board.received == [*before, "ID?"]


def test_a_script_hears_why(served, terminal):
    port = terminal()
    script = served.client("ripple_test.py")
    for wants in (lambda: script.set("dut_power", "on"), lambda: script.set("dut_power", "off"), lambda: script.read("fan"),
                  lambda: script.run("move", {"steps": 5})):
        with pytest.raises(DsoError, match="^fixture cannot be used just now: the MetriDeck window has its port open as a terminal$"):
            wants()
    assert all(out.state == "unknown" for out in script.refresh().outputs) and away(served) == set()
    port.close()
    wait_until(lambda: script.view().contact == "open", timeout=5)
    script.set("dut_power", "on")


def test_not_while_a_program_uses_it(served, terminal):
    script = served.client("ripple_test.py")
    with pytest.raises(DsoError, match="^fixture is in use by ripple_test.py$"):
        terminal()
    script.set("dut_power", "on")
    script.close()                                                      # (it is on on purpose)
    with pytest.raises(DsoError, match="^MetriDeck needs the port to make dut_power safe$"):
        terminal()
    assert served.board.outputs["dut_power"] == "on"
    with served.client() as script:
        script.set("dut_power", "off")
        script.safe_state()
    with pytest.raises(DsoError, match="locked by the Safe State of script.*enable it again first"):
        terminal()


def test_the_window_that_looks_at_it_is_no_reason(served, terminal):
    window = served.client("MetriDeck", kind="gui")
    port = terminal()
    with pytest.raises(DsoError, match="^fixture: its port is open as a terminal already$"):
        terminal()
    port.close()
    wait_until(lambda: window.view().contact == "open", timeout=5)


def test_after_the_first_line_every_output_is_on_record(served, terminal):
    port = terminal()
    time.sleep(0.2)
    assert away(served) == set()
    port.send("K1 1")
    assert away(served) == {"dut_power", "fan"}
    wait_until(lambda: served.board.outputs["dut_power"] == "on")
    sent = len(served.board.received)
    time.sleep(0.8)
    assert len(served.board.received) == sent and served.board.outputs["dut_power"] == "on"     # (that is up to the person now)
    port.close()
    wait_until(lambda: served.board.outputs == SAFE and away(served) == set(), timeout=5)
    since = served.board.received[sent:]
    assert since[0] == "ID?" and "STATUS?" not in since[:since.index("K1 0")]


def test_reading_registers_puts_nothing_on_record(make_io, open_port):
    rig = make_io(MODBUS, connection="modbus-tcp", served=TcpBoard)
    port = open_port(instrument=ID, rig=rig, kind="modbus")
    assert port.registers(1, "register", 4, 1) == [0] and away(rig) == set()
    port.write_register(1, "coil", 0, [1])
    assert away(rig) == {"dut_power", "heater"} and rig.board.outputs["dut_power"] == "on"
    port.close()
    wait_until(lambda: rig.board.outputs["dut_power"] == "off" and away(rig) == set(), timeout=8)


def test_a_line_that_cannot_be_put_on_record_is_not_sent(served, terminal, monkeypatch):
    port = terminal()
    before = len(served.board.received)

    def full(*_args, **_kw):
        raise OSError("the disk is full")
    monkeypatch.setattr(served.io._note, "_write", full)
    with pytest.raises(DsoError, match="not sent: .*cannot be written to disk .the disk is full"):
        port.send("K1 1")
    assert len(served.board.received) == before and served.board.outputs["dut_power"] == "off"


def test_the_service_dies_in_between(served, terminal):
    terminal().send("K1 1")
    wait_until(lambda: served.board.outputs["dut_power"] == "on")
    served.dies()
    assert served.board.outputs["dut_power"] == "on"
    before = len(served.board.received)
    served.start()
    wait_until(lambda: served.board.outputs == SAFE, timeout=5)
    assert served.board.received[before] == "ID?"


def test_the_window_crashes(served, terminal):
    port = terminal()
    port.send("K1 1")
    wait_until(lambda: served.board.outputs["dut_power"] == "on")
    port.abort()
    wait_until(lambda: served.board.outputs == SAFE and away(served) == set(), timeout=5)


@pytest.fixture
def stranger(served):
    """It does not say what its file expects."""
    served.edit("reply: bench-fixture\n", "reply: bench-fixture-2\n")
    with served.client() as script:
        wait_until(lambda: "another board answers here" in script.refresh().last_error.why, timeout=15)
    return served


def bench_safe() -> dict[str, str]:
    return {r.channel: r.outcome for r in ask_the_service("bench").results}


def test_a_safe_state_of_the_bench_takes_the_port_back(served, terminal):
    port = terminal()
    port.send("K1 1")
    wait_until(lambda: served.board.outputs["dut_power"] == "on")
    assert bench_safe() == {"dut_power": "confirmed", "fan": "confirmed"}
    assert served.board.outputs == SAFE
    port.watch(0)
    assert port.closed == "the Safe State of bench needs the port"
    with pytest.raises(DsoError, match="not sent: the Safe State of bench needs the port"):
        port.send("K1 1")
    assert served.board.outputs == SAFE and served.io.view().latched


def test_a_safe_state_while_the_port_is_just_being_opened(served, terminal, monkeypatch):
    """Whoever has asked for it finds it closed, and nothing can be typed there."""
    begun, go, ports, connect_to = threading.Event(), threading.Event(), [], bare_port.open_stream

    def slowly(*how):
        begun.set()
        go.wait(10)
        return connect_to(*how)
    with monkeypatch.context() as patched:
        patched.setattr(bare_port, "open_stream", slowly)
        opening = threading.Thread(target=lambda: ports.append(terminal()), daemon=True)
        opening.start()
        assert begun.wait(5)
        results = []
        taking = threading.Thread(target=lambda: results.append(bench_safe()), daemon=True)
        taking.start()
        try:
            wait_until(lambda: served.io.view().latched)
            taking.join(0.3)
            assert taking.is_alive(), "the port was handed back before open returned"
        finally:
            go.set()
            opening.join(5)
            taking.join(5)
        assert results == [{"dut_power": "confirmed", "fan": "confirmed"}]
    ports[0].watch(0)
    assert ports[0].closed == "the Safe State of bench needs the port"
    with pytest.raises(DsoError, match="not sent"):
        ports[0].send("K1 1")
    assert served.board.outputs == SAFE


def test_one_that_cannot_be_made_safe_is_named(stranger, open_port):
    port = open_port(instrument=ID, rig=stranger)
    port.send("K1 1")
    wait_until(lambda: stranger.board.outputs["dut_power"] == "on")
    assert bench_safe() == {"dut_power": "failed", "fan": "failed"}


def test_another_speed_can_be_tried_at_once(stranger, open_port):
    """Whoever looks for the right one closes the port and opens it again, and MetriDeck cannot make it safe anyway."""
    for baudrate in (9600, 19200, 115200):
        port = open_port(instrument=ID, rig=stranger, baudrate=baudrate)
        port.send("K1 1")
        port.close()
    assert away(stranger) == {"dut_power", "fan"}


def test_a_safe_state_of_the_board_and_all_safe_do_so_too(served, terminal):
    for ask in (lambda script: script.safe_state().results, lambda script: script.all_safe()):
        port = terminal()
        port.send("K1 1")
        wait_until(lambda: served.board.outputs["dut_power"] == "on")
        with served.client("ripple_test.py") as script:
            assert {r.outcome for r in ask(script)} == {"confirmed"} and served.board.outputs == SAFE
            if script.view().latched:
                script.rearm(script.view().stop_revision)
        port.watch(0)
        assert "ripple_test.py needs the port" in port.closed


@pytest.mark.parametrize("ends", ["removed", "stopped"])
def test_whoever_takes_the_board_away_makes_it_safe_first(served, terminal, ends):
    terminal().send("K1 1")
    wait_until(lambda: served.board.outputs["dut_power"] == "on")
    served.remove() if ends == "removed" else served.service.stop()
    wait_until(lambda: served.board.outputs == SAFE and away(served) == set(), timeout=8)


def test_its_file_changes_meanwhile(served, terminal):
    """Somebody finds out what is wrong with it. What the old one says about safe values counts until they are."""
    port = terminal()
    port.send("K1 1")
    served.edit("max: 100", "max: 80")
    served.edit("safe: 100", "safe: 80")
    with served.client() as script:
        assert script.profile.outputs["fan"].safe == 100
    port.close()
    wait_until(lambda: served.board.outputs == SAFE and away(served) == set(), timeout=5)
    with served.client() as script:
        assert script.profile.outputs["fan"].safe == 80


def test_the_speed_can_be_another_one(io, open_port, serial_ports):
    """That is what may be wrong. What else the file says about the connection counts."""
    open_port("COM99", instrument=ID, baudrate=9600)
    [port] = serial_ports["COM7"]
    assert port.profile.settings.baudrate == 9600 and list(port.profile.outputs) == ["dut_power", "fan"]


def test_only_a_board_has_that(io, open_port):
    with_instrument(io, "fluke123", "fluke123", "COM3")
    with pytest.raises(DsoError, match="fluke123 is no I/O board"):
        open_port(instrument="fluke123")
    with pytest.raises(DsoError, match="no instrument named 'nobody'"):
        open_port(instrument="nobody")


def test_an_older_service_says_that_it_is_older(io, peer, monkeypatch):
    monkeypatch.setattr(server, "FEATURES", [f for f in server.FEATURES if f != bare_port.FEATURE])
    with pytest.raises(DsoError, match="older than this program"):
        BarePortClient(PortSettings("text", peer.address), service=io.endpoint)


def test_the_service_is_started_if_there_is_none(io, peer, monkeypatch):
    monkeypatch.setattr(launch, "ensure_service", lambda: io.endpoint)
    port = BarePortClient(PortSettings("text", peer.address))
    port.send("A")
    port.close()
