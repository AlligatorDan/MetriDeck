"""Registers and coils by number: a person looks into a module, and writes to it, without what its file says about it."""
from __future__ import annotations

import contextlib

import pytest

from metrideck.auxio.registers import from_words, in_the_file, manual_number, to_words
from metrideck.errors import DsoError, ExchangeFailed, SafeStateLatched, StaleDecision, UncertainExecution

from .rig import MODBUS, MODULE, Rig, described, profile
from .test_several_modules import CABLE, Pace
from .test_several_modules import outputs as with_outputs

WINDOW = {"name": "MetriDeck", "pid": 77, "window": True}
OVER = pytest.mark.parametrize("connection", ["modbus-rtu", "modbus-tcp"])
QUIET = 7                       # a device id that is not in the file


def module(**changes) -> Rig:
    return Rig(MODULE, **changes)


def written(rig: Rig, session: str, table: str, address: int, *words: int, device: int = 1) -> None:
    rig.io.typed.write_register(session, device, table, address, list(words), decided_at=rig.clock.now)


def states(rig: Rig) -> dict[str, tuple]:
    return {o.channel: (o.state, o.value) for o in rig.io.view().outputs}


SAFE = {"dut_power": ("safe", "off"), "fan": ("safe", 100.0)}


def in_control(rig: Rig) -> str:
    """The MetriDeck window; everything is safe, and known to be."""
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.io.run(s, "move", {"steps": 1})
    assert states(rig) == SAFE
    return s


# ---- numbers and words -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("table, address, number", [
    ("coil", 0, "1"), ("discrete_input", 0, "10001"), ("input_register", 1, "30002"), ("register", 4, "40005"),
    ("register", 9998, "49999"), ("register", 9999, "410000"), ("register", 65535, "465536")])
def test_the_number_a_manual_uses(table, address, number):
    assert manual_number(table, address) == number


def test_the_last_column_says_what_the_file_makes_of_it():
    p = profile(MODBUS)
    assert in_the_file(p, 1, "register", 4, [400]) == "heater = 40 %"
    assert in_the_file(p, 1, "register", 5, [0]) == in_the_file(p, 7, "register", 4, [400]) == "not listed"
    assert in_the_file(p, 1, "coil", 0, [1]) == "dut_power = on"
    assert in_the_file(p, 1, "input_register", 4, [400]) == "not listed"


def test_the_last_column_with_everything_a_file_can_have():
    data = described(MODULE)
    data["inputs"]["energy"] = {"register": 30, "type": "uint32", "unit": "Wh"}
    data["inputs"]["far"] = {"register": 30, "device_id": 9}
    p = profile(MODULE, inputs=data["inputs"])
    assert in_the_file(p, 1, "register", 30, [1, 2]) == "energy = 65538 Wh"
    assert in_the_file(p, 1, "register", 30, [1]) == in_the_file(p, 1, "register", 31, [2]) == "a half of energy"
    assert in_the_file(p, 1, "register", 31, [2, 5]) == "a half of energy"
    assert in_the_file(p, 9, "register", 30, [7]) == "far = 7"
    assert in_the_file(p, 1, "register", 20, [0x7FFF]) == "t_board: fault: open"
    assert in_the_file(p, 1, "register", 40, [1234]) == "identify"
    assert in_the_file(p, 1, "register", 9, [0]) == "move"


def test_a_channel_with_the_name_of_something_else():
    data = described(MODULE)
    data["inputs"]["identify"] = {"register": 50, "type": "int16", "scale": 0.1, "unit": "V"}
    p = profile(MODULE, inputs=data["inputs"])
    assert in_the_file(p, 1, "register", 40, [1234]) == "identify"
    assert in_the_file(p, 1, "register", 50, [1234]) == "identify = 123.4 V"


