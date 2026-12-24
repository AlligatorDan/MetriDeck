"""The simulated board: it answers as its file says, and fails as it is told."""
from __future__ import annotations

import pytest

from metrideck.auxio.link import open_link
from metrideck.auxio.sim import FAULTS, SimBoard
from metrideck.auxio.textlink import TextLink
from metrideck.errors import ExchangeFailed

from .rig import MODBUS, MODULE, described, profile


def linked(board: SimBoard) -> TextLink:
    link = TextLink(board.profile, board.connect, clock=board.clock, sleep=board.clock.sleep)
    link.open()
    return link


def opened(**kw) -> tuple[SimBoard, TextLink]:
    board = SimBoard(profile(), **kw)
    return board, linked(board)


def test_it_answers_as_the_file_says():
    board, link = opened()
    link.set("dut_power", "on")
    board.set_input("t_board", 80)
    r = link.poll(0)
    assert (r["dut_power"].value, r["fan"].value, r["t_board"].value) == ("on", 100.0, 80.0)
    board.set_input("t_board", "open")
    assert link.poll(0)["t_board"].fault == "open"
    assert board.received == ["ID?", "K1 1", "STATUS?", "STATUS?"]
    assert [change[1:] for change in board.history] == [("dut_power", "on")]
    assert board.clock.now < 0.1


def test_what_it_starts_with():
    board, link = opened()
    r = link.poll(0)
    assert board.outputs == {"dut_power": "off", "fan": 100.0}
    assert (r["t_board"].value, r["lid"].value) == (55.0, "closed")         # the middle of its range, its first name


def test_an_input_that_it_does_not_have():
    board, _link = opened()
    for name, value in [("t_bord", 1), ("lid", "ajar"), ("t_board", 999), ("t_board", "shorted")]:
        with pytest.raises(ValueError):
            board.set_input(name, value)
    board.set_input("t_board", "nan")                                       # what a library says without a probe
    assert linked(board).poll(0)["t_board"].fault == "invalid"


@pytest.mark.parametrize("fault, happens, answered", [
    ("lost_command", False, False), ("lost_reply", True, False), ("late_reply", True, False),
    ("garbled_reply", True, False), ("ignored", False, True), ("cable", False, False)])
def test_each_fault_does_what_its_name_says(fault, happens, answered):
    assert fault in FAULTS
    board, link = opened()
    board.faults["K1 1"] = fault
    try:
        link.set("dut_power", "on")
        got = True
    except ExchangeFailed:
        got = False
    assert (board.outputs["dut_power"] == "on", got) == (happens, answered)
    if fault != "cable":
        link.set("dut_power", "on")                                         # once only, and back in step
        assert board.outputs["dut_power"] == "on"


def test_a_fault_at_the_nth_exchange():
    board, link = opened()
    board.faults[2] = "ignored"
    for value in ("on", "off", "on"):                                       # exchanges 1, 2 and 3 (0 was ID?)
        link.set("dut_power", value)
    assert [change[2] for change in board.history] == ["on"]


def test_one_wrong_reply():
    board, link = opened()
    link.set("dut_power", "on")
    board.faults["STATUS?"] = "wrong_reply"
    assert link.poll(0)["dut_power"].value == "off"
    assert link.poll(0)["dut_power"].value == "on" and board.outputs["dut_power"] == "on"


def test_a_restart_in_the_middle():
    board, link = opened()
    link.set("dut_power", "on")
    link.set("fan", 20.0)
    board.faults["STATUS?"] = "restart"
    with pytest.raises(ExchangeFailed):
        link.poll(0)
    assert board.outputs == {"dut_power": "off", "fan": 100.0}
    board.clock.sleep(1.0)
    link.open()
    assert link.poll(0)["dut_power"].value == "off"


