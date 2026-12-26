"""The programs under `tools/io_boards`, for the check on real boards: here on this PC, without pins."""
from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck.auxio import modbus
from metrideck.auxio.contact import steady
from metrideck.auxio.link import open_link
from metrideck.auxio.profile import load_io_profile
from metrideck.auxio.stream import TcpStream
from metrideck.auxio.textlink import TextLink
from metrideck.auxio.types import BoardLink
from metrideck.cli import main
from metrideck.errors import ExchangeFailed, InstrumentMismatch

BOARDS = Path(__file__).parents[2] / "tools/io_boards"


class Program:
    """One that runs on this PC. `lines` is what it has printed, `address` where it answers."""

    def __init__(self, *command: str) -> None:
        self.lines: list[str] = []
        self._process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
        self.address = self._process.stdout.readline().split()[-1]
        threading.Thread(target=lambda: self.lines.extend(line.strip() for line in self._process.stdout),
                         daemon=True).start()

    def stop(self) -> None:
        self._process.kill()
        self._process.wait(10)


def for_a_pi(program: str) -> tuple[str, ...]:
    return sys.executable, "-u", str(BOARDS / program), "--simulate-pins", "--host", "127.0.0.1", "--port", "0"


def on_a_pi(program: str):
    running = Program(*for_a_pi(program))
    yield running
    running.stop()


@pytest.fixture(scope="module")
def pi():
    yield from on_a_pi("text_board.py")


@contextlib.contextmanager
def link(name: str, address: str):
    profile = load_io_profile(BOARDS / f"{name}.yaml")
    link = open_link(profile, lambda: TcpStream(address, default_port=1), clock=steady)
    link.open()
    try:
        yield link
    finally:
        link.close()


def values(link: BoardLink) -> dict[str, object]:
    return {name: reading.value for index in range(len(link.polls)) for name, reading in link.poll(index).items()}


SAFE = {"dut_power": "off", "fan": 100.0, "t_board": 24.6, "lid": "closed"}


def talks_as_its_file_says(name: str, address: str) -> None:
    with link(name, address) as board:
        assert values(board) == SAFE
        board.keepalive(5000)
        board.set("dut_power", "on")
        board.set("fan", 40.0)
        assert values(board) == {**SAFE, "dut_power": "on", "fan": 40.0}
        for wrong in ("K1 2", "FAN 101", "FAN", "K1 1 1", "ALIVE 0", "x" * 200):
            board._write(wrong)
            with pytest.raises(ExchangeFailed, match="the board said"):
                board._reply(board.profile.outputs["fan"].exchange, 1.0)
        assert values(board) == {**SAFE, "dut_power": "on", "fan": 40.0}
        board.set("dut_power", "off")
        board.set("fan", 100.0)
        board.keepalive(1)                      # (its timer has run out for the next one)
        time.sleep(0.1)


def goes_safe_by_itself(name: str, address: str) -> None:
    with link(name, address) as board:
        stays_safe_without_its_timer(board)
        board.keepalive(300)
        board.set("dut_power", "on")
        time.sleep(0.1)
        assert values(board)["dut_power"] == "on"
        time.sleep(0.4)
        assert values(board) == SAFE
        stays_safe_without_its_timer(board)     # a command that comes late


def stays_safe_without_its_timer(board: TextLink) -> None:
    for output, value in (("dut_power", "on"), ("fan", 40.0)):
        with pytest.raises(ExchangeFailed, match="ALIVE"):
            board.set(output, value)
        board.set(output, SAFE[output])         # what is safe can always be set
    assert values(board) == SAFE


def test_the_pi_talks_as_its_file_says(pi):
    talks_as_its_file_says("pi-text", pi.address)


def test_the_pi_goes_safe_by_itself(pi):
    goes_safe_by_itself("pi-text", pi.address)


def test_the_pi_goes_safe_after_its_connection_is_gone(pi):
    with link("pi-text", pi.address) as board:
        pi.lines.clear()
        board.keepalive(300)
        board.set("dut_power", "on")
    time.sleep(0.6)
    assert pi.lines == ["LED on", "LED off"]


def test_the_pi_answers_the_newest_connection(pi):
    """A cable that was pulled leaves a connection behind that looks alive for a long time."""
    host, port = pi.address.split(":")
    with socket.create_connection((host, int(port))) as dead:
        dead.sendall(b"ID?\n")
        assert dead.recv(100) == b"pi-text\n"
        with link("pi-text", pi.address) as board:
            assert values(board) == SAFE


def test_io_try_with_the_pi(pi):
    r = CliRunner().invoke(main, ["io", "try", str(BOARDS / "pi-text.yaml"), pi.address])
    assert r.exit_code == 0, r.output
    assert "dut_power = off    fan = 100 %    t_board = 24.6 degC    lid = closed" in r.output


def test_another_board_is_noticed(pi):
    profile = load_io_profile(BOARDS / "mega-text.yaml")
    board = TextLink(profile, lambda: TcpStream(pi.address, default_port=1), clock=steady)
    with pytest.raises(InstrumentMismatch, match="pi-text"):
        board.open()


# ---- a sketch, as a program for this PC ----------------------------------------------------------------------------
def compiled(folder: Path, sketch: str, *options: str) -> str:
    compiler = shutil.which("g++")
    if compiler is None or sys.platform == "win32":
        pytest.skip("needs g++ on Linux")
    subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror", f"-I{Path(__file__).parent / 'arduino'}",
                    *options, "-x", "c++", str(BOARDS / sketch / f"{sketch}.ino"), "-o", str(folder / sketch)], check=True)
    return str(folder / sketch)