@pytest.mark.parametrize("value, type, order, words", [
    ("400", "uint16", "big", [400]), ("-1", "int16", "big", [0xFFFF]), ("65535", "uint16", "little", [0xFFFF]),
    ("65538", "uint32", "big", [1, 2]), ("65538", "uint32", "little", [2, 1]), ("-2", "int32", "big", [0xFFFF, 0xFFFE]),
    ("1.5", "float32", "big", [0x3FC0, 0]), ("1.5", "float32", "little", [0, 0x3FC0]), ("1", "bit", "big", [1]),
    ("0", "bit", "big", [0])])
def test_a_value_and_what_stands_there_for_it(value, type, order, words):
    assert to_words(value, type, order) == words
    assert from_words(words, type, order) == float(value)


@pytest.mark.parametrize("value, type, why", [
    ("3.5", "uint16", "3.5 cannot stand in a register of the type uint16, which holds 0 to 65535"),
    ("70000", "uint16", "70000 cannot stand in"), ("-1", "uint32", "-1 cannot stand in"), ("2", "bit", "2 cannot stand in a coil"),
    ("1e39", "float32", "1e39 cannot stand in"), ("nan", "float32", "nan is no number"), ("4o", "uint16", "4o is no number"),
    ("", "uint16", "there is no value to write")])
def test_a_value_that_does_not_fit(value, type, why):
    with pytest.raises(ValueError, match=f"^{why}"):
        to_words(value, type, "big")


# ---- reading -----------------------------------------------------------------------------------------------------------
@OVER
def test_reading_changes_nothing_and_anybody_may(connection):
    rig = module(connection=connection)
    script, window = rig.session("ripple_test.py", pid=5), rig.session(**WINDOW)
    assert rig.io.typed.registers(window, 1, "register", 4, 1) == [1000]
    assert rig.io.view().controller is None, "nobody is in control because of that"
    rig.io.set(script, "fan", 40)
    before, saved = states(rig), len(rig.saved)
    assert rig.io.typed.registers(window, 1, "register", 4, 1) == [400]
    assert rig.io.typed.registers(window, 1, "coil", 0, 1) == [0]
    assert (states(rig), len(rig.saved), rig.io.view().controller) == (before, saved, script)
    rig.io.safe_state("somebody")
    assert rig.io.typed.registers(window, 1, "register", 4, 1) == [1000] and rig.io.view().latched


@OVER
def test_what_the_file_does_not_know(connection):
    rig = module(connection=connection)
    rig.board.places[1, "coil"] = {n: int(n in (3, 9)) for n in range(1, 2000)}
    rig.board.places[1, "input_register"] = {n: 3 * n for n in range(200, 325)}
    s = rig.session(**WINDOW)
    assert rig.io.typed.registers(s, 1, "coil", 0, 10) == [0, 0, 0, 1, 0, 0, 0, 0, 0, 1]
    before = len(rig.board.received)
    assert rig.io.typed.registers(s, 1, "input_register", 200, 125) == [3 * n for n in range(200, 325)]
    assert sum(rig.io.typed.registers(s, 1, "coil", 0, 2000)) == 2
    assert [line[:5] for line in rig.board.received[before:]] == ["01 04", "01 01"], "one question each"


@pytest.mark.parametrize("device, table, address, count, why", [
    (0, "register", 0, 1, "device_id must be a whole number from 1 to 247, not 0"), (248, "register", 0, 1, "not 248"),
    (1, "register", 0, 126, "at most 125 registers in one question, not 126"),
    (1, "coil", 0, 2001, "at most 2000 coils in one question, not 2001"),
    (1, "discrete_input", 0, 2001, "at most 2000 discrete inputs"), (1, "register", 0, 0, "at least one register"),
    (1, "register", 65536, 1, "addresses go from 0 to 65535, not to 65536"), (1, "register", 65535, 2, "not to 65536"),
    (1, "register", -1, 1, "addresses go from 0 to 65535, not from -1"), (1, "file", 0, 1, "one of coil, register, ")])
