"""Modbus: MetriDeck does the whole transaction, and never takes one answer for another."""
from __future__ import annotations

import asyncio
import contextlib
import math
import threading

import pytest
import yaml

from metrideck.auxio.modbus import (ModbusLink, _rtu_message, crc16, decode, encode, frame_gap_s, read_coils, read_registers, rtu,
                                    write_coil, write_register, write_registers)
from metrideck.auxio.profile import Address
from metrideck.auxio.sim import VirtualClock
from metrideck.auxio.stream import TcpStream
from metrideck.errors import ExchangeFailed, InstrumentMismatch, Interrupted

from .rig import MODBUS, ScriptedModule, described, profile


def hexed(data: bytes) -> str:
    return data.hex(" ").upper()


def coils(*bits: int, device: int = 1, function: int = 1) -> bytes:
    data = sum(bit << n for n, bit in enumerate(bits)).to_bytes((len(bits) + 7) // 8, "little")
    return rtu(device, bytes([function, len(data)]) + data)


def registers(*words: int, device: int = 1, function: int = 3) -> bytes:
    return rtu(device, bytes([function, 2 * len(words)]) + b"".join(w.to_bytes(2, "big") for w in words))


def refusal(function: int, code: int, device: int = 1) -> bytes:
    return rtu(device, bytes([function | 0x80, code]))


READ_K1, READ_HEATER = rtu(1, read_coils(0, 1)), rtu(1, read_registers(4, 1))
K1_ON, K1_OFF = rtu(1, write_coil(0, True)), rtu(1, write_coil(0, False))


# ---- messages ------------------------------------------------------------------------------------------------
def test_messages_as_the_standard_has_them():
    assert crc16(b"123456789") == 0x4B37
    assert rtu(1, read_coils(0, 1)) == bytes.fromhex("01 01 00 00 00 01 FD CA")
    assert rtu(1, write_coil(0, True)) == bytes.fromhex("01 05 00 00 FF 00 8C 3A")
    assert rtu(1, write_register(4, 400)) == bytes.fromhex("01 06 00 04 01 90 C9 F7")
    assert write_registers(1, [0x000A, 0x0102]) == bytes.fromhex("10 00 01 00 02 04 00 0A 01 02")
    assert frame_gap_s(9600) == pytest.approx(0.0040, abs=2e-4) and frame_gap_s(115200) == 0.00175


@pytest.mark.parametrize("type_, order, value, words", [
    ("int16", "big", -40.0, [0xFFD8]), ("uint16", "big", 65535.0, [0xFFFF]), ("uint32", "big", 65536.0, [1, 0]),
    ("uint32", "little", 65536.0, [0, 1]), ("int32", "big", -2.0, [0xFFFF, 0xFFFE]), ("float32", "big", 1.0, [0x3F80, 0])])
def test_values_in_registers(type_, order, value, words):
    a = Address("register", 0, type_, order, 1.0, 0.0, None)
    assert encode(value, a) == words and decode(words, a) == value


def test_scale_and_offset():
    tenths = Address("register", 0, "int16", "big", 0.1, 0.0, None)
    assert encode(40.0, tenths) == [400] and decode([246], tenths) == 24.6 and decode([0xFFFF], tenths) == -0.1
    kelvin = Address("register", 0, "uint16", "big", 0.1, -273.1, None)
    assert encode(20.0, kelvin) == [2931] and decode([2931], kelvin) == 20.0
    assert math.isnan(decode([0x7FC0, 0], Address("register", 0, "float32")))


# ---- against another implementation ------------------------------------------------------------------------------
class PymodbusServer:
    """The module of the design's example, as `pymodbus` serves it, on a thread of its own."""

    def __init__(self, framing: str) -> None:
        from pymodbus.framer import FramerType
        from pymodbus.server import ModbusTcpServer
        from pymodbus.simulator import DataType, SimData, SimDevice

        self.framing = framing
        coils, contacts = ([SimData(0, values=[False] * 16, datatype=DataType.BITS)] for _ in range(2))
        holding, inputs = ([SimData(0, values=[0] * 10, datatype=DataType.REGISTERS)] for _ in range(2))
        module = SimDevice(1, simdata=(coils, contacts, holding, inputs))
        started, self.loop = threading.Event(), asyncio.new_event_loop()

        async def serve() -> None:
            self.server = ModbusTcpServer(module, address=("127.0.0.1", 0),
                                          framer=FramerType.SOCKET if framing == "tcp" else FramerType.RTU)
            await self.server.serve_forever(background=True)
            self.port = self.server.transport.sockets[0].getsockname()[1]
            started.set()
            await self.server.serving
        self.thread = threading.Thread(target=lambda: self.loop.run_until_complete(serve()), daemon=True)
        self.thread.start()
        assert started.wait(10)
        self.links: list[ModbusLink] = []

    def _ask(self, call):
        return asyncio.run_coroutine_threadsafe(call, self.loop).result(5)

    def coils(self, address: int, count: int = 1) -> list[bool]:
        return self._ask(self.server.async_getValues(1, 1, address, count))

    def registers(self, address: int, count: int = 1) -> list[int]:
        return self._ask(self.server.async_getValues(1, 3, address, count))

    def set_input_register(self, address: int, value: int) -> None:
        self._ask(self.server.async_setValues(1, 4, address, [value]))

    def link(self, text: str) -> ModbusLink:
        link = ModbusLink(profile(text), lambda: TcpStream(f"127.0.0.1:{self.port}", default_port=502),
                          framing=self.framing)
        link.open()
        self.links.append(link)
        return link

    def close(self) -> None:
        for link in self.links:
            link.close()
        self._ask(self.server.shutdown())
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def pymodbus_server():
    pytest.importorskip("pymodbus")
    servers = []

    def make(framing: str) -> PymodbusServer:
        servers.append(PymodbusServer(framing))
        return servers[-1]
    yield make
    for server in servers:
        server.close()


@pytest.mark.parametrize("framing", ["tcp", "rtu"])
def test_against_another_implementation(pymodbus_server, framing):       # RTU messages over TCP: no serial port needed
    server = pymodbus_server(framing)
    link = server.link(MODBUS)
    link.set("dut_power", "on")
    link.set("heater", 40.0)
    assert server.coils(0) == [True] and server.registers(4) == [400]
    server.set_input_register(1, 246)
    readings = {name: r for i in range(len(link.polls)) for name, r in link.poll(i).items()}
    assert (readings["t_sink"].value, readings["heater"].value, readings["door"].fault) == (24.6, 40.0, None)
    assert readings["dut_power"].value == "on"
    with pytest.raises(ExchangeFailed, match=r"the module has no register 40 \(illegal data address\)") as e:
        server.link(MODBUS.replace("register: 4", "register: 40")).set("heater", 1.0)
    assert e.value.kind == "refused"


@pytest.mark.parametrize("framing", ["tcp", "rtu"])
def test_values_of_two_registers_against_another_implementation(pymodbus_server, framing):
    server = pymodbus_server(framing)
    data = described(MODBUS)
    data["outputs"]["heater"] = {"register": 2, "type": "float32", "word_order": "little", "min": 0, "max": 100, "safe": 0}
    link = server.link(yaml.safe_dump(data))
    link.set("heater", 12.5)
    assert server.registers(2, 2) == [0, 0x4148]
    assert link.poll(1)["heater"].value == 12.5


# ---- on a scripted module ------------------------------------------------------------------------------------
class Linked(ModbusLink):
    """A Modbus link on a scripted module, and what a test wants to see of both."""

    def __init__(self, described_board) -> None:
        self.time = VirtualClock()
        self.scripted = ScriptedModule(self.time, {hexed(READ_K1): [(0.01, coils(0))]})
        super().__init__(described_board, self.scripted.connect, clock=self.time, sleep=self.time.sleep)
        self.traced: list[tuple[str, str]] = []
        self.missed_ones: list[ExchangeFailed] = []
        self.trace = lambda way, text: self.traced.append((way, text))
        self.missed = self.missed_ones.append

    board = property(lambda self: self.scripted.board)
    sent = property(lambda self: self.scripted.sent)

    def says(self, question: bytes, *answers: tuple[float, bytes]) -> None:
        self.board[hexed(question)] = list(answers)


@pytest.fixture
def make_link():
    def make(text: str = MODBUS, *, min_poll_ms: float = 0, first: bytes = READ_K1, says: bytes = b"", **changes) -> Linked:
        link = Linked(profile(text, min_poll_ms=min_poll_ms, **changes))
        link.says(first, (0.01, says or coils(0)))
        link.open()
        link.sent.clear()
        return link
    return make


@pytest.fixture
def link(make_link):
    return make_link()


def test_no_two_messages_within_the_shortest_time_between_polls(make_link):
    """Also for `io try`, which has no controller. Whoever is in a hurry does not wait for it."""
    link = make_link(min_poll_ms=400)
    link.says(READ_K1)
    begun = link.time.now
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    link.says(K1_ON, (0.01, K1_ON))
    link.set("dut_power", "on")
    link.set("dut_power", "on")
    assert link.time.now - begun >= 0.4 + 0.5 + 0.4 and len(link.sent) == 4
    link.hurry = lambda: True
    sent, begun = len(link.sent), link.time.now
    with pytest.raises(Interrupted):
        link.set("dut_power", "on", lambda: pytest.fail("it is not to be sent"))
    assert len(link.sent) == sent and link.time.now - begun < 0.01


def test_a_write_and_its_echo(link):
    link.says(K1_ON, (0.01, K1_ON))
    link.set("dut_power", "on")
    assert link.sent == ["01 05 00 00 FF 00 8C 3A"]
    assert link.traced[-2:] == [(">", "01 05 00 00 FF 00 8C 3A"), ("<", "01 05 00 00 FF 00 8C 3A")]


def test_a_read_is_asked_once_more_and_a_write_is_not(link):
    link.says(READ_K1)
    with pytest.raises(ExchangeFailed, match=r"read dut_power: no reply within 0.5 s") as e:
        link.poll(0)
    assert link.sent == [hexed(READ_K1)] * 2 and e.value.kind == "no reply" and e.value.sent == hexed(READ_K1)
    link.sent.clear()
    with pytest.raises(ExchangeFailed, match="dut_power = on: no reply") as e:
        link.set("dut_power", "on")
    assert link.sent == [hexed(K1_ON)] and (e.value.kind, e.value.channel) == ("no reply", "dut_power")


def test_a_read_that_worked_the_second_time_is_not_hidden(link):
    link.says(READ_K1, (0.01, coils(1)[:-1] + b"\0"))
    answered = link.scripted.write

    def then_well(data):
        answered(data)
        link.says(READ_K1, (0.01, coils(1)))
    link.scripted.write = then_well
    assert link.poll(0)["dut_power"].value == "on"
    assert ["checksum" in str(exc) for exc in link.missed_ones] == [True]


def test_no_second_question_if_there_is_no_time_for_it(link):
    link.says(READ_K1)
    link.may_repeat = lambda: False
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.poll(0)
    assert link.sent == [hexed(READ_K1)]


def test_a_write_with_another_echo(link):
    link.says(K1_ON, (0.01, K1_OFF))
    with pytest.raises(ExchangeFailed, match="no reply that fits") as e:
        link.set("dut_power", "on")
    assert e.value.kind == "garbled" and e.value.received == hexed(K1_OFF) and len(link.sent) == 1


def test_a_wrong_checksum_counts_as_no_reply_and_is_named(link):
    wrong = coils(1)[:-1] + b"\0"
    link.says(READ_K1, (0.01, wrong))
    with pytest.raises(ExchangeFailed, match="checksum.*baudrate") as e:
        link.poll(0)
    assert (e.value.kind, e.value.received) == ("no reply", hexed(wrong))


def test_a_reply_in_single_bytes(link):
    reply = registers(400)
    link.says(READ_HEATER, *((0.002, bytes([byte])) for byte in reply))
    assert link.poll(1)["heater"].value == 40.0


def test_a_long_reply_on_a_slow_line_may_finish(link):
    reply = registers(400)
    link.says(READ_HEATER, (0.495, reply[:1]), *((0.01, bytes([byte])) for byte in reply[1:]))
    assert link.poll(1)["heater"].value == 40.0 and len(link.sent) == 1


def test_a_stray_byte_before_the_reply(link):
    """Adapters that switch their direction by themselves often add one."""
    link.says(READ_HEATER, (0.01, b"\0" + registers(400)))
    assert link.poll(1)["heater"].value == 40.0 and len(link.sent) == 1


THREE = """\
format: 1
id: three
archetype: io
connection: modbus-rtu
inputs:
  a: { register: 4, type: uint16 }
  b: { register: 5, type: uint16 }
  c: { register: 6, type: uint16 }
"""


@pytest.mark.parametrize("words", [(0xFFFF, 0, 100), (0x0183, 0x02C0, 0xF100), (0x0983, 0x0101, 0x3200),
                                   (0x0101, 0x0021, 0x9000)])
def test_a_part_of_a_reply_that_looks_like_a_message(words):
    """`FF FF 00 00 00` has a right checksum. While the bytes come one by one, it must not be taken for the reply."""
    link = Linked(profile(THREE))
    link.says(rtu(1, read_registers(4, 3)), *[(0.001, bytes([byte])) for byte in registers(*words)])
    link.open()
    assert tuple(reading.value for reading in link.poll(0).values()) == words and len(link.sent) == 2


def test_not_every_right_checksum_makes_a_message():
    """`FF FF 00 00 00` once more, as noise: there is no such device, and no such function."""
    noise = bytearray(b"\xff\xff\0\0\0")
    assert _rtu_message(noise, {1}) is None and len(noise) == 5


def test_a_stray_byte_that_looks_like_the_start_of_a_message(link):
    """`01 03 FA` would be the start of a long reply. The line is quiet afterwards, so it was none."""
    link.says(READ_HEATER, (0.01, bytes([1, 3, 0xFA]) + registers(400)))
    assert link.poll(1)["heater"].value == 40.0 and len(link.sent) == 1


@pytest.mark.parametrize("address", [4, 0x1004])
def test_an_adapter_that_sends_back_what_it_is_told_costs_no_time(make_link, address):
    link = make_link(MODBUS.replace("register: 4,", f"register: {address},"))
    question = rtu(1, read_registers(address, 1))
    link.says(question, (0.0, question), (0.02, registers(400)))
    begun = link.time()
    assert link.poll(1)["heater"].value == 40.0 and link.time() - begun < 0.03


def test_an_adapter_that_sends_back_what_it_is_told(link):
    link.says(READ_HEATER, (0.0, READ_HEATER), (0.02, registers(400)))
    assert link.poll(1)["heater"].value == 40.0 and len(link.sent) == 1


def test_what_an_adapter_sends_back_is_no_answer(link):
    """The reply to a command looks just like the command. The module is silent here: nothing may count as its answer."""
    link.says(READ_HEATER, (0.0, READ_HEATER), (0.02, registers(400)))
    link.says(K1_ON, (0.0, K1_ON), (0.02, K1_ON))
    link.poll(1)
    link.set("dut_power", "on")
    there = []
    link.is_there = lambda: there.append(link.time())
    link.says(K1_ON, (0.0, K1_ON))
    link.says(READ_HEATER, (0.0, READ_HEATER))
    for ask in (lambda: link.set("dut_power", "on"), lambda: link.poll(1)):
        with pytest.raises(ExchangeFailed, match="no reply within"):
            ask()
    assert not there


def test_what_an_adapter_sends_back_can_look_like_an_answer(make_link):
    """A question about address 0x03.. begins like a reply with three bytes."""
    link = make_link(MODBUS.replace("coil: 0,", "coil: 0x0310,"), first=rtu(1, read_coils(0x0310, 1)))
    there = []
    link.is_there = lambda: there.append(link.time())
    question = rtu(1, read_coils(0x0310, 1))
    link.says(question, (0.0, question))
    with pytest.raises(ExchangeFailed, match="no reply within"):
        link.poll(0)
    assert not there


def test_bytes_of_a_late_reply_are_thrown_away(link):
    link.says(K1_ON, (0.7, K1_ON))
    with pytest.raises(ExchangeFailed):
        link.set("dut_power", "on")
    link.time.sleep(1.0)
    link.says(K1_ON)                                    # nothing now: the old echo must not count
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("dut_power", "on")


TWO = {"dut_power": {"coil": 0, "safe": "off"}, "valve": {"coil": 8, "safe": "off"}}
READ_VALVE = rtu(1, read_coils(8, 1))


@pytest.mark.parametrize("late", [0.52, 0.6, 0.7, 0.9, 1.2])
def test_a_late_reply_is_not_taken_for_the_answer_to_another_question(make_link, late):
    """RTU messages have no number, and `coil 0 is on` looks like `coil 8 is on`: a module that is always too late."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1, (late, coils(1)))
    link.says(READ_VALVE, (late, coils(0)))
    seen = {"dut_power": set(), "valve": set()}
    for _ in range(6):
        for index in (0, 1):
            try:
                for name, reading in link.poll(index).items():
                    seen[name].add(reading.value)
            except ExchangeFailed as exc:
                assert exc.kind == "no reply"
        link.time.sleep(0.05)
    assert seen["dut_power"] <= {"on"} and seen["valve"] <= {"off"}


@pytest.mark.parametrize("late", [1.25, 1.7, 2.6, 4.0])
def test_a_module_that_is_always_too_slow_is_asked_at_its_own_pace(make_link, late):
    """It works through all it is asked, one after the other. That it is behind also shows in its answers to other
    questions; and what it says must not be older and older. The first answer can be misread, but it is known to be in doubt."""
    link = make_link(outputs=TWO, inputs={"door": {"discrete_input": 0}, "level": {"input_register": 0}})
    asked = {name: rtu(1, bytes([function, *at, 0, 1])) for name, function, at in (
        ("door", 2, (0, 0)), ("level", 4, (0, 0)))}
    for question, answer in ((READ_K1, coils(1)), (READ_VALVE, coils(0)), (asked["door"], coils(1, function=2)),
                             (asked["level"], registers(5, function=4)), (K1_ON, K1_ON)):
        link.says(question, (late, answer))
    behind, most, wrong = 0, 0, 0
    right = {"dut_power": "on", "valve": "off", "door": "on", "level": 5.0}

    def count(way: str, _text: str) -> None:
        nonlocal behind, most
        behind += 1 if way == ">" else -1
        most = max(most, behind)
    link.trace = count
    for n in range(120):
        with contextlib.suppress(ExchangeFailed):
            readings = link.poll(n % len(link.polls))
            wrong += not link.doubtful and sum(reading.value != right[name] for name, reading in readings.items())
        link.time.sleep(0.05)
        if n % 40 == 39:
            with contextlib.suppress(ExchangeFailed):
                link.set("dut_power", "on")
    assert not wrong and most <= 6


def test_a_module_that_was_too_slow_and_is_quick_again():
    """One answer comes much too late, and the two messages after that question were lost: from then on there is always one
    answer less than questions. (With several modules on the cable, nothing is asked twice in a row.)"""
    link = Linked(profile(MODBUS, min_poll_ms=0, outputs={**TWO, "far": {"coil": 0, "device_id": 2, "safe": "off"}}, inputs=None))
    link.board["*"] = [(0.01, coils(0))]
    link.open()
    link.board.clear()
    for answers in ([(1.8, coils(1))], []):
        link.says(READ_K1, *answers)
        with pytest.raises(ExchangeFailed):
            link.poll(0)
    link.time.sleep(0.6)
    with pytest.raises(ExchangeFailed):
        link.set("valve", "off")
    link.says(READ_K1, (0.01, coils(1)))
    link.says(READ_VALVE, (0.01, coils(0)))
    link.poll(0)
    before = link.time.now
    for _ in range(5):
        assert link.poll(1)["valve"].value == "off" and link.poll(0)["dut_power"].value == "on"
    assert link.time.now - before < 0.2


def test_what_was_asked_over_the_last_connection_may_be_answered_over_this_one():
    """A serial line is the same one after it has been opened again. What `dut_power` was before the command, which nobody has
    confirmed, is not what it is now."""
    of = profile(MODBUS, min_poll_ms=0, outputs=TWO, inputs=None)
    first, link = Linked(of), Linked(of)
    for each in (first, link):
        each.says(READ_K1, (0.01, coils(0)))
    first.open()
    first.says(READ_K1)
    with pytest.raises(ExchangeFailed):
        first.poll(0)                                       # asked twice ...
    with pytest.raises(ExchangeFailed):
        first.set("dut_power", "on")                        # ... and then switched on, all without an answer
    link.goes_on(first, after_a_rest=False)
    link.open()                                             # (asks the same once more)
    assert link.poll(0) == {} and link.poll(0)["dut_power"].value == "off"


def test_nor_is_it_taken_for_the_answer_to_the_first_question_of_a_terminal():
    """Somebody tries one speed after the other, each time with a connection of its own (`only_connect`)."""
    link = Linked(profile(MODBUS, min_poll_ms=0))
    link.says(rtu(1, read_registers(6, 1)), (0.1, registers(666)))
    link.only_connect()
    link.scripted.prints(0.04, registers(555))              # (what the one before has asked)
    assert link.read_raw(1, "register", 6, 1) == [666]


def test_a_lost_message_does_not_hold_up_the_next_question_for_long(make_link):
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    link.says(READ_VALVE, (0.01, coils(0)))
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    before = link.time.now
    assert link.poll(1)["valve"].value == "off" and link.time.now - before < 1.1
    before = link.time.now
    link.poll(1)
    assert link.time.now - before < 0.05
    link.says(READ_K1, (0.01, coils(1)))                # and from now on there is always one answer less than questions
    before = link.time.now
    assert link.poll(0)["dut_power"].value == "on" and link.poll(1)["valve"].value == "off" and link.time.now - before < 0.1


def test_the_line_is_quiet_for_a_while_after_a_missing_reply(make_link):
    """Between the two attempts, and after the late reply, before the next question."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1, (0.6, coils(0)))
    link.says(READ_VALVE, (0.01, coils(0)))
    seen = []
    link.trace = lambda way, text: seen.append((way, link.time.now))
    link.poll(0)                                        # the first attempt is answered after 0.6 s ...
    link.poll(1)                                        # ... and the second after 1.2 s
    ways, (first, again, _answer, late, other, _its_answer) = "".join(way for way, _at in seen), [at for _way, at in seen]
    assert ways == ">><?><"
    assert again - first >= 0.55 and other - late == pytest.approx(frame_gap_s(9600))


def test_a_command_never_waits_for_the_answer_to_another(make_link):
    link = make_link(outputs=TWO, inputs=None)
    link.says(rtu(1, write_coil(8, True)))
    with pytest.raises(ExchangeFailed):
        link.set("valve", "on")
    link.says(K1_OFF, (0.01, K1_OFF))
    before = link.time.now
    link.set("dut_power", "off")
    assert link.time.now - before < 0.1


def test_a_safe_value_never_waits_for_a_late_reply(make_link):
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    link.says(K1_OFF, (0.01, K1_OFF))
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    before = link.time.now
    link.set("dut_power", "off")
    assert link.time.now - before < 0.1
    before = link.time.now                              # it answers in order, so nothing old can come any more
    link.says(READ_VALVE, (0.01, coils(0)))
    assert link.poll(1)["valve"].value == "off" and link.time.now - before < 0.05


def test_one_quick_answer_does_not_make_the_next_one_quick(make_link):
    """Three answers to the same question, late, at once and late again: the last one is still waited for."""
    link = make_link(outputs=TWO, inputs=None)
    delays = iter([0.6, 0.01, 0.6])
    link.trace = lambda way, text: way == ">" and text == READ_K1.hex(" ").upper() and link.says(
        READ_K1, (next(delays), coils(1)))
    link.poll(0)                                        # asked twice, and answered by the first answer
    link.poll(0)                                        # answered by the second one: the third is still to come
    with pytest.raises(ExchangeFailed):
        link.set("dut_power", "on")
    link.says(READ_VALVE, (0.01, coils(0)))
    assert link.poll(1)["valve"].value == "off"


@pytest.mark.parametrize("times", [1, 5, 30])
def test_the_same_command_again_does_not_put_in_doubt_what_was_read_after_it(make_link, times):
    """Many messages have been lost. One `off` has been answered now: what is read after that is right, whichever it was."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    link.says(K1_OFF)
    for _ in range(times):
        for what in (lambda: link.set("dut_power", "off"), lambda: link.poll(0)):
            with pytest.raises(ExchangeFailed):
                what()
    link.says(READ_K1, (0.01, coils(0)))
    link.says(K1_OFF, (0.01, K1_OFF))
    for _ in range(3):
        link.set("dut_power", "off")
        assert [link.poll(0)["dut_power"].value for _ in range(3)] == ["off"] * 3


def test_another_command_in_between_does(make_link):
    """Off, a question, on, and all without an answer. Then off is answered: that may have been the first one."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    for what in (lambda: link.set("dut_power", "off"), lambda: link.poll(0), lambda: link.set("dut_power", "on")):
        with pytest.raises(ExchangeFailed):
            what()
    link.says(K1_OFF, (0.01, K1_OFF))
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier command"):
        link.set("dut_power", "off")
    link.says(READ_K1, (0.01, coils(0)))
    assert link.poll(0) == {}                               # (from before `on`, perhaps)
    link.set("dut_power", "off")
    assert link.poll(0)["dut_power"].value == "off"


@pytest.mark.parametrize("lost", [1, 60, 400])
def test_however_much_was_lost_the_same_command_once_more_settles_it(make_link, lost):
    """`off`, `on` and many questions have been lost. Then all is well, but the answer to `off` may be that to the first
    one, so it is uncertain. Once more, and it is certain, and two questions later no other command is uncertain either."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    link.says(K1_OFF)
    link.says(K1_ON)
    for what in (lambda: link.set("dut_power", "off"), lambda: link.set("dut_power", "on"), *[lambda: link.poll(0)] * lost):
        with pytest.raises(ExchangeFailed):
            what()
    link.says(READ_K1, (0.01, coils(0)))
    link.says(K1_OFF, (0.01, K1_OFF))
    link.says(K1_ON, (0.01, K1_ON))
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier command"):
        link.set("dut_power", "off")
    link.set("dut_power", "off")
    for value in ("on", "off", "on"):
        link.poll(0)
        link.poll(0)
        link.set("dut_power", value)


@pytest.mark.parametrize("off_is", ["lost since", "refused"])
def test_a_command_that_got_no_answer_may_have_been_done(make_link, off_is):
    """Off is answered, then `on` is not: from then on, `off` once more is no repetition. Nor is it if `off` was refused."""
    link = make_link(outputs=TWO, inputs=None)
    if off_is == "refused":
        link.says(K1_OFF, (0.01, refusal(5, 6)))
        with pytest.raises(ExchangeFailed, match="busy"):
            link.set("dut_power", "off")
    else:
        link.says(K1_OFF, (0.01, K1_OFF))
        link.set("dut_power", "off")
        with pytest.raises(ExchangeFailed):
            link.set("dut_power", "on")
    link.says(READ_K1, (0.01, coils(1)))
    assert link.poll(0)["dut_power"].value == "on"
    link.says(READ_K1)
    link.says(K1_OFF)
    for what in (lambda: link.poll(0), lambda: link.set("dut_power", "off")):
        with pytest.raises(ExchangeFailed):
            what()
    link.says(READ_K1, (0.01, coils(1)))
    assert link.poll(0) == {}                               # (from before `off`, perhaps)


def test_waiting_for_a_late_reply_ends_when_somebody_is_in_a_hurry(make_link):
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1)
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    link.sent.clear()
    link.hurry = lambda: True
    before = link.time.now
    with pytest.raises(Interrupted):
        link.poll(1)
    assert link.sent == [] and link.time.now - before < 0.1


def test_a_reading_from_before_a_command_does_not_count_after_it(make_link):
    """The same question again, but in between something was switched and not confirmed."""
    link = make_link(outputs=TWO, inputs=None)
    link.says(READ_K1, (1.1, coils(0)))
    with pytest.raises(ExchangeFailed):
        link.poll(0)                                    # asked twice; the answers come after 1.1 and 2.2 s
    link.says(K1_ON)
    with pytest.raises(ExchangeFailed):
        link.set("dut_power", "on")
    link.says(READ_K1, (0.01, coils(1)))
    assert link.poll(0)["dut_power"].value == "on"


# ---- TCP -----------------------------------------------------------------------------------------------------
def tcp(number: int, pdu: bytes, device: int = 1) -> bytes:
    return number.to_bytes(2, "big") + b"\0\0" + (len(pdu) + 1).to_bytes(2, "big") + bytes([device]) + pdu


@pytest.fixture
def tcp_link():
    p = profile(MODBUS, connection="modbus-tcp", baudrate=None)
    link = Linked(p)
    answer = lambda data: [(0.01, tcp(int.from_bytes(data[:2], "big"), link.reply(data)))]      # noqa: E731
    link.reply = lambda data: coils(0)[1:-2]
    write = link.scripted.write

    def answering(data: bytes) -> None:
        if (script := link.script) is not None:
            link.board["*"] = script(int.from_bytes(data[:2], "big"))
        else:
            link.board["*"] = answer(data)
        write(data)
    link.script, link.scripted.write = None, answering
    link.open()
    link.sent.clear()
    return link


def test_a_message_over_tcp(tcp_link):
    tcp_link.poll(0)
    assert tcp_link.sent[0][5:] == " 00 00 00 06 01 01 00 00 00 01"


def test_an_old_number_is_dropped_and_the_right_one_taken(tcp_link):
    on, off = coils(1)[1:-2], coils(0)[1:-2]
    tcp_link.script = lambda n: [(0.01, tcp(n - 1, off)), (0.01, tcp(n, on))]
    assert tcp_link.poll(0)["dut_power"].value == "on" and len(tcp_link.sent) == 1


def test_a_tcp_reply_in_pieces_with_pauses(tcp_link):
    on = coils(1)[1:-2]
    tcp_link.script = lambda n: [(0.01, tcp(n, on)[:3]), (0.2, tcp(n, on)[3:8]), (0.2, tcp(n, on)[8:])]
    assert tcp_link.poll(0)["dut_power"].value == "on" and len(tcp_link.sent) == 1


def test_something_that_does_not_speak_modbus(tcp_link):
    tcp_link.script = lambda n: [(0.01, b"HTTP/1.1 400 Bad Request\r\n")]
    with pytest.raises(ExchangeFailed, match="no Modbus") as e:
        tcp_link.poll(0)
    assert e.value.kind == "lost"


# ---- what the module says --------------------------------------------------------------------------------------
@pytest.mark.parametrize("code, words, kind", [
    (1, "illegal function", "refused"), (2, r"the module has no register 4 \(illegal data address\)", "refused"),
    (3, "illegal data value", "refused"), (4, "device failure", "garbled"), (5, "more time", "garbled"),
    (6, "busy", "refused"), (8, "parity", "refused"), (10, "gateway", "no reply"), (11, "gateway.*does not answer", "no reply"),
    (77, "number 77", "refused")])
def test_a_refusal_in_words(link, code, words, kind):
    write = rtu(1, write_register(4, 400))
    link.says(write, (0.01, refusal(6, code)))
    with pytest.raises(ExchangeFailed, match=words) as e:
        link.set("heater", 40.0)
    assert (e.value.kind, e.value.received, len(link.sent)) == (kind, hexed(refusal(6, code)), 1)


def test_an_address_as_it_stands_in_the_manual(make_link):
    link = make_link(MODBUS.replace("register: 4,", "register: 40005,"))
    link.says(rtu(1, write_register(40005, 400)), (0.01, refusal(6, 2)))
    with pytest.raises(ExchangeFailed, match="no register 40005.*count from 0.*40005.*register: 4"):
        link.set("heater", 40.0)


# ---- what is read together -----------------------------------------------------------------------------------
def test_what_is_read_together(make_link, link):
    assert link.polls == (("dut_power",), ("heater",), ("door",), ("t_sink",)) and link.printed == ()
    three = {name: {"coil": n, "safe": "off"} for n, name in enumerate(("k1", "k2", "k3"))}
    link = Linked(profile(MODBUS, outputs=three, inputs=None))
    assert link.polls == (("k1", "k2", "k3"),)
    link.says(rtu(1, read_coils(0, 3)), (0.01, coils(1, 0, 1)))
    link.open()
    assert {name: r.value for name, r in link.poll(0).items()} == {"k1": "on", "k2": "off", "k3": "on"}


def test_neighbours_of_another_module_or_with_a_gap_are_read_by_themselves():
    outputs = {"k1": {"coil": 0, "safe": "off"}, "k2": {"coil": 1, "safe": "off", "device_id": 2},
               "k3": {"coil": 2, "safe": "off"}, "mute": {"coil": 3, "safe": "off", "readback": "none"},
               "k5": {"coil": 4, "safe": "off"}}
    assert Linked(profile(MODBUS, outputs=outputs, inputs=None)).polls == (("k1",), ("k3",), ("k5",), ("k2",))


def test_registers_of_several_types_in_one_message(make_link):
    link = make_link(inputs={"a": {"input_register": 0, "type": "int16", "scale": 0.1},
                             "b": {"input_register": 1, "type": "float32"}, "same": {"input_register": 1, "type": "uint16"},
                             "c": {"input_register": 3, "values": {"idle": 0, "busy": 1}, "faults": {"open": 0x7FFF}}})
    index = link.polls.index(("a", "b", "same", "c"))
    question = rtu(1, bytes([4, 0, 0, 0, 4]))
    link.says(question, (0.01, registers(0xFFF6, 0x3F80, 0, 0x7FFF, function=4)))
    said = link.poll(index)
    assert (said["a"].value, said["b"].value, said["same"].value, said["c"].fault) == (-1.0, 1.0, 16256.0, "open")


def test_a_block_is_never_longer_than_a_message(make_link):
    many = {f"r{n}": {"input_register": n, "type": "uint32" if n == 124 else "uint16"} for n in (*range(125), *range(126, 200))}
    link = make_link(inputs=many)
    blocks = [polled for polled in link.polls if polled[0].startswith("r")]
    assert [len(b) for b in blocks] == [124, 75]


def test_another_module_on_the_same_cable(make_link):
    link = make_link(outputs={**described(MODBUS)["outputs"], "far": {"coil": 0, "safe": "off", "device_id": 7}})
    write = rtu(7, write_coil(0, True))
    link.says(write, (0.01, write))
    link.set("far", "on")
    assert link.sent == [hexed(write)]


# ---- connecting ----------------------------------------------------------------------------------------------
IDENTIFY = {"register": 40, "value": 1234}
WHO = rtu(1, read_registers(40, 1))


def test_it_asks_who_is_there():
    link = Linked(profile(MODBUS, identify=IDENTIFY))
    link.scripted.silent_for = 2.0
    link.says(WHO, (0.01, registers(1234)))
    link.open()
    assert set(link.sent) == {hexed(WHO)} and 2.0 <= link.time.now < 5.5         # (late answers to the first questions)
    link.ask_who()


def test_another_module_gets_nothing_but_the_question():
    link = Linked(profile(MODBUS, identify=IDENTIFY))
    link.says(WHO, (0.01, registers(77)))
    with pytest.raises(InstrumentMismatch, match="register 40 reads 77.*not 1234"):
        link.open()
    assert set(link.sent) == {hexed(WHO)} and 9.5 < link.time.now < 11.5


def test_without_identify_any_answer_will_do():
    link = Linked(profile(MODBUS))
    link.says(READ_K1, (0.01, refusal(1, 2)))
    link.open()
    assert link.sent == [hexed(READ_K1)]


def test_nobody_there():
    link = Linked(profile(MODBUS))
    link.scripted.silent_for = 1e9
    with pytest.raises(ExchangeFailed, match="does not answer.*10 s.*device id 1.*9600") as e:
        link.open()
    assert e.value.kind == "lost" and 9.5 < link.time.now < 11.5 and link._stream is None


def test_opening_can_be_given_up():
    link = Linked(profile(MODBUS))
    link.scripted.silent_for = 1e9
    link.scripted.read = lambda timeout: (link.give_up(), link.time.sleep(timeout), b"")[-1]
    with pytest.raises(ExchangeFailed, match="closed"):
        link.open()
    assert link.time.now < 2.5


# ---- the rest of what a link does ------------------------------------------------------------------------------
def test_actions_write_one_value(make_link):
    link = make_link(actions={"reset": {"coil": 20}, "start": {"register": 30, "value": 0xA5},
                              "move": {"register": 31, "type": "int16", "params": {"steps": {"min": -500, "max": 500}}}})
    for question, act in [(rtu(1, write_coil(20, True)), lambda: link.run("reset", {})),
                          (rtu(1, write_register(30, 0xA5)), lambda: link.run("start", {})),
                          (rtu(1, write_register(31, 0xFFFE)), lambda: link.run("move", {"steps": -2.0}))]:
        link.says(question, (0.01, question))
        assert act() == {} and link.sent[-1] == hexed(question)


def test_nothing_that_belongs_to_text_boards(link):
    link.keepalive(2000)
    assert link.make_safe() is False and link.sent == []
    before = link.time.now
    assert link.listen(0.5) == {} and link.time.now - before == pytest.approx(0.5)


@pytest.mark.parametrize("change, message", [
    (lambda link, check: link.set("dut_power", "on", check), K1_ON),
    (lambda link, check: link.run("reset", {}, check), rtu(1, write_coil(20, True)))])
def test_the_last_moment_is_right_before_the_command(make_link, change, message):
    link = make_link(pacing_ms=100, actions={"reset": {"coil": 20}})
    link.poll(0)
    link.sent.clear()
    seen, before = [], link.time.now

    def not_any_more() -> None:
        seen.append((list(link.sent), link.time.now - before))
        raise KeyError("not any more")
    with pytest.raises(KeyError):
        change(link, not_any_more)
    assert link.sent == [] and seen[0][0] == [] and seen[0][1] >= 0.08
    link.says(message, (0.01, message))
    change(link, lambda: None)
    assert link.sent == [hexed(message)]


def test_the_line_is_quiet_before_each_message(make_link):
    link = make_link()
    link.poll(0)
    before = link.time.now
    link.poll(0)
    assert link.time.now - before == pytest.approx(0.01 + frame_gap_s(9600))


def test_a_connection_that_breaks(link):
    def broken(_data):
        raise ExchangeFailed("the cable is gone", kind="lost")
    link.scripted.write = broken
    with pytest.raises(ExchangeFailed, match="dut_power.*the cable is gone") as e:
        link.set("dut_power", "on")
    assert (e.value.kind, e.value.sent) == ("lost", hexed(K1_ON))
    with pytest.raises(ExchangeFailed, match="not connected"):
        link.poll(0)


# ---- found by the review of the Modbus part ----------------------------------------------------------------------
@pytest.mark.parametrize("code", [1, 2, 3, 4, 5, 6, 8])
def test_a_module_that_refuses_a_question_has_answered(make_link, code):
    """With 4 and 5 nobody knows whether something was written. A question it has answered, whatever it says."""
    link = make_link()
    link.says(READ_HEATER, (0.01, refusal(3, code)))
    with pytest.raises(ExchangeFailed) as e:
        link.poll(1)
    assert e.value.kind == "refused"
    link.says(READ_K1, (0.01, refusal(1, code)))
    link.open()                                             # it is there, then


def probes(*names: str) -> dict:
    return {name: {"register": n} for n, name in enumerate(names)}


def test_one_refused_address_does_not_take_its_neighbours_with_it(make_link):
    link = make_link(outputs=None, inputs=probes("a", "b", "c", "d"), identify={"coil": 0, "value": 0})
    for start, count in ((0, 4), (2, 2), (2, 1)):
        link.says(rtu(1, read_registers(start, count)), (0.01, refusal(3, 4)))
    link.says(rtu(1, read_registers(0, 2)), (0.01, registers(1, 2)))
    link.says(rtu(1, read_registers(3, 1)), (0.01, registers(4)))
    assert link.poll(0) == {} and link.polls == (("a", "b"), ("c", "d"))    # one message each time, no more
    assert len(link.sent) == 1
    assert {name: r.value for name, r in link.poll(0).items()} == {"a": 1.0, "b": 2.0}
    assert link.poll(1) == {} and link.polls == (("a", "b"), ("c",), ("d",))
    assert [exc.wanted for exc in link.missed_ones] == ["read a, b, c, d", "read c, d"]
    with pytest.raises(ExchangeFailed, match="read c: "):
        link.poll(1)
    assert link.poll(2)["d"].value == 4.0
    link.close()
    link.open()                                             # it still knows
    assert link.polls == (("a", "b"), ("c",), ("d",))


@pytest.mark.parametrize("after_a_rest", [False, True])
def test_what_the_next_connection_knows_of_the_one_before(make_link, after_a_rest):
    """After a rest it may be another module, so only the shortest time between two messages counts."""
    changes = dict(outputs=None, inputs=probes("a", "b"), identify={"coil": 0, "value": 0}, min_poll_ms=400)
    before, link = make_link(**changes), make_link(**changes)
    before.says(rtu(1, read_registers(0, 2)), (0.01, refusal(3, 2)))
    before.poll(0)
    link.goes_on(before, after_a_rest=after_a_rest)
    assert link.polls == ((("a", "b"),) if after_a_rest else (("a",), ("b",)))
    assert link.modules[0].next_at == before.modules[0].next_at > 0
    assert (link.modules[0].reached == before.modules[0].reached) is not after_a_rest


def test_a_module_that_takes_fewer_registers_at_once(make_link):
    names = [f"r{n}" for n in range(20)]
    link = make_link(outputs=None, inputs=probes(*names), identify={"coil": 0, "value": 0})
    for start in range(20):
        for count in range(1, 21 - start):
            link.says(rtu(1, read_registers(start, count)),
                      (0.01, registers(*range(start, start + count)) if count <= 8 else refusal(3, 3)))
    readings, index = {}, 0
    while index < len(link.polls):
        before = len(link.polls)
        readings.update(link.poll(index))
        index += len(link.polls) == before
    assert {name: r.value for name, r in readings.items()} == {name: float(n) for n, name in enumerate(names)}
    assert [len(polled) for polled in link.polls] == [5, 5, 5, 5]


@pytest.mark.parametrize("code", [1, 6])
def test_what_has_nothing_to_do_with_the_address_does_not_split_a_block(make_link, code):
    link = make_link(outputs=None, inputs=probes("a", "b"), identify={"coil": 0, "value": 0})
    link.says(rtu(1, read_registers(0, 2)), (0.01, refusal(3, code)))
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    assert link.polls == (("a", "b"),) and len(link.sent) == 1


def test_a_late_refusal_is_not_taken_for_that_of_the_next_command(make_link):
    """A refusal does not say what it refuses. If it may be an older one, nobody knows what became of this command."""
    link = make_link(actions={"speed": {"register": 30, "value": 1}, "move": {"register": 31, "value": 1}})
    speed, move = rtu(1, write_register(30, 1)), rtu(1, write_register(31, 1))
    link.says(speed, (0.6, refusal(6, 6)))
    link.says(move, (0.01, move))
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.run("speed", {})
    with pytest.raises(ExchangeFailed, match="busy.*earlier command") as e:
        link.run("move", {})
    assert e.value.kind == "garbled"
    link.time.sleep(2.0)
    link.says(move, (0.01, refusal(6, 6)))
    with pytest.raises(ExchangeFailed) as e:
        link.run("move", {})
    assert e.value.kind == "refused"


def test_nor_that_of_a_command_that_was_never_answered(make_link):
    """Nobody waits for that answer any more, but it can still come."""
    link = make_link(actions={"speed": {"register": 30, "value": 1}, "move": {"register": 31, "value": 1}})
    speed, move = rtu(1, write_register(30, 1)), rtu(1, write_register(31, 1))
    link.says(speed)
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.run("speed", {})
    link.time.sleep(3.5)
    link.says(move, (0.01, refusal(6, 6)))
    with pytest.raises(ExchangeFailed, match="earlier command") as e:
        link.run("move", {})
    assert e.value.kind == "garbled"


def test_a_doubtful_answer_does_not_say_who_is_there():
    link = Linked(profile(MODBUS, identify={"register": 40, "value": 1234}))
    link.says(rtu(1, read_registers(40, 1)), (0.01, registers(1234)))
    link.open()
    link._read, real = lambda *args: (real(*args), setattr(link, "doubtful", True))[0], link._read
    with pytest.raises(ExchangeFailed, match="late answer") as e:
        link.ask_who()
    assert e.value.kind == "garbled"


def test_a_damaged_late_reply_leaves_the_other_one_owed(make_link):
    link = make_link(outputs=TWO, inputs=None)
    answers = iter([coils(1)[:-1] + b"\0", coils(1)])
    link.trace = lambda way, text: way == ">" and text == hexed(READ_K1) and link.says(READ_K1, (0.6, next(answers)))
    link.says(READ_VALVE, (0.01, coils(0)))
    with pytest.raises(ExchangeFailed, match="checksum"):
        link.poll(0)                                        # asked twice: one answer was damaged, the other is to come
    assert link.poll(1)["valve"].value == "off"


def test_answers_with_another_number_are_named():
    """Over TCP. Some devices number their answers as they like."""
    described_board = profile(MODBUS.replace("modbus-rtu", "modbus-tcp"))
    link = Linked(described_board)
    link.board["*"] = [(0.01, bytes.fromhex("00 00 00 00 00 04 01 01 01 00"))]
    with pytest.raises(ExchangeFailed, match="another message number"):
        link.open()


# ---- the answer to a command does not always say which one ----------------------------------------------------------
WIDE = {"heater": {"register": 2, "type": "float32", "min": 0, "max": 100, "safe": 0, "readback": "none"},
        "valve": {"coil": 8, "safe": "off", "readback": "none"}, "k1": {"coil": 0, "safe": "off"}}
HOT, COLD = (rtu(1, write_registers(2, encode(v, Address("register", 2, "float32")))) for v in (100.0, 0.0))
DONE = rtu(1, bytes.fromhex("10 00 02 00 02"))              # two registers from 2: it does not say what is in them now


def test_the_late_answer_to_another_value_confirms_nothing(make_link):
    link = make_link(outputs=WIDE, inputs=None)
    link.says(HOT, (0.75, DONE))
    link.says(COLD)
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 100.0)
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier command") as e:
        link.set("heater", 0.0)
    assert e.value.kind == "garbled" and e.value.received == hexed(DONE)
    link.says(COLD, (0.01, DONE))
    before = link.time.now
    link.set("heater", 0.0)                                 # whichever it belongs to: that value has arrived
    assert link.time.now - before < 0.3


def test_the_very_late_answer_to_another_value_confirms_nothing(make_link):
    """Nobody waits for it any more. But only an answer to something later would prove that it is not coming."""
    link = make_link(outputs=WIDE, inputs=None)
    link.says(HOT, (4.2, DONE))
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 100.0)
    link.time.sleep(3.5)
    link.says(COLD)
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier command"):
        link.set("heater", 0.0)


@pytest.mark.parametrize("late", [refusal(16, 3), refusal(16, 6)])
def test_a_late_refusal_is_an_answer_too(make_link, late):
    """It belongs to the first command. Then only the answer to the second one is still to come."""
    link = make_link(outputs=WIDE, inputs=None)
    link.says(HOT, (0.75, late))
    link.says(COLD)
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 100.0)
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier command"):
        link.set("heater", 0.0)
    link.says(COLD, (0.01, DONE))
    link.set("heater", 0.0)


def test_after_a_late_refusal_the_second_answer_is_still_to_come(make_link):
    link = make_link(outputs=WIDE, inputs=None)
    link.says(COLD, (0.75, refusal(16, 6)))
    link.says(HOT, (0.3, DONE))
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 0.0)
    with pytest.raises(ExchangeFailed, match="earlier command"):
        link.set("heater", 100.0)
    link.says(COLD)
    with pytest.raises(ExchangeFailed, match="earlier command") as e:       # (that was the answer to 100)
        link.set("heater", 0.0)
    assert e.value.kind == "garbled"


def test_both_answers_are_enough(make_link):
    link = make_link(outputs=WIDE, inputs=None)
    link.says(HOT, (0.75, DONE))
    link.says(COLD, (0.05, DONE))
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 100.0)
    link.set("heater", 0.0)


def test_an_answer_that_was_owed_twice(make_link):
    """Off, on, off again: the answer to the first one says nothing about the last one."""
    link = make_link(outputs=WIDE, inputs=None)
    off, on = rtu(1, write_coil(8, False)), rtu(1, write_coil(8, True))
    link.says(on)
    link.says(off, (1.3, off))
    for value in ("off", "on"):
        with pytest.raises(ExchangeFailed, match="no reply"):
            link.set("valve", value)
    link.says(off)
    with pytest.raises(ExchangeFailed, match="earlier command"):
        link.set("valve", "off")


def test_the_same_value_once_more_is_confirmed_by_either_answer(make_link):
    link = make_link(outputs=WIDE, inputs=None)
    link.says(COLD, (0.75, DONE))
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("heater", 0.0)
    link.says(COLD)
    link.set("heater", 0.0)


def test_a_late_answer_does_not_make_a_module_silent():
    """It has answered, only nobody knows what. So the safe value is sent again at once."""
    both = {**WIDE, "k2": {"coil": 0, "device_id": 2, "safe": "off"}}
    link = Linked(profile(MODBUS, outputs=both, inputs=None, min_poll_ms=0))
    link.board["*"] = [(0.01, coils(0))]
    link.open()
    link.says(HOT, (0.75, DONE))
    link.says(COLD)
    for value in (100.0, 0.0):
        with pytest.raises(ExchangeFailed):
            link.set("heater", value)
    assert not link.module("heater").silent


def test_a_late_message_over_tcp_that_comes_in_two_parts():
    """The first half has come when the time is over. The rest follows, and nothing is lost by that."""
    link = Linked(profile(MODBUS.replace("modbus-rtu", "modbus-tcp")))
    link.board["*"] = [(0.01, bytes.fromhex("00 01 00 00 00 04 01 01 01 00"))]
    link.open()
    link.board["*"] = [(0.49, bytes.fromhex("00 02 00 00")), (0.02, bytes.fromhex("00 04 01 01 01 00")),
                       (0.01, bytes.fromhex("00 03 00 00 00 04 01 01 01 01"))]
    assert link.poll(0)["dut_power"].value == "on"


def test_half_a_message_over_tcp_ends_the_connection():
    """Whatever came after it could not be told apart from its second half."""
    link = Linked(profile(MODBUS.replace("modbus-rtu", "modbus-tcp")))
    link.board["*"] = [(0.01, bytes.fromhex("00 01 00 00 00 04 01 01 01 00"))]
    link.open()
    half = (0.01, bytes.fromhex("00 02 00 00"))
    link.scripted.board = {hexed(tcp(2, read_coils(0, 1))): [half]}
    with pytest.raises(ExchangeFailed, match="only a part of a reply") as e:
        link.poll(0)
    assert e.value.kind == "lost" and e.value.received == "00 02 00 00" and len(link.sent) == 3
    link.board["*"] = [(0.01, bytes.fromhex("00 04 00 00 00 04 01 01 01 00"))]
    link.open()


def test_a_module_that_can_be_asked_nothing_but_who_it_is():
    link = Linked(profile(MODBUS, outputs={"valve": {"coil": 8, "safe": "off", "readback": "none"}}, inputs=None,
                          identify={"register": 40, "value": 7}))
    link.says(rtu(1, read_registers(40, 1)), (0.01, registers(7)))
    link.open()
    assert link.polls == () and link.modules[0].reached is not None