@pytest.fixture(scope="module", params=["mega-text", "nucleo-text"])
def sketch(request, tmp_path_factory):
    options = ["-DARDUINO_ARCH_AVR"] if request.param.startswith("mega") else []
    running = Program(compiled(tmp_path_factory.mktemp("sketch"), "text_board", *options))
    yield request.param, running
    running.stop()


def test_the_sketch_talks_as_its_file_says(sketch):
    talks_as_its_file_says(sketch[0], sketch[1].address)


def test_the_sketch_goes_safe_by_itself(sketch):
    goes_safe_by_itself(sketch[0], sketch[1].address)


# ---- the same as Modbus modules --------------------------------------------------------------------------------------
@pytest.fixture(scope="module", params=["pi-modbus", "mega-modbus"])
def module(request, tmp_path_factory):
    running = Program(*for_a_pi("modbus_board.py") if request.param == "pi-modbus" else
                      [compiled(tmp_path_factory.mktemp("sketch"), "modbus_board")])
    yield request.param, running
    running.stop()


def of_a_module(link: BoardLink) -> dict[str, object]:
    found = values(link)
    assert 0 <= found.pop("uptime") < 1000
    return found


def test_a_module_talks_as_its_file_says(module):
    with link(module[0], module[1].address) as board:
        assert of_a_module(board) == SAFE
        board.set("dut_power", "on")
        board.set("fan", 40.0)
        assert of_a_module(board) == {**SAFE, "dut_power": "on", "fan": 40.0}
        for pdu, why in ((modbus.read_registers(5, 1), "no such place"), (modbus.read_registers(4, 2), "no such place"),
                         (modbus.read_coils(1, 1), "no such place"), (modbus.write_coil(1, True), "no such place"),
                         (modbus.write_register(5, 1), "no such place"), (modbus.write_register(100, 1), "no such place"),
                         (modbus.write_register(4, 101), "illegal data value"), (modbus.read_registers(4, 0), "illegal data value"),
                         (modbus.read_registers(4, 0xFFFF), "illegal data value"), (modbus.write_registers(4, [1]), "function"),
                         (b"\x03\x00", "illegal data value"),
                         (b"\x05\x00\x00\x12\x34", "illegal data value")):
            with pytest.raises(ExchangeFailed, match=why) as e:
                board._ask(1, pdu, b"", 0, "such place", "", "")
            assert e.value.kind == "refused", pdu
        assert of_a_module(board) == {**SAFE, "dut_power": "on", "fan": 40.0}
        board.set("dut_power", "off")
        board.set("fan", 100.0)


def test_a_module_goes_safe_by_itself(module):
    """Any message starts its timer again, also one that only asks."""
    with link(module[0], module[1].address) as board:
        board.set("dut_power", "on")
        board.set("fan", 40.0)
        for _ in range(2):
            time.sleep(1.3)
            assert of_a_module(board) == {**SAFE, "dut_power": "on", "fan": 40.0}
        module[1].lines.clear()
        time.sleep(2.2)
        assert module[1].lines == ["LED off"]
        assert of_a_module(board) == SAFE


def test_what_is_not_for_a_module_does_nothing_and_does_not_keep_it_on(module):
    """On a serial line: noise, half a message, a wrong checksum, another module."""
    if module[0] != "mega-modbus":
        pytest.skip("only on a serial line")
    on = modbus.rtu(1, modbus.write_coil(0, True))
    with link(module[0], module[1].address) as board:
        for data in (on[:-1] + bytes([on[-1] ^ 1]), on[:5], b"\0" + on, on + on, bytes(300),
                     modbus.rtu(2, modbus.write_coil(0, True))):
            board._stream.write(data)
            assert board._stream.read(0.1) == b"", data
        board._stream.write(modbus.rtu(1, b"\x2b\x0e\x01\x00"))       # (a function that MetriDeck does not use)
        assert board._stream.read(0.5) == modbus.rtu(1, b"\xab\x01")
        assert of_a_module(board) == SAFE
        board.set("dut_power", "on")
        end = steady() + 2.2
        while steady() < end:
            board._stream.write(modbus.rtu(2, modbus.read_coils(0, 1)))
            time.sleep(0.1)
        assert of_a_module(board) == SAFE


@pytest.fixture(scope="module")
def pi_module():
    yield from on_a_pi("modbus_board.py")


def test_a_module_on_the_network_answers_the_newest_connection(pi_module):
    host, port = pi_module.address.split(":")
    with socket.create_connection((host, int(port))) as dead:
        dead.sendall(b"\0\1\0\0\0\6\1" + modbus.read_registers(100, 1))
        assert dead.recv(100)
        with link("pi-modbus", pi_module.address) as board:
            assert of_a_module(board) == SAFE


def test_a_module_on_the_network_hangs_up_on_what_is_no_modbus(pi_module):
    host, port = pi_module.address.split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"GET / HTTP/1.1\r\n\r\n")
        with contextlib.suppress(ConnectionError):
            assert sock.recv(100) == b""
    with link("pi-modbus", pi_module.address) as board:
        assert of_a_module(board) == SAFE


def test_io_try_with_a_module(pi_module):
    r = CliRunner().invoke(main, ["io", "try", str(BOARDS / "pi-modbus.yaml"), pi_module.address])
    assert r.exit_code == 0, r.output
    assert "dut_power = off    fan = 100 %    t_board = 24.6 degC    uptime = " in r.output