def test_a_place_that_does_not_exist(device, table, address, count, why):
    rig = module()
    s = in_control(rig)
    before = len(rig.board.received)
    with pytest.raises(ValueError, match=why):
        rig.io.typed.registers(s, device, table, address, count)
    if count == 1:
        with pytest.raises(ValueError, match=why):
            written(rig, s, table, address, 1, device=device)
    assert len(rig.board.received) == before and states(rig) == SAFE


def test_device_255_is_for_tcp():
    rig = module(connection="modbus-tcp")
    rig.board.places[255, "register"] = {0: 5}
    assert rig.io.typed.registers(rig.session(**WINDOW), 255, "register", 0, 1) == [5]
    with pytest.raises(ValueError, match="not 255"):
        module().io.typed.registers("nobody", 255, "register", 0, 1)


@OVER
def test_a_device_that_is_not_in_the_file_and_does_not_answer(connection):
    rig = module(connection=connection, poll_s=0.25)
    s = in_control(rig)
    rig.io.set(s, "dut_power", "on")
    pace = Pace(rig)
    for _ in range(12):                                         # half a second each
        with pytest.raises(ExchangeFailed, match="no reply within 0.5 s") as failed:
            rig.io.typed.registers(s, QUIET, "register", 4, 2)
        assert failed.value.wanted == "read registers 4 to 5 of device 7"
        rig.io.run_due()
    assert sum(line.startswith("07") for line in rig.board.received) == 12, "each is asked once"
    view = rig.io.view()
    assert (view.contact, view.controller, view.output("dut_power").state) == ("open", s, "away")
    assert [m.misses for m in rig.io._board.modules] == [0] and rig.board.outputs["dut_power"] == "on"
    assert "read registers 4 to 5 of device 7" in {e.wanted for e in rig.io.errors()}
    assert pace.longest[1] < 1.2, "and the module of the file was asked all the time"


@OVER
def test_somebody_else_who_answers_is_no_contact(connection):
    """The module of the file is dead. Device 7 on the same cable is fine, and still answers 1.6 s later."""
    rig = module(connection=connection, poll_s=1.4)
    rig.board.places[QUIET, "register"] = {0: 5}
    s = in_control(rig)
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(0.3)
    rig.board.silent_modules, dead_at, answered_at = {1}, rig.clock.now, 0.0
    while rig.io.view().contact == "open" and rig.clock.now < dead_at + 9:
        with contextlib.suppress(DsoError):
            assert rig.io.typed.registers(s, QUIET, "register", 0, 1) == [5]
            answered_at = rig.clock.now
        rig.pass_time(0.05)
    assert answered_at > dead_at + 1 and dead_at + 1.9 < rig.clock.now < dead_at + 2.7
    assert rig.io.view().contact == "lost"
    rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "off", "it went safe by itself"


@pytest.mark.parametrize("late_by", [-0.45, -0.2, 0.05, 0.3, 0.55, 0.9, 1.4])
def test_a_late_answer_of_it_is_never_taken_for_one_of_the_module(late_by):
    rig = module(poll_s=0.1)
    rig.board.places[QUIET, "register"] = dict.fromkeys(range(100), 0)
    s = in_control(rig)
    rig.io.set(s, "fan", 40)
    rig.board.late_by = late_by
    rig.board.before = lambda n, line: line.startswith("07") and rig.board.faults.update({n: "late_reply"})
    for count in (1, 1, 2, 1):
        try:
            assert rig.io.typed.registers(s, QUIET, "register", 4, count) == [0] * count
        except ExchangeFailed as exc:
            assert "no reply" in str(exc)
        for _ in range(4):
            assert rig.io.read(s, "fan").value == 40.0
            assert rig.io.typed.registers(s, 1, "register", 4, 1) == [400]
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s