def test_the_timer_of_its_firmware():
    board, link = opened()
    link.set("dut_power", "on")
    board.clock.sleep(10)
    assert board.outputs["dut_power"] == "on"                               # it starts with the first sign of life
    link.keepalive(2000)
    board.clock.sleep(1.9)
    assert board.outputs["dut_power"] == "on"
    board.clock.sleep(0.2)
    assert board.outputs == {"dut_power": "off", "fan": 100.0}
    assert board.history[-1][0] == pytest.approx(12.0, abs=0.1)
    link.set("dut_power", "on")                                             # it waits for new commands, and takes them
    link.keepalive(2000)
    assert board.outputs["dut_power"] == "on"


def test_a_firmware_without_the_timer_that_its_file_promises():
    board, link = opened(timer=False)
    link.set("dut_power", "on")
    link.keepalive(2000)
    board.clock.sleep(100)
    assert board.outputs["dut_power"] == "on"


def test_a_hang_takes_its_timer_along():
    board, link = opened()
    link.set("dut_power", "on")
    link.keepalive(2000)
    board.faults["STATUS?"] = "hang"
    for _ in range(3):
        with pytest.raises(ExchangeFailed):
            link.poll(0)
    board.clock.sleep(100)
    assert board.outputs["dut_power"] == "on"
    board.restart()
    board.clock.sleep(1.0)
    link.open()
    assert board.outputs["dut_power"] == "off"


def test_any_message_is_a_sign_of_life_if_the_file_says_so():
    board = SimBoard(profile(keepalive="any"))
    link = linked(board)
    link.set("dut_power", "on")
    for _ in range(5):
        board.clock.sleep(1.5)
        link.poll(0)
    assert board.outputs["dut_power"] == "on"
    board.clock.sleep(2.1)
    assert board.outputs["dut_power"] == "off"


def test_it_restarts_when_it_is_connected():
    board = SimBoard(profile())
    board.restarts_on_connect = 1.5
    board.outputs["dut_power"] = "on"
    linked(board)
    assert board.clock.now >= 1.5 and board.outputs["dut_power"] == "off"


def test_boards_with_other_ways_to_answer():
    reads = [{"send": "S", "regex": r"^(?P<dut_power>\d);(?P<fan>[\d.]+)$", "example": "1;40"},
             {"send": "J", "json": True, "channels": ["t_board", "lid"]}]
    board = SimBoard(profile(reads=reads, safe={"send": "SAFE", "reply": "OK"}))
    link = linked(board)
    link.set("dut_power", "on")
    link.set("fan", 55.0)
    assert [r.value for r in link.poll(0).values()] == ["on", 55.0]
    assert [r.value for r in link.poll(1).values()] == [55.0, "closed"]
    link.make_safe()
    assert board.outputs == {"dut_power": "off", "fan": 100.0}


def test_a_board_that_prints_its_values_by_itself():
    board = SimBoard(profile(outputs=None, actions=None, identify=None, keepalive=None,
                             reads=[{"reply": "T={t_board} LID={lid}"}]))
    link = linked(board)
    board.set_input("t_board", 30)
    assert link.listen(1.5)["t_board"].value == 30.0


def test_what_it_does_not_understand_it_says():
    board, link = opened()
    link._stream.write(b"WHAT\n")
    board.clock.sleep(0.01)
    link.trace = lambda way, line: said.append((way, line))
    said: list = []
    link.set("fan", 50.0)
    assert ("?", "ERR what is WHAT") in said


def test_two_connections_after_each_other():
    board, link = opened()
    link.set("dut_power", "on")
    link.close()
    again = linked(board)
    assert again.poll(0)["dut_power"].value == "on"


def test_somebody_watches_before_each_exchange():
    seen = []
    board = SimBoard(profile())
    board.before = lambda n, line: seen.append((n, line))
    linked(board).set("fan", 40.0)
    assert seen == [(0, "ID?"), (1, "FAN 40")]


def test_every_file_gets_one():
    data = described()
    data["outputs"]["dut_power"]["readback"] = "none"
    data["reads"] = [{"send": "S", "reply": "FAN={fan} T={t_board} LID={lid}"}]
    from metrideck.auxio.profile import parse_io_profile

    board = SimBoard(parse_io_profile(data, source="test"))
    link = linked(board)
    link.set("dut_power", "on")
    assert board.outputs["dut_power"] == "on" and "dut_power" not in link.poll(0)


