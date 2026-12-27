"""The whole controller in real time against the programs under `tools/io_boards`: the ones for the Pi, and, on Linux, the
two sketches, compiled. In between is a cable that loses, delays, damages and cuts off what passes. No simulated board of
MetriDeck takes part, so a mistake that is in both the controller and its simulator would show here.

What the LED does is the truth. As everywhere: what is said to be safe is safe; an LED that nobody can be sure of goes off,
from here or by the program's own timer; and once the cable is whole again, everything works.

All of this is waiting, so everything that is tried with one program is tried at the same time, each with a program and a
controller of its own. `METRIDECK_RANDOM_CABLES`: how many cables with many faults (default: 3 for each program)."""
from __future__ import annotations

import contextlib
import os
import random
import select
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest

from metrideck.auxio.contact import steady
from metrideck.auxio.controller import IoController
from metrideck.auxio.link import open_link
from metrideck.auxio.profile import load_io_profile
from metrideck.auxio.stream import TcpStream
from metrideck.errors import DsoError

from .test_board_programs import BOARDS, Program, compiled, for_a_pi

TIMEOUT_S = 2.0                 # in all of the files, and in the two Modbus programs
A_ROUND_S = 1.5                 # noticing it, a few messages, and what this PC may need for them
PRINTED_S = 2.0                 # what the program prints is read here so much later at most, on a busy PC


# ---- the cable -------------------------------------------------------------------------------------------------------
def whole(_to_board: bool, data: bytes) -> list[tuple[float, bytes]]:
    return [(0.0, data)]


def cut(_to_board: bool, _data: bytes) -> list[tuple[float, bytes]]:
    return []


def no_answers(to_board: bool, data: bytes) -> list[tuple[float, bytes]]:
    return [(0.0, data)] if to_board else []


def no_questions(to_board: bool, data: bytes) -> list[tuple[float, bytes]]:
    return [] if to_board else [(0.0, data)]


def bad(r: random.Random) -> Callable[[bool, bytes], list[tuple[float, bytes]]]:
    """About every fourth message is lost, late, damaged, in two parts, or there twice."""
    def passes(_to_board: bool, data: bytes) -> list[tuple[float, bytes]]:
        kind, at = r.choice(["lost", "late", "damaged", "parts", "twice", *["whole"] * 15]), r.randrange(len(data))
        return {"lost": [], "late": [(r.uniform(0.1, 1.5), data)], "parts": [(0.0, data[:at]), (r.uniform(0, 0.2), data[at:])],
                "damaged": [(0.0, data[:at] + bytes([data[at] ^ 1 << r.randrange(8)]) + data[at + 1:])],
                "twice": [(0.0, data), (0.05, data)], "whole": [(0.0, data)]}[kind]
    return passes


class Cable:
    """`passes(to_board, data)` says what arrives of a message, and when. A cable does not change the order."""

    def __init__(self, address: str) -> None:
        self.passes: Callable[[bool, bytes], list[tuple[float, bytes]]] = whole
        self.pulled = self._over = False            # `pulled`: both ends notice it, and nobody can connect
        host, port = address.split(":")
        self._board, self._listener = (host, int(port)), socket.create_server(("127.0.0.1", 0))
        self.address = "%s:%d" % self._listener.getsockname()[:2]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        ends: list[socket.socket] = []              # MetriDeck's, the board's
        coming: list[tuple[float, socket.socket, bytes]] = []
        while not self._over:
            next_at = min((at for at, _to, _part in coming), default=steady() + 0.02)
            try:
                ready = select.select([self._listener, *ends], [], [], max(0.0, next_at - steady()))[0]
                if self._listener in ready:
                    new = self._listener.accept()[0]
                    for end in ends:
                        end.close()
                    ends, coming, ready = [new, socket.create_connection(self._board)], [], []
                if self.pulled:
                    raise ConnectionError
                for end in ready:
                    if not (data := end.recv(4096)):
                        raise ConnectionError
                    to_board = end is ends[0]
                    for after, part in self.passes(to_board, data):
                        last = max((at for at, to, _ in coming if to is ends[to_board]), default=0.0)
                        coming.append((max(last, steady() + after), ends[to_board], part))
                while (due := next((n for n, (at, _to, _part) in enumerate(coming) if at <= steady()), None)) is not None:
                    _at, to, part = coming.pop(due)
                    to.sendall(part)
            except OSError:
                for end in ends:
                    end.close()
                ends, coming = [], []
        for one in (*ends, self._listener):
            one.close()

    def stop(self) -> None:
        self._over = True
        self._thread.join(5)


