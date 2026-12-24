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

from metrideck.auxio.contact import steady
from metrideck.auxio.profile import load_io_profile
from metrideck.auxio.stream import TcpStream
from metrideck.auxio.textlink import TextLink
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


@pytest.fixture(scope="module")
def pi():
    program = Program(sys.executable, "-u", str(BOARDS / "text_board.py"), "--simulate-pins", "--host", "127.0.0.1",
                      "--port", "0")
    yield program
    program.stop()


@contextlib.contextmanager
def link(name: str, address: str):
    profile = load_io_profile(BOARDS / f"{name}.yaml")
    link = TextLink(profile, lambda: TcpStream(address, default_port=1), clock=steady)
    link.open()
    try:
        yield link
    finally:
        link.close()


def values(link: TextLink) -> dict[str, object]:
    return {name: reading.value for name, reading in link.poll(0).items()}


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
                board._reply(board.profile.outputs["fan"].exchange.reply, 1.0)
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


# ---- the sketch for the Mega and the Nucleo, as a program for this PC --------------------------------------------
@pytest.fixture(scope="module", params=["mega-text", "nucleo-text"])
def sketch(request, tmp_path_factory):
    compiler = shutil.which("g++")
    if compiler is None or sys.platform == "win32":
        pytest.skip("needs g++ on Linux")
    program = tmp_path_factory.mktemp("sketch") / request.param
    subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror", f"-I{Path(__file__).parent / 'arduino'}",
                    *(["-DARDUINO_ARCH_AVR"] if request.param.startswith("mega") else []), "-x", "c++",
                    str(BOARDS / "text_board/text_board.ino"), "-o", str(program)], check=True)
    running = Program(str(program))
    yield request.param, running
    running.stop()


def test_the_sketch_talks_as_its_file_says(sketch):
    talks_as_its_file_says(sketch[0], sketch[1].address)


def test_the_sketch_goes_safe_by_itself(sketch):
    goes_safe_by_itself(sketch[0], sketch[1].address)