def test_a_question_that_the_module_refuses():
    rig = module()
    s = in_control(rig)
    with pytest.raises(DsoError, match=r"the module has no register 40005 \(addresses count from 0 here.*illegal data address"):
        rig.io.typed.registers(s, 1, "register", 40005, 1)
    assert states(rig) == SAFE and rig.io.view().contact == "open"


def test_the_pause_between_two_questions_holds_for_these_too():
    rig = module(min_poll_ms=400, timeout_s=8, poll_s=0.5)
    rig.board.places[QUIET, "register"] = {0: 5}
    s = in_control(rig)
    pace = Pace(rig)
    for _ in range(8):
        rig.io.typed.registers(s, 1, "register", 4, 1)
        rig.io.typed.registers(s, QUIET, "register", 0, 1)
        rig.io.run_due()
    assert pace.count[QUIET] == 8 and pace.shortest[1] >= 0.4 - 1e-6 and pace.shortest[QUIET] >= 0.4 - 1e-6


def test_a_new_connection_does_not_make_it_any_faster():
    """With only inputs, nothing else is asked first."""
    rig = module(min_poll_ms=400, poll_s=60, outputs=None, identify=None)
    rig.board.places[QUIET, "register"] = {0: 5}
    s = rig.session(**WINDOW)
    rig.io.read(s, "lid")
    rig.pass_time(0.5)
    pace = Pace(rig)
    rig.clock.sleep(0.35)
    rig.io.typed.registers(s, QUIET, "register", 0, 1)
    rig.board.unplug(0.01)
    with pytest.raises(ExchangeFailed):
        rig.io.read(s, "lid")                                   # (0.05 s later the other one may be asked again)
    rig.clock.sleep(0.02)
    rig.io.typed.registers(s, QUIET, "register", 0, 1)
    assert pace.count[QUIET] == 2 and 0.4 - 1e-6 <= pace.shortest[QUIET] < 1


def test_a_module_that_is_left_alone_is_not_asked():
    """Its timer is to run out: each question would start it anew."""
    rig = Rig(CABLE, keepalive="any", poll_s=0.2)
    s = rig.session(**WINDOW)
    rig.io.set(s, "heater", "on")
    rig.board.mute_modules, since = {2}, rig.clock.now
    while rig.clock.now < since + 8 and rig.board.outputs["heater"] == "on":
        try:
            rig.io.typed.registers(s, 2, "coil", 0, 1)
        except DsoError:
            pass
        rig.pass_time(0.05)
    assert rig.board.outputs["heater"] == "off" and rig.clock.now < since + 7


def test_what_was_asked_and_written_is_there_to_be_seen():
    rig = module()
    s = in_control(rig)
    before = rig.io.messages.after(0)[0][-1].number
    rig.io.typed.registers(s, 1, "register", 4, 1)
    written(rig, s, "register", 4, 400)
    asked, stands, told, done = [m for m in rig.io.messages.after(before)[0] if m.cause == "typed"]
    assert (asked.way, asked.text[:17], asked.about) == (">", "01 03 00 04 00 01", "read register 4 of device 1")
    assert (stands.way, stands.text[:14]) == ("<", "01 03 02 03 E8")
    assert (told.way, told.text[:17], told.about) == (">", "01 06 00 04 01 90", "write 400 to register 4 of device 1")
    assert (done.way, done.text[:17]) == ("<", "01 06 00 04 01 90")


def test_the_others_are_looked_after_while_a_module_waits_for_its_pause():
    """Twelve questions, one right after the other, each half a second later."""
    rig = Rig(CABLE, keepalive="any", min_poll_ms=500)
    s = rig.session(**WINDOW)
    rig.io.set(s, "k1", "on")
    rig.io.acknowledge(s, 1)
    pace = Pace(rig)
    for _ in range(12):
        rig.io.typed.registers(s, 3, "register", 20, 1)
    assert pace.count[3] >= 12 and pace.longest[1] < 2 and pace.longest[2] < 2 and rig.board.outputs["k1"] == "on"