# ---- the bench -------------------------------------------------------------------------------------------------------
class Bench:
    def __init__(self, name: str, program: Program) -> None:
        self.program, self.cable = program, Cable(program.address)
        profile = load_io_profile(BOARDS / f"{name}.yaml")
        self.io = IoController(
            profile, lambda: open_link(profile, lambda: TcpStream(self.cable.address, default_port=1), clock=steady),
            instrument_id="fixture")

    @property
    def led(self) -> str:
        return self.program.lines[-1].removeprefix("LED ") if self.program.lines else "off"

    def switched_on(self) -> str:
        s = self.io.open_session("script")
        assert self.io.set(s, "dut_power", "on").output.value == "on"
        self.until(lambda: self.led == "on", PRINTED_S)
        return s

    def until(self, is_so: Callable[[], bool], within: float) -> float:
        """How long it has taken."""
        begun = steady()
        while not is_so():
            assert steady() - begun < within, (self.led, self.io.view())
            time.sleep(0.005)
        return steady() - begun

    def works_again(self) -> None:
        """Somebody comes, unlocks it if need be, and switches the LED on, which stays on, and off."""
        s, end = self.io.open_session("the next one"), steady() + 20
        while True:
            try:
                if self.io.view().latched:
                    self.io.rearm(s, self.io.view().stop_revision)
                self.io.set(s, "dut_power", "on")
                break
            except DsoError:
                assert steady() < end, self.io.view()
                time.sleep(0.1)
        self.until(lambda: self.led == "on", PRINTED_S)
        begun = len(self.program.lines)
        time.sleep(1.5 * TIMEOUT_S)
        assert self.led == "on" and len(self.program.lines) == begun, self.io.view()
        assert self.io.set(s, "dut_power", "off").output.value == "off"
        self.until(lambda: self.led == "off", PRINTED_S)

    def stop(self) -> None:
        self.io.close()
        self.cable.stop()
        self.program.stop()


# ---- one fault, for good ---------------------------------------------------------------------------------------------
def everything_is_well(bench: Bench) -> None:
    s = bench.switched_on()
    time.sleep(3 * TIMEOUT_S)
    assert bench.program.lines == ["LED on"] and bench.io.view().controller == s
    assert bench.io.view().output("dut_power").state == "away" and not bench.io.view().error_count
    bench.io.end_session(s, clean=True)
    bench.until(lambda: bench.led == "off", 1.0)


def a_fault_that_stays(fault: Callable, within: float, bench: Bench) -> None:
    """Without questions the program's own timer switches off. If only the answers are missing, MetriDeck does it, or stops
    feeding that timer."""
    bench.switched_on()
    bench.cable.passes = fault
    bench.until(lambda: bench.led == "off", within + A_ROUND_S)
    bench.until(lambda: bench.io.view().contact == "lost", TIMEOUT_S + A_ROUND_S)
    assert bench.io.view().output("dut_power").state != "safe" and bench.io.view().controller is None
    bench.cable.passes = whole
    bench.works_again()


def the_cable_is_pulled(bench: Bench) -> None:
    bench.switched_on()
    bench.cable.pulled = True
    bench.until(lambda: bench.led == "off", TIMEOUT_S + A_ROUND_S)
    time.sleep(1)
    bench.cable.pulled = False
    bench.until(lambda: bench.io.view().output("dut_power").state == "safe", 10)
    bench.works_again()


def safe_state_and_a_cable_that_is_cut_right_then(bench: Bench) -> None:
    bench.switched_on()
    bench.cable.passes = cut
    assert {result.outcome for result in bench.io.safe_state("a test").results} == {"failed"}
    bench.until(lambda: bench.led == "off", TIMEOUT_S + A_ROUND_S)
    bench.cable.passes = whole
    bench.until(lambda: bench.io.view().output("dut_power").state == "safe", 10)
    bench.works_again()


