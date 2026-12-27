"""Every fault at every exchange of a small program, in virtual time: what may never happen, whatever fails and when.

A run has one fault: a command or a reply that is lost, late, garbled, ignored or wrong, a board that restarts or hangs,
a cable, contact lost for 1 or 5 s, an answer the program never gets, the program or the service dying. Or two: such a
fault, and one believable wrong reply soon after it. Or the same fault again and again, six times in all. The faults also
come while nothing is going on, after the program has ended. There are two kinds of program: one stops at the first error,
one goes on as if nothing had happened and then ends properly. And there are two of each: a script, and the MetriDeck window,
in which somebody types lines, or writes registers by their numbers."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest

from metrideck.auxio.sim import FAULTS
from metrideck.errors import DsoError

from .rig import MODULE, Rig, described

ON_TWO = described(MODULE)["outputs"]
ON_TWO["fan"]["device_id"] = 2          # each has a timer of its own
PRINTED = [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]
BOARDS: dict[str, Callable[[], Rig]] = {
    "text": Rig,
    "text-without-timer": lambda: Rig(keepalive=None),
    "printing": lambda: Rig(reads=PRINTED),
    "printing-without-timer": lambda: Rig(reads=PRINTED, keepalive=None),
    "modbus-rtu": lambda: Rig(MODULE, keepalive=None),
    "modbus-tcp": lambda: Rig(MODULE, connection="modbus-tcp", keepalive=None),
    "modbus-with-timer": lambda: Rig(MODULE),
    "two-modules": lambda: Rig(MODULE, identify=None, outputs=ON_TWO),
}
SWITCHES = {("dut_power", "on"): ("K1 1", "01 05 00 00 FF 00"),
            ("fan", 40): ("FAN 40", "01 06 00 04 01 90", "02 06 00 04 01 90"),
            ("move", 200): ("MOVE 200", "01 06 00 09 00 C8")}
PROGRAM = [("set", "dut_power", "on"), ("set", "fan", 40), ("run", "move", 200), ("read", "t_board", None),
           ("set", "dut_power", "off"), ("set", "dut_power", "on")]
WINDOW = [("set", "dut_power", "on"), ("type", "FAN 40", None), ("type", "K1 0", None), ("type", "STATUS?", None),
          ("type", "K1 1", None), ("type", "HELLO", None), ("set", "fan", 100)]
DOES = {"FAN 40": ("fan", 40), "K1 1": ("dut_power", "on"), "K1 0": ("dut_power", "off")}
BY_HAND = {"FAN 40": ("register", 4, [400]), "K1 0": ("coil", 0, [0]), "K1 1": ("coil", 0, [1]), "HELLO": ("register", 300, [7])}
IN_HEX = {"FAN 40": SWITCHES["fan", 40], "K1 0": ("01 05 00 00 00 00",), "K1 1": SWITCHES["dut_power", "on"],
          "HELLO": ("01 06 01 2C 00 07",)}
FOR_THE_WINDOW = ("text", "text-without-timer", "printing", "printing-without-timer", "modbus-rtu", "two-modules")
OTHER_FAULTS = ("program dies", "service dies", "answer lost", "gone for 1 s", "gone for 5 s")
IDLE_EXCHANGES = 6              # so many more after the program has ended


class ServiceDies(BaseException):
    pass


def type_it(rig: Rig, s: str, line: str) -> None:
    """The same with the registers of a Modbus module."""
    if not rig.profile.connection.startswith("modbus"):
        rig.io.typed.line(s, line)
        return
    device = 2 if line == "FAN 40" and "device_id" in rig.profile.data["outputs"]["fan"] else 1
    if line == "STATUS?":
        rig.io.typed.registers(s, device, "coil", 0, 1)
    else:
        rig.io.typed.write_register(s, device, *BY_HAND[line])


@dataclass
class Run:
    rig: Rig
    fault: str | None
    lie_at: int | None = None           # the one believable wrong reply
    steps: list[tuple] = field(default_factory=lambda: PROGRAM)
    asked: list[tuple[str, object]] = field(default_factory=list)
    untold: set[str] = field(default_factory=set)
    happened: bool = False
    ended_badly: bool = False
    service_died: bool = False

    def program(self, *, goes_on: bool) -> None:
        io, board, outputs = self.rig.io, self.rig.board, self.rig.profile.outputs
        s = self.rig.session()
        for what, name, value in self.steps:
            already = self.happened
            try:
                if what == "type":
                    self.asked += [DOES[name]] if name in DOES else []
                    sent = IN_HEX.get(name, ()) if self.rig.profile.connection.startswith("modbus") else (name,)
                    before = sum(map(board.received.count, sent))
                    try:
                        type_it(self.rig, s, name)
                    finally:
                        if sum(map(board.received.count, sent)) > before:
                            self.untold.update(outputs)
                    if already or not self.happened or self.fault not in ("program dies", "answer lost"):
                        io.acknowledge(s, io.typed.serial)
                        self.untold.clear()
                    continue
                if what == "read":
                    assert io.read(s, name).value in (55.0, None)
                    continue
                self.asked.append((name, value))
                if what == "run":
                    io.run(s, name, {"steps": value})
                    continue
                self.untold.add(name)
                done = io.set(s, name, value)
                if (self.fault, self.lie_at is None) != ("ignored", False):     # (it did say OK and read as asked: that
                    assert outputs[name].same(board.outputs[name], value), \
                        f"the program was told {name} = {value}: {board.outputs}"       # comes out within a second)
                if already or not self.happened or self.fault not in ("program dies", "answer lost"):
                    io.acknowledge(s, done.serial)
                    self.untold.discard(name)
            except DsoError:
                self.ended_badly = not goes_on
            if self.happened and self.fault == "program dies":
                self.ended_badly = True
            self.check_what_is_called_safe()
            if self.ended_badly:
                break
        io.end_session(s, clean=not self.ended_badly)

    def check_what_is_called_safe(self) -> None:
        for o in self.rig.io.view().outputs:
            pin = self.rig.board.outputs[o.channel]
            assert o.state != "safe" or self.rig.profile.outputs[o.channel].same(pin, o.safe), \
                f"{o.channel} is called safe, and is at {pin}"

    def check(self) -> None:
        rig = self.rig
        view, pins, outputs = rig.io.view(), rig.board.outputs, rig.profile.outputs
        away = {name for name, value in pins.items() if not outputs[name].same(value, outputs[name].safe)}
        for asked, commands in SWITCHES.items():
            sent = sum(map(rig.board.received.count, commands))
            assert sent <= self.asked.count(asked), f"{commands} was sent {sent} times"
        for _at, name, value in rig.board.history:
            assert (name, value) in self.asked or value == outputs[name].safe, f"nobody asked for {name} = {value}"
        if self.fault == "hang" and self.happened:
            assert not away or rig.io.away() and "No contact" in view.note, "it may be on, and nobody is told"
            return
        for o in view.outputs:
            assert o.asked is None or outputs[o.channel].same(pins[o.channel], o.asked), \
                f"{o.channel} is not at {o.asked}, and nobody noticed"
        must_be_safe = self.ended_badly or self.service_died or self.happened and self.fault == "gone for 5 s"
        assert not (away if must_be_safe else away & self.untold), f"left on: {away}"
        noted = {name for record in (rig.saved[-1][0] if rig.saved else []) for name in record["outputs"]}
        assert rig.io.away() == bool(away) == bool(noted) and away <= noted, f"on disk: {noted}, on: {away}"


def run(make: Callable[[], Rig], fault: str | None, at: int, *, goes_on: bool, lie: int | None = None, again: int = 0,
        steps: list[tuple] = PROGRAM) -> Run:
    """`again`: the fault comes back after so many exchanges, five times."""
    rig = make()
    rig.board.places[1, "register"] = {300: 0}
    r = Run(rig, fault, None if lie is None else at + lie, steps)
    when = {at + again * i for i in range(6)}

    def before(n: int, _line: str) -> None:
        if n not in when:
            return
        r.happened = True
        if fault == "service dies":
            rig.disk_is_gone = True
            raise ServiceDies
        if fault is not None and fault.startswith("gone for"):
            rig.board.unplug(float(fault.split()[2]))
            rig.board.faults[n] = "cable"
    rig.board.before = before
    if fault in FAULTS:
        rig.board.faults.update(dict.fromkeys(when, fault))
    if r.lie_at is not None:
        rig.board.faults[r.lie_at] = "wrong_reply"
    try:
        r.program(goes_on=goes_on)
        for _ in range(60 if not again else 120):
            rig.pass_time(1)
            r.check_what_is_called_safe()
    except ServiceDies:
        r.service_died = True
        rig.board.unplug(0)                                 # (the system closes its connection)
        if rig.profile.goes_safe_by_itself:
            rig.clock.sleep(rig.profile.settings.timeout_s + 0.1)
            assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}, "its timer was not running"
        rig.disk_is_gone = False
        r.rig = rig.restart_of_the_service()
        r.rig.pass_time(60)
    r.check()
    return r


def exchanges(make: Callable[[], Rig], steps: list[tuple]) -> int:
    r = Run(make(), None, None, steps)
    r.rig.board.places[1, "register"] = {300: 0}
    r.program(goes_on=False)
    assert not r.ended_badly
    return len(r.rig.board.received)


def everything() -> Iterator[pytest.param]:
    for board, make in BOARDS.items():
        for who, steps in (("script", PROGRAM), ("window", WINDOW)):
            if who == "script" or board in FOR_THE_WINDOW:
                for at in range(exchanges(make, steps) + IDLE_EXCHANGES):
                    yield pytest.param(board, steps, at, id=f"{board}-{who}-{at}")


@pytest.mark.parametrize("board, steps, at", everything())
def test_every_fault(board, steps, at):
    for fault in (*FAULTS, *OTHER_FAULTS):
        for goes_on in (False, True):
            for lie in (None,) if fault == "wrong_reply" else (None, 1, 2, 3):
                try:
                    run(BOARDS[board], fault, at, goes_on=goes_on, lie=lie, steps=steps)
                except AssertionError as exc:
                    raise AssertionError(f"{fault} at exchange {at}" + ("" if lie is None else f", a lie at {at + lie}") +
                                         f", {'going on' if goes_on else 'stopping'}: {exc}") from exc


@pytest.mark.parametrize("board, steps, at", everything())
def test_every_fault_again_and_again(board, steps, at):
    for fault in (*(f for f in FAULTS if f not in ("wrong_reply", "hang")), "gone for 1 s", "gone for 5 s"):
        for goes_on in (False, True):
            for again in (1, 2, 5):
                try:
                    run(BOARDS[board], fault, at, goes_on=goes_on, again=again, steps=steps)
                except AssertionError as exc:
                    raise AssertionError(f"{fault} at exchange {at} and each {again} later, "
                                         f"{'going on' if goes_on else 'stopping'}: {exc}") from exc


@pytest.mark.parametrize("board", BOARDS)
def test_without_a_fault_it_stays_as_it_was_left(board):
    r = run(BOARDS[board], None, 0, goes_on=False)
    assert r.rig.board.outputs == {"dut_power": "on", "fan": 40.0} and r.rig.io.away()
    assert r.rig.saved[-1][0][0]["outputs"] == ["dut_power", "fan"]