def test_the_others_do_not_wait_for_a_module_that_is_left_alone():
    """Nothing is sent to it for 2.5 s, so that its timer runs out. Whoever asks for it hears that at once."""
    rig = Rig(CABLE, keepalive="any", poll_s=0.2)
    s = rig.session(**WINDOW)
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules = {2}
    while not rig.io._board.module("heater").left_alone(rig.clock.now):
        rig.pass_time(0.05)
    begun = rig.clock.now
    with pytest.raises(ExchangeFailed, match="device id 2 does not answer. Nothing is sent to it until"):
        rig.io.typed.registers(s, 2, "coil", 0, 1)
    assert rig.clock.now - begun < 0.6


def test_a_question_to_somebody_else_does_not_feed_its_timer():
    """The cable is pulled right after a question to device 7. The timer of the other one started before that."""
    rig = module(poll_s=1.4)
    rig.board.places[QUIET, "register"] = {0: 5}
    s = in_control(rig)
    rig.io.set(s, "dut_power", "on")
    asked: dict[str, float] = {}
    rig.board.before = lambda _n, line: asked.update({line[:2]: rig.clock.now})
    while asked.get("07", 0.0) < asked.get("01", rig.clock.now) + 0.3:
        rig.io.typed.registers(s, QUIET, "register", 0, 1)
        rig.pass_time(0.05)
    rig.board.unplug()
    rig.pass_time(3)
    assert rig.io._contact.quiet_until(True) == pytest.approx(asked["01"] + rig.io._contact.long_enough, abs=0.01)


# ---- writing -----------------------------------------------------------------------------------------------------------
@OVER
def test_what_is_written_is_a_change_of_every_output(connection):
    rig = module(connection=connection)
    s = in_control(rig)
    written(rig, s, "register", 4, 400)
    assert states(rig) == {"dut_power": ("safe", "off"), "fan": ("away", 40.0)}
    fan = rig.io.view().output("fan")
    assert (fan.asked, fan.responsible, rig.io.view().controller) == (40.0, "MetriDeck", s)
    assert any(set(records[0]["outputs"]) == {"dut_power", "fan"} for records, _latch in rig.saved if records), "on disk before"
    rig.io.end_session(s, clean=False)                          # the window crashes
    rig.pass_time(3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}


def test_something_else_may_have_changed_an_output():
    """Nobody knows what this register does. Here it switches a relay on."""
    rig = module()
    rig.board.places[1, "register"] = {300: 0}
    s = in_control(rig)
    rig.board.before = lambda _n, line: line.startswith("01 06 01 2C") and rig.board.change("dut_power", "on")
    written(rig, s, "register", 300, 1)
    assert states(rig) == {"dut_power": ("away", "on"), "fan": ("safe", 100.0)}
    assert rig.io.typed.registers(s, 1, "register", 300, 1) == [1]


def test_which_function_is_used():
    rig = module()
    rig.board.places[1, "register"] = {60: 0, 61: 0}
    s = in_control(rig)
    before = len(rig.board.received)
    written(rig, s, "coil", 0, 1)
    written(rig, s, "register", 4, 400)
    written(rig, s, "register", 60, *to_words("1.5", "float32", "big"))
    assert [line for line in rig.board.received[before:] if line[3:5] in ("05", "06", "10")] == [
        "01 05 00 00 FF 00", "01 06 00 04 01 90", "01 10 00 3C 00 02 04 3F C0 00 00"]


@pytest.mark.parametrize("table, words, why", [
    ("discrete_input", [1], "a discrete input can only be read"), ("input_register", [1], "an input register can only be read"),
    ("coil", [2], "a coil is 0 or 1, not 2"), ("coil", [1, 0], "one coil at a time"),
    ("register", [], "one value at a time"), ("register", [1, 2, 3], "one value at a time"),
    ("register", [70000], "a register holds 0 to 65535, not 70000")])