# ---- many faults, one after the other ----------------------------------------------------------------------------------
def many_faults(seed: int, bench: Bench) -> None:
    r = random.Random(seed)
    wrong_since, over, wrong = None, threading.Event(), []

    def watch() -> None:
        """What is said to be safe is safe. (Two answers that come late may say what was true a moment ago.)"""
        nonlocal wrong_since
        while not over.wait(0.01):
            said_safe = bench.io.view().output("dut_power").state == "safe"
            wrong_since = (wrong_since or steady()) if said_safe and bench.led == "on" else None
            if wrong_since is not None and steady() - wrong_since > TIMEOUT_S:
                wrong.append((bench.program.lines[-3:], bench.io.view()))
    watching = threading.Thread(target=watch, daemon=True)
    watching.start()
    s, end = bench.io.open_session("script"), steady() + 15
    while steady() < end:
        bench.cable.passes = r.choice([whole, whole, *[bad(r)] * 5, no_answers, no_questions, cut])
        bench.cable.pulled = r.random() < 0.1
        until = steady() + r.uniform(0.2, 2.5)
        while steady() < until:
            with contextlib.suppress(DsoError):
                if bench.io.view().latched:
                    bench.io.rearm(s, bench.io.view().stop_revision)
                what = r.choice(["on", "on", "off", "fan", "read", "safe", "new", "typed"])
                if what in ("on", "off"):
                    bench.io.set(s, "dut_power", what)
                elif what == "fan":
                    bench.io.set(s, "fan", r.randrange(101))
                elif what == "read":
                    bench.io.refresh(s)
                elif what == "safe":
                    bench.io.safe_state("a test")
                elif what == "typed":
                    if "modbus" not in bench.io.profile.connection:
                        bench.io.typed.line(s, r.choice(["K1 1", "K1 1", "K1 0", "STATUS?", "ID?", "what?"]))
                    elif r.random() < 0.7:
                        bench.io.typed.write_register(s, *r.choice([(1, "coil", 0, [1]), (1, "coil", 0, [0]), (7, "coil", 0, [1])]))
                    else:
                        bench.io.typed.registers(s, r.choice([1, 7]), "coil", 0, r.choice([1, 9]))
                else:
                    bench.io.end_session(s, clean=r.random() < 0.5)
                    s = bench.io.open_session("script")
            time.sleep(r.choice([0.0, 0.05, 0.3]))
    bench.cable.passes, bench.cable.pulled = no_answers, False      # nobody can be sure of it any more
    bench.until(lambda: bench.led == "off", 2 * TIMEOUT_S + A_ROUND_S)
    bench.cable.passes = whole
    bench.io.end_session(s, clean=False)
    bench.works_again()
    over.set()
    watching.join()
    assert not wrong, wrong[0]


# ---- all of it ---------------------------------------------------------------------------------------------------------
TRIED = {"everything is well": everything_is_well, "cut": partial(a_fault_that_stays, cut, TIMEOUT_S),
         "no questions": partial(a_fault_that_stays, no_questions, TIMEOUT_S),
         "no answers": partial(a_fault_that_stays, no_answers, 2 * TIMEOUT_S), "pulled": the_cable_is_pulled,
         "safe state": safe_state_and_a_cable_that_is_cut_right_then,
         **{f"many faults {n}": partial(many_faults, n) for n in range(int(os.environ.get("METRIDECK_RANDOM_CABLES", 3)))}}
PROGRAMS = {
    "pi-text": lambda _folder: for_a_pi("text_board.py"), "pi-modbus": lambda _folder: for_a_pi("modbus_board.py"),
    "mega-text": lambda folder: [compiled(folder, "text_board", "-DARDUINO_ARCH_AVR")],
    "nucleo-text": lambda folder: [compiled(folder, "text_board")],
    "mega-modbus": lambda folder: [compiled(folder, "modbus_board")]}


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_program_and_everything_that_can_happen_to_its_cable(name, tmp_path):
    command = PROGRAMS[name](tmp_path)

    def run(what: Callable[[Bench], None]) -> None:
        bench = Bench(name, Program(*command))
        try:
            what(bench)
        finally:
            bench.stop()
    with ThreadPoolExecutor(16) as pool:
        done = {what: pool.submit(run, tried) for what, tried in TRIED.items()}
    failed = {what: error for what, future in done.items() if (error := future.exception()) is not None}
    if failed:
        why = "\n".join(f"{what}: {type(error).__name__}: {error}" for what, error in failed.items())
        raise AssertionError(f"{name}: {', '.join(failed)}\n{why}") from next(iter(failed.values()))