# ---- a Modbus module -----------------------------------------------------------------------------------------
@pytest.fixture(params=["modbus-rtu", "modbus-tcp"])
def module(request):
    def make(text: str = MODULE, **changes):
        board = SimBoard(profile(text, connection=request.param, **changes))
        link = open_link(board.profile, board.connect, clock=board.clock, sleep=board.clock.sleep)
        link.open()
        return board, link
    return make


def everything(link) -> dict:
    return {name: r.value if r.fault is None else r.fault for i in range(len(link.polls)) for name, r in link.poll(i).items()}


def test_a_module_answers_as_its_file_says(module):
    board, link = module()
    link.set("dut_power", "on")
    link.set("fan", 40.0)
    link.run("move", {"steps": -200.0})
    board.set_input("t_board", 24.6)
    assert everything(link) == {"dut_power": "on", "fan": 40.0, "t_board": 24.6, "lid": "closed"}
    board.set_input("t_board", "open")
    assert everything(link)["t_board"] == "open"
    assert board.received[:4] == ["01 03 00 28 00 01", "01 05 00 00 FF 00", "01 06 00 04 01 90", "01 06 00 09 FF 38"]
    assert [change[1:] for change in board.history] == [("dut_power", "on"), ("fan", 40.0)]


def test_the_example_of_the_design_with_two_modules_on_one_cable(module):
    board, link = module(MODBUS, outputs={**described(MODBUS)["outputs"],
                                          "far": {"register": 2, "type": "float32", "device_id": 7, "min": 0, "max": 5, "safe": 0}})
    link.set("far", 2.5)
    link.set("heater", 40.0)
    assert board.outputs == {"dut_power": "off", "heater": 40.0, "far": 2.5}
    said = everything(link)
    assert (said["far"], said["heater"], said["t_sink"], said["door"]) == (2.5, 40.0, 55.0, "off")


@pytest.mark.parametrize("fault, happens, answered", [
    ("lost_command", False, False), ("lost_reply", True, False), ("late_reply", True, False),
    ("garbled_reply", True, False), ("ignored", False, True), ("cable", False, False)])
def test_each_fault_of_a_module(module, fault, happens, answered):
    board, link = module()
    board.faults["01 05 00 00 FF 00"] = fault
    try:
        link.set("dut_power", "on")
        got = True
    except ExchangeFailed:
        got = False
    assert (board.outputs["dut_power"] == "on", got) == (happens, answered)
    if fault != "cable":
        link.set("dut_power", "on")
        assert board.outputs["dut_power"] == "on" and everything(link)["dut_power"] == "on"


def test_one_wrong_reply_of_a_module(module):
    board, link = module()
    link.set("dut_power", "on")
    board.faults["01 01 00 00 00 01"] = "wrong_reply"
    assert (everything(link)["dut_power"], everything(link)["dut_power"]) == ("off", "on")


def test_what_a_module_refuses(module):
    board, link = module()
    board.highest_register = 10
    with pytest.raises(ExchangeFailed, match="no register 20 .illegal data address"):
        link.poll(link.polls.index(("t_board",)))
    board.refuses["01 05 00 00 FF 00"] = "6"
    with pytest.raises(ExchangeFailed, match="busy"):
        link.set("dut_power", "on")
    with pytest.raises(ExchangeFailed, match="illegal data value"):
        link._write(link.profile.outputs["fan"].modbus, "1001", "fan", "fan", None)
    assert board.outputs == {"dut_power": "off", "fan": 100.0}


def test_the_timer_of_a_module(module):
    board, link = module()
    link.set("dut_power", "on")
    board.clock.sleep(1.9)
    link.poll(0)
    board.clock.sleep(1.9)
    assert board.outputs["dut_power"] == "on"
    board.clock.sleep(0.2)
    assert board.outputs["dut_power"] == "off"


def test_a_register_cannot_say_nan(module):
    board, _link = module()
    with pytest.raises(ValueError, match="t_board"):
        board.set_input("t_board", "nan")