def test_what_cannot_be_written(table, words, why):
    rig = module()
    s = in_control(rig)
    before = len(rig.board.received)
    with pytest.raises(ValueError, match=why):
        written(rig, s, table, 0, *words)
    assert len(rig.board.received) == before


@OVER
def test_the_module_refuses_it(connection):
    rig = module(connection=connection)
    s = in_control(rig)
    rig.io.set(s, "fan", 40)
    with pytest.raises(DsoError, match=r"the module has no register 5000 \(illegal data address\)") as failed:
        written(rig, s, "register", 5000, 1)
    assert not isinstance(failed.value, UncertainExecution)
    assert states(rig) == {"dut_power": ("safe", "off"), "fan": ("away", 40.0)} and rig.io.view().controller == s
    rig.board.refuses["01 06 00 04 01 F4"] = "6"
    with pytest.raises(DsoError, match="the module is busy"):
        written(rig, s, "register", 4, 500)
    assert states(rig)["fan"] == ("away", 40.0)


@OVER
@pytest.mark.parametrize("fault, on", [("lost_command", False), ("lost_reply", True), ("garbled_reply", True), ("late_reply", True)])
def test_nobody_knows_whether_it_was_done(connection, fault, on):
    """But how the outputs are now is known. It is not sent once more."""
    rig = module(connection=connection)
    s = in_control(rig)
    rig.board.faults["01 05 00 00 FF 00"] = fault
    with pytest.raises(UncertainExecution):
        written(rig, s, "coil", 0, 1)
    assert states(rig)["dut_power"] == (("away", "on") if on else ("safe", "off"))
    assert rig.board.received.count("01 05 00 00 FF 00") == 1


class Behind:
    """The module of the file does what it is told at once, but its answers are kept, and later each new message only lets the
    oldest go: it is always so many answers behind. Each says how it was when it was asked."""

    def __init__(self, rig: Rig) -> None:
        self.rig, self.kept, self.goes_on = rig, [], False
        self.also = lambda n, line: None
        rig.board.before = self._before

    def _before(self, n: int, line: str) -> None:
        board = self.rig.board
        self.also(n, line)
        if line.startswith("01") and n not in board.faults:
            board.faults[n] = "lost_reply"
            self.kept.append(board.language.spoken(board.language.do(board, line, really=False, wrong=False), 0, garbled=False))
            if self.goes_on:
                board._streams[-1].says(self.kept.pop(0), self.rig.clock.now + 0.01)


@pytest.mark.parametrize("device, fault, identify", [
    (1, "", True), (1, "lost_reply", True), (1, "cable", True), (1, "cable", False), (QUIET, "", True), (QUIET, "lost_reply", True)])
def test_an_answer_to_a_question_from_before_it_says_nothing_about_now(device, fault, identify):
    """Four late answers, one after the other, say that the relay is off. But since then it was switched on by hand: maybe
    through a device that the file does not know, as that may be the same box."""
    rig = module(timeout_s=20, reply_timeout_ms=500, poll_s=60, **({} if identify else {"identify": None}))
    rig.board.places[QUIET, "register"] = {0: 0}
    s = in_control(rig)
    behind = Behind(rig)
    with pytest.raises(ExchangeFailed):
        rig.io.read(s, "dut_power")
    assert len(behind.kept) == 4
    said_off: list[float] = []

    def look(_n: int, _line: str) -> None:
        if states(rig)["dut_power"][1] == "off" and rig.board.outputs["dut_power"] == "on":
            said_off.append(rig.clock.now)

    def also(n: int, line: str) -> None:
        if line in ("01 05 00 00 FF 00", "07 06 00 00 00 01"):
            rig.board.change("dut_power", "on")
            behind.also, behind.goes_on = look, True
            if fault:
                rig.board.faults[n] = fault
    behind.also = also
    with contextlib.suppress(UncertainExecution):
        written(rig, s, *(("coil", 0, 1) if device == 1 else ("register", 0, 1)), device=device)
    for _ in range(100):
        look(0, "")
        assert not said_off, rig.io.view()
        rig.pass_time(0.1)
        if rig.clock.now % 5 < 0.1:
            with contextlib.suppress(ExchangeFailed):
                rig.io.read(s, "dut_power")
    if fault != "cable":                                        # (then everything may have been made safe)
        assert states(rig)["dut_power"] == ("away", "on") and rig.io.view().controller == s


@pytest.mark.parametrize("answered", ["at once", "after the raw one"])
def test_a_command_of_the_file_after_it_is_a_change_again(answered):
    """The same command as before the raw one. It is not just the same once more: late answers from between say 70."""
    rig = module(timeout_s=60, reply_timeout_ms=500, poll_s=60, inputs=None)       # (else a late answer may be about the board's
    s, fan = in_control(rig), rig.io._outs["fan"]                                  # temperature: they look the same)
    if answered == "at once":
        rig.io.set(s, "fan", 40)
        written(rig, s, "register", 4, 700)
        behind = Behind(rig)
    else:
        behind = Behind(rig)
        with pytest.raises(UncertainExecution):
            rig.io.set(s, "fan", 40)
        with pytest.raises(UncertainExecution):
            written(rig, s, "register", 4, 700)
    with pytest.raises(ExchangeFailed):
        rig.io.read(s, "fan")
    before, behind.goes_on = fan.reading, True
    with contextlib.suppress(UncertainExecution):
        rig.io.set(s, "fan", 40)
    for _ in range(300):
        assert fan.reading in (None, before) or fan.reading.value == rig.board.outputs["fan"] == 40.0, rig.io.view()
        rig.pass_time(0.1)
        if rig.clock.now % 5 < 0.1:
            with contextlib.suppress(ExchangeFailed):
                rig.io.read(s, "fan")
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s


@pytest.mark.parametrize("happens, error", [("locked", SafeStateLatched), ("decided before", StaleDecision), ("disk full", DsoError)])
def test_it_is_refused_and_nothing_is_written(happens, error):
    rig = module()
    s = in_control(rig)
    decided = rig.clock.now
    rig.clock.sleep(0.5)
    if happens == "disk full":
        rig.disk_full = True
    else:
        revision = rig.io.safe_state("somebody").revision
        if happens == "decided before":
            rig.io.rearm(s, revision)
    before = len(rig.board.received)
    with pytest.raises(error, match="the register was not written" if happens == "disk full" else None):
        rig.io.typed.write_register(s, 1, "register", 4, [400], decided_at=decided)
    assert not any(line[3:5] == "06" and line[-5:] == "01 90" for line in rig.board.received[before:])


def test_what_cannot_report_itself_is_not_safe_because_it_was_told_so_before():
    """The module has fallen silent. So of what is to be made safe there, it is sent only one thing at a time."""
    blind = {name: {"readback": "none"} for name in ("k1", "k2", "k3", "k4", "k5")}
    rig = Rig(CABLE, outputs=with_outputs(**blind))
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    written(rig, s, "register", 0, 50)
    rig.board.silent_modules = {1}
    rig.pass_time(1)
    results = {r.channel: r.outcome for _ in range(3) for r in rig.io.all_safe(s) if r.channel != "heater"}
    assert set(results.values()) == {"failed"} and set(rig.io.what_is_away()) >= set(blind)


def test_a_board_that_speaks_text_has_none():
    rig = Rig()
    s = rig.session(**WINDOW)
    for asks in (lambda: rig.io.typed.registers(s, 1, "register", 0, 1), lambda: written(rig, s, "register", 0, 1)):
        with pytest.raises(ValueError, match=r"Bench fixture \(Mega\) speaks text: it has lines, and no registers"):
            asks()
