"""`metrideck io ...`, with a service and a simulated board, or a board behind a real socket."""
from __future__ import annotations

import dataclasses
import json
import re

import pytest
import yaml
from click.testing import CliRunner

from metrideck import cli_io
from metrideck.auxio.controller import BOARDS_FILE
from metrideck.auxio.profile import load_io_profile
from metrideck.cli import main
from metrideck.drivers.loader import REGISTRY
from metrideck.instruments.registry import _save, add_instrument, find_instrument, instruments_path, load_instruments

from auxio.rig import MODBUS, MODULE, TEXT, described

from .conftest import wait_until
from .io_rig import TcpBoard


@pytest.fixture
def run():
    return lambda *args: CliRunner().invoke(main, list(args))


@pytest.fixture
def tcp_board(tmp_path):
    """A board that answers at `address`, and its description, `file`. No service has it."""
    file = tmp_path / "fixture.yaml"
    file.write_text(TEXT.replace("connection: serial", "connection: tcp"), "utf-8")
    board = TcpBoard(load_io_profile(file))
    board.file = file
    board.set_input("t_board", 24.6)
    yield board
    board.switch_off()


# ---- set, status, safe ------------------------------------------------------------------------------------------
def test_set_leaves_it_on_and_status_says_what_happens_if_the_pc_fails(io, run):
    assert run("io", "set", "fixture", "dut_power", "on").output == "fixture dut_power: on\n"
    r = run("io", "status", "fixture")
    assert r.exit_code == 0, r.output
    assert "dut_power  on" in r.output and "safe: off" in r.output
    assert "By its file, it goes safe by itself after 2 s without contact" in r.output
    assert "24" not in r.output or "t_board" in r.output
    assert io.board.outputs["dut_power"] == "on"


def test_status_of_a_board_without_a_timer(make_io, run):
    make_io(keepalive=None)
    assert "Stays on if this PC fails" in run("io", "status", "fixture").output


def test_status_shows_the_last_error_and_how_many_there_were(io, run):
    io.board.refuses["K1 1"] = "interlock"
    for _ in range(2):
        r = run("io", "set", "fixture", "dut_power", "on")
        assert r.exit_code == 2 and "interlock" in r.output
    out = run("io", "status", "fixture").output
    assert "2 errors, the last" in out and "interlock" in out


def test_the_status_of_everything_says_who_uses_a_board_and_what_is_on(make_io, run):
    outputs = described()["outputs"]
    io = make_io(outputs={**outputs, "lamp": {**outputs["dut_power"], "send": "LAMP {value}", "readback": "none"}})

    def line() -> str:
        return next(x for x in run("status").output.splitlines() if x.startswith("fixture"))
    assert line().split(maxsplit=3)[3] == "free"
    c = io.client("a script")
    c.set("dut_power", "on")
    c.set("lamp", "on")
    assert re.search(r"controlled by a script \(PID \d+\)", line())
    assert "dut_power on by a script" in line() and "lamp on (told; it cannot report itself) by a script" in line()
    c.close()
    assert "free  (" in line() and "dut_power on by a script" in line()
    io.board.unplug()
    wait_until(lambda: "No contact since" in line(), timeout=6)
    assert "dut_power may be on by a script" in line()
    io.board.plug_in()
    wait_until(lambda: "open" in line(), timeout=6)
    assert "lamp: off was sent; it cannot report its" in run("io", "safe", "fixture").output
    assert "Safe State by" in line() and "until the board is enabled again" in line() and "dut_power" not in line()
    assert run("io", "rearm", "fixture").exit_code == 0
    wait_until(lambda: line().split(maxsplit=3)[3] == "free", timeout=5)


@pytest.mark.parametrize("removed", [False, True])
def test_the_status_of_everything_says_what_is_left_on_when_no_service_runs(make_io, run, tmp_path, removed):
    io = make_io(keepalive=None)
    assert "not running" not in run("status").output
    io.client().set("dut_power", "on")
    if removed:
        io.board.unplug()
        io.close_all()
        io.remove()
        wait_until(lambda: "fixture" not in io.service._slots, timeout=10)
        assert "nobody looks after it" in run("status").output
        io.service.stop()
    else:
        io.dies()
    notes = (tmp_path / BOARDS_FILE).read_bytes()
    r = run("status")
    assert r.exit_code == 0 and "service not running" in r.output, r.output
    assert "bench-fixture on COM7: dut_power" in r.output and "may not be at the safe value" in r.output
    assert "metrideck safe" in r.output and (tmp_path / BOARDS_FILE).read_bytes() == notes
    left = json.loads(run("--json", "status").stdout)["io_left"]
    assert [(b["model"], b["endpoint"]) for b in left] == [("bench-fixture", "COM7")] and "dut_power" in left[0]["outputs"]


def test_when_no_service_runs_and_everything_is_safe_there_is_nothing_to_say(io, run):
    run("io", "set", "fixture", "dut_power", "on")
    io.service.stop()
    assert run("status").output == "MetriDeck service not running\n"
    assert json.loads(run("--json", "status").stdout) == {"instruments": {}}


@pytest.mark.parametrize("text", ["{", "[]"])
def test_notes_that_cannot_be_read_are_said_and_left_alone(io, run, tmp_path, text):
    io.service.stop()
    (tmp_path / BOARDS_FILE).write_text(text, "utf-8")
    r = run("--json", "status")
    assert r.exit_code == 0 and "cannot be read" in r.stderr and json.loads(r.stdout) == {"instruments": {}}
    assert (tmp_path / BOARDS_FILE).read_text("utf-8") == text


def test_status_of_a_board_that_is_not_there(io, run):
    io.board.unplug()
    r = run("io", "status", "fixture")
    assert r.exit_code == 2 and "no contact with the board" in r.output


def test_as_json(io, run):
    assert json.loads(run("--json", "io", "set", "fixture", "fan", "40").output) == {
        "instrument": "fixture", "output": "fan", "value": 40.0, "unit": "%"}
    status = json.loads(run("--json", "io", "status", "fixture").output)
    assert status["contact"] == "open" and {o["channel"]: o["value"] for o in status["outputs"]} == {
        "dut_power": "off", "fan": 40.0}
    assert json.loads(run("--json", "io", "read", "fixture", "lid").output)["readings"]["lid"]["value"] == "closed"
    assert json.loads(run("--json", "io", "errors", "fixture").output)["errors"] == []


def test_a_value_it_cannot_have(make_io, run):
    make_io(outputs={"dac": {"send": "DAC {value:.1f}", "reply": "OK", "min": -10, "max": 10, "safe": 0}},
            reads=[{"send": "DAC?", "reply": "DAC={dac}"}], inputs=None, actions=None)
    assert run("io", "set", "fixture", "dac", "-5.5").output == "fixture dac: -5.5\n"       # no option of ours
    r = run("io", "set", "fixture", "dac", "11")
    assert r.exit_code == 2 and "from -10 to 10" in r.output


def test_a_mistake_in_a_command_leaves_the_board_as_it_is(io, run):
    run("io", "set", "fixture", "dut_power", "on")
    for args in (("set", "fixture", "fan", "200"), ("set", "fixture", "fam", "20"), ("set", "fixture", "lid", "open"),
                 ("run", "fixture", "move", "steps=9999"), ("check", "fixture", "fan=20", "lid=open"),
                 ("check", "fixture", "fan=20", "dut_power=maybe")):
        assert run("io", *args).exit_code == 2, args
    assert io.board.outputs == {"dut_power": "on", "fan": 100.0}


def test_safe_and_rearm(io, run):
    run("io", "set", "fixture", "dut_power", "on")
    r = run("io", "safe", "fixture")
    assert r.exit_code == 0 and "metrideck io rearm fixture" in r.output
    assert "dut_power: off (confirmed)" in r.output and "fan: 100 % (confirmed)" in r.output
    r = run("io", "set", "fixture", "dut_power", "on")
    assert r.exit_code == 2 and "rearm" in r.output
    assert run("io", "rearm", "fixture").exit_code == 0
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0


def test_safe_when_an_output_does_not_go_there(io, run):
    run("io", "set", "fixture", "dut_power", "on")
    io.board.stuck["dut_power"] = "on"
    r = run("io", "safe", "fixture")
    assert r.exit_code == 2 and re.search(r"dut_power: NOT SAFE: .*reads on", r.output) and "fan: 100 %" in r.output


# ---- read, run, errors ------------------------------------------------------------------------------------------
def test_read(io, run):
    io.board.set_input("t_board", 24.6)
    assert run("io", "read", "fixture", "t_board", "lid").output == "fixture t_board: 24.6 degC\nfixture lid: closed\n"
    io.board.set_input("t_board", "open")
    r = run("io", "read", "fixture", "t_board")
    assert r.exit_code == 2 and "t_board: fault: open" in r.output
    r = run("io", "read", "fixture", "t_bord")
    assert r.exit_code == 2 and "did you mean" in r.output


def test_run_an_action(io, run):
    assert run("io", "run", "fixture", "move", "steps=200").output == "fixture move: done\n"
    assert "MOVE 200" in io.board.received
    for given, words in (("step=200", "no parameter 'step'"), ("steps", "NAME=VALUE"), ("steps=9999", "from -5000")):
        r = run("io", "run", "fixture", "move", given)
        assert r.exit_code == 2 and words in r.output, r.output


def test_errors(io, run):
    assert run("io", "errors", "fixture").output == "fixture: no errors\n"
    io.board.refuses["K1 1"] = "interlock"
    for _ in range(3):
        run("io", "set", "fixture", "dut_power", "on")
    line = run("io", "errors", "fixture").output
    assert re.search(r"^\d\d:\d\d:\d\d  dut_power = on: the board said: interlock  \[sent: K1 1\]  "
                     r"\[received: ERR interlock\]  3 times since \d\d:\d\d:\d\d$", line.strip()), line


def test_errors_of_a_module_in_words_and_hex(make_io, run):
    io = make_io(MODBUS.replace("register: 4", "register: 40"))
    io.board.highest_register = 10
    assert run("io", "set", "fixture", "heater", "40").exit_code == 2
    out = run("io", "errors", "fixture").output
    assert "the module has no register 40 (illegal data address)" in out
    assert "[sent: 01 06 00 28 00 00 09 C2]" in out and "[received: 01 86 02 " in out     # (its safe value goes out first)


def test_two_modules_share_one_file(board_files, run):
    (board_files / "relay-module.yaml").write_text(MODBUS, "utf-8")
    REGISTRY.reload()
    r = run("instruments", "add", "relay-module", "COM9", "--id", "relays-b", "--option", "device_id=2")
    assert r.exit_code == 0, r.output
    assert REGISTRY.get("relay-module").io.with_options(
        find_instrument("relays-b").options_dict).settings.device_id == 2


# ---- the file in force is not the one on disk --------------------------------------------------------------------
def test_safe_while_the_file_is_being_edited(io, run):
    c = io.client("long test")
    c.set("dut_power", "on")
    c.set("fan", 40)
    io.edit("safe: 100", "safe: 20")
    REGISTRY.reload()
    r = run("io", "safe", "fixture")
    assert r.exit_code == 0 and "fan: 100 % (confirmed)" in r.output and "20" not in r.output, r.output


def test_safe_with_a_file_that_is_saved_half_way(io, run):
    io.client("long test").set("dut_power", "on")
    io.edit("outputs:", "outputs: [")
    REGISTRY.reload()
    r = run("io", "safe", "fixture")
    assert r.exit_code == 0 and "dut_power: off (confirmed)" in r.output, r.output
    assert io.board.outputs["dut_power"] == "off"
    r = run("io", "status", "fixture")
    assert r.exit_code == 0 and "dut_power  off" in r.output, r.output


@pytest.mark.parametrize("old, new, why", [("outputs:", "outputs: [", "io try"), ("safe: 100", "safe: 200", "0 to 100"),
                                          ("id: bench-fixture", "id: something-else", "no description file")])
def test_with_a_mistake_in_its_file_a_free_board_can_be_looked_at_and_made_safe(io, run, old, new, why):
    """No program uses it, so the file would count from now on."""
    assert run("io", "status", "fixture").exit_code == 0
    io.edit(old, new)
    REGISTRY.reload()
    r = run("io", "status", "fixture")
    assert r.exit_code == 0 and "dut_power  off" in r.output and "description file cannot be used" in r.output, r.output
    assert "To change something:" in r.output and why in r.output, r.output
    for args, said in ((("read", "fixture", "lid"), "lid: closed"), (("errors", "fixture"), "no errors"),
                       (("safe", "fixture"), "fan: 100 % (confirmed)"), (("rearm", "fixture"), "enabled again")):
        r = run("io", *args)
        assert r.exit_code == 0 and said in r.output, r.output
    history = list(io.board.history)
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 2 and io.board.history == history
    io.edit(new, old)
    REGISTRY.reload()
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0
    assert "cannot be used" not in run("io", "status", "fixture").output


def test_an_output_that_has_another_name_in_the_new_file(io, run):
    io.client("long test").set("fan", 40)
    io.edit("dut_power", "relay")
    REGISTRY.reload()
    assert run("io", "read", "fixture", "dut_power").output == "fixture dut_power: off\n"
    r = run("io", "read", "fixture", "relay")
    assert r.exit_code == 2 and "relay" in r.output
    assert io.board.outputs["fan"] == 40.0


# ---- damaged notes -----------------------------------------------------------------------------------------------
def test_after_damaged_notes_a_board_is_locked_until_it_is_enabled(io, run, tmp_path):
    io.dies()
    (tmp_path / BOARDS_FILE).write_bytes(b"\x00" * 30)
    io.start()
    r = run("io", "set", "fixture", "dut_power", "on")
    assert r.exit_code == 2 and "damaged" in r.output and "rearm" in r.output, r.output
    assert "damaged" in run("status").output and io.board.outputs["dut_power"] == "off"
    assert run("io", "rearm", "fixture").exit_code == 0
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0


# ---- taking it out of the instrument list ------------------------------------------------------------------------
def configured() -> bool:
    return any(c.id == "fixture" for c in load_instruments())


@pytest.fixture
def out_of_reach(make_io, run):
    """The relay was on when the cable was pulled."""
    io = make_io(keepalive=None)
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0
    io.board.unplug()
    wait_until(lambda: "No contact since" in run("status").output, timeout=6)
    return io


@pytest.mark.parametrize("args", [(), ("--json",)])
def test_a_board_out_of_reach_that_may_be_on_is_not_removed_without_a_word(out_of_reach, run, args):
    r = run(*args, "instruments", "remove", "fixture")
    assert r.exit_code == 2 and "dut_power" in r.output and "no contact" in r.output and "--yes" in r.output, r.output
    assert configured()
    assert run(*args, "instruments", "remove", "fixture", "--yes").exit_code == 0 and not configured()


@pytest.mark.parametrize("answer", ["y", "n", ""])
def test_a_person_is_asked(out_of_reach, monkeypatch, answer):
    monkeypatch.setattr("metrideck.cli._somebody_can_answer", lambda: True)
    r = CliRunner().invoke(main, ["instruments", "remove", "fixture"], input=f"{answer}\n")
    assert "dut_power" in r.output and "Remove it all the same?" in r.output
    assert configured() is (answer != "y") and (r.exit_code == 0) is (answer == "y")


def test_nobody_is_asked_about_a_board_that_can_be_reached(make_io, run):
    """It is made safe then."""
    io = make_io(keepalive=None)
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0
    assert run("instruments", "remove", "fixture").exit_code == 0 and not configured()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=6)


def test_nor_about_one_that_was_safe(make_io, run):
    io = make_io(keepalive=None)
    run("io", "status", "fixture")
    io.board.unplug()
    assert run("instruments", "remove", "fixture").exit_code == 0 and not configured()


@pytest.mark.parametrize("damaged", [False, True])
def test_without_a_service_its_notes_count(make_io, run, tmp_path, damaged):
    io = make_io(keepalive=None)
    io.client().set("dut_power", "on")
    io.dies()
    if damaged:
        (tmp_path / BOARDS_FILE).write_bytes(b"{")
    r = run("instruments", "remove", "fixture")
    assert r.exit_code == 2 and ("damaged" if damaged else "dut_power") in r.output and configured(), r.output


@pytest.mark.parametrize("change", ["the file", "the list", "removed"])
def test_a_board_that_is_another_one_by_now_can_still_be_made_safe(make_io, run, change):
    io = make_io(keepalive=None)
    owner = io.client("long test")
    owner.set("dut_power", "on")
    if change == "the file":
        io.edit("connection: serial", "connection: tcp")
    elif change == "the list":
        io.configs[1] = dataclasses.replace(io.configs[1], port="COM9")
        _save(instruments_path(), io.configs[1:])
    else:
        io.remove()
    REGISTRY.reload()
    status = run("io", "status", "fixture")
    assert status.exit_code == 0 and "dut_power  on" in status.output and "COM7" in status.output, status.output
    refused = run("io", "set", "fixture", "fan", "40")
    assert refused.exit_code == 2 and io.board.outputs["fan"] == 100.0, refused.output
    r = run("io", "safe", "fixture")
    assert r.exit_code == 0 and "dut_power: off (confirmed)" in r.output and "COM7" in r.output, r.output
    assert io.board.outputs["dut_power"] == "off" and owner.view().latched


def test_without_its_file_a_board_is_only_looked_at_and_made_safe(io, run):
    (io.folder / "fixture.yaml").unlink()
    REGISTRY.reload()
    for args in (("set", "fixture", "dut_power", "on"), ("run", "fixture", "move", "steps=1"),
                 ("check", "fixture", "dut_power=on")):
        r = run("io", *args)
        assert r.exit_code == 2 and "description file" in r.output, r.output
    assert io.board.history == []
    assert run("io", "status", "fixture").exit_code == 0
    assert run("io", "safe", "fixture").exit_code == 0


# ---- an output that cannot report itself -------------------------------------------------------------------------
@pytest.fixture
def blind(make_io):
    outputs = described()["outputs"]
    outputs["dut_power"]["readback"] = "none"
    return make_io(outputs=outputs, reads=[{"send": "STATUS?", "reply": "FAN={fan} T={t_board} LID={lid}"}], timeout_s=0.5)


def test_what_cannot_report_itself_is_never_said_to_be_safe(blind, run):
    run("io", "set", "fixture", "dut_power", "on")
    r = run("io", "safe", "fixture")
    assert r.exit_code == 2 and "look at it" in r.output and "dut_power cannot report itself" in r.output, r.output
    found = json.loads(run("--json", "io", "safe", "fixture").output.splitlines()[0])
    assert found["safe"] is False and found["to_confirm"] == ["dut_power"]
    run("io", "rearm", "fixture")
    r = run("io", "check", "fixture", "dut_power=on", "fan=40")
    assert r.exit_code == 0 and "everything is at its safe value" not in r.output, r.output
    assert "dut_power was told its safe value" in r.output and "look at it" in r.output


# ---- the wrong instrument ---------------------------------------------------------------------------------------
def test_a_name_that_is_no_board_says_what_it_is(io, run):
    r = run("io", "status", "hantek")
    assert r.exit_code == 2 and "Hantek" in r.output and "not an I/O board" in r.output
    r = run("io", "status", "nothing")
    assert r.exit_code == 2 and "no instrument named 'nothing'" in r.output and "fixture" in r.output
    r = run("psu", "status", "fixture")
    assert r.exit_code == 2 and "metrideck io" in r.output


def test_simulated(board_files, run):
    assert run("io", "set", "bench-fixture", "dut_power", "on", "--fake").output == "bench-fixture dut_power: on\n"
    add_instrument("bench-fixture", "COM7", id="mine")
    assert run("--fake", "io", "read", "mine", "lid").output == "mine lid: closed\n"


# ---- try --------------------------------------------------------------------------------------------------------
def test_try_shows_each_line_and_switches_nothing(tcp_board, run):
    r = run("io", "try", str(tcp_board.file), tcp_board.address)
    assert r.exit_code == 0, r.output
    assert "> STATUS?\n< K1=0 FAN=100 T=24.6 LID=0\n" in r.output
    assert "dut_power = off    fan = 100 %    t_board = 24.6 degC    lid = closed" in r.output
    assert set(tcp_board.received) == {"ID?", "STATUS?"}


def test_try_shows_what_does_not_fit(tcp_board, run):
    tcp_board.file.write_text(tcp_board.file.read_text("utf-8").replace("T={t_board}", "TEMP={t_board}"), "utf-8")
    r = run("io", "try", str(tcp_board.file), tcp_board.address)
    assert r.exit_code == 2 and "? K1=0 FAN=100 T=24.6 LID=0\n" in r.output and "no reply that fits" in r.output


def test_try_waits_for_what_the_board_prints_by_itself(tmp_path, run):
    file = tmp_path / "printer.yaml"
    file.write_text(yaml.safe_dump(described(reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}])), "utf-8")
    r = run("io", "try", str(file), "--fake")
    assert r.exit_code == 0 and "dut_power = off    fan = 100 %" in r.output, r.output


def test_try_with_a_broken_file_opens_nothing(tcp_board, run):
    tcp_board.file.write_text(tcp_board.file.read_text("utf-8").replace("safe: 100", "safe: 200"), "utf-8")
    r = run("io", "try", str(tcp_board.file), tcp_board.address)
    assert r.exit_code == 2 and "0 to 100" in r.output and tcp_board.received == []


def test_try_does_not_disturb_the_service(make_io, run, tmp_path):
    io = make_io(served=TcpBoard, connection="tcp")
    assert run("io", "set", "fixture", "dut_power", "on").exit_code == 0
    before = len(io.board.received)
    r = run("io", "try", str(io.folder / "fixture.yaml"), io.board.address)
    assert r.exit_code == 2 and "fixture" in r.output and "in use" in r.output
    assert "ID?" not in io.board.received[before:]


@pytest.mark.parametrize("port, state, refused", [("/dev/ttyACM0", "open", False), ("COM3", "open", False),
                                                  ("tcp://{address}", "open", True), ("tcp://{address}", "closed", False)])
def test_try_does_not_stumble_over_the_ports_of_other_instruments(tcp_board, run, monkeypatch, port, state, refused):
    """Such as a meter on Linux, whose port is no address on the network."""
    status = {"instruments": {"other": {"port": port.format(address=tcp_board.address.removeprefix("tcp://")), "state": state}}}
    monkeypatch.setattr(cli_io.launch, "find_service", lambda: "there")
    monkeypatch.setattr(cli_io.launch, "fetch_status", lambda service, protocol: status)
    r = run("io", "try", str(tcp_board.file), tcp_board.address)
    assert (r.exit_code, "in use" in r.output) == ((2, True) if refused else (0, False)), r.output


def test_try_of_a_simulated_board(tcp_board, run):
    r = run("io", "try", str(tcp_board.file), "--fake")
    assert r.exit_code == 0 and "> STATUS?" in r.output and tcp_board.received == []
    r = run("io", "try", str(tcp_board.file))
    assert r.exit_code == 2 and "address" in r.output


@pytest.fixture
def make_module(tmp_path):
    """The same with a Modbus module."""
    boards = []

    def make(**changes) -> TcpBoard:
        file = tmp_path / "module.yaml"
        file.write_text(yaml.safe_dump(described(MODULE, connection="modbus-tcp", **changes), sort_keys=False), "utf-8")
        boards.append(TcpBoard(load_io_profile(file)))
        boards[-1].file = file
        return boards[-1]
    yield make
    for board in boards:
        board.switch_off()


@pytest.fixture
def tcp_module(make_module):
    board = make_module()
    board.set_input("t_board", 24.6)
    return board


def test_try_asks_a_module_for_every_channel_once(tcp_module, run):
    r = run("io", "try", str(tcp_module.file), tcp_module.address)
    assert r.exit_code == 0, r.output
    assert "01 01 00 00 00 01\n" in r.output and "01 01 01 00\n" in r.output                    # the coil, and off
    assert "dut_power = off    fan = 100 %    t_board = 24.6 degC    lid = closed" in r.output
    assert tcp_module.received == ["01 03 00 28 00 01", "01 01 00 00 00 01", "01 03 00 04 00 01", "01 03 00 14 00 01",
                                   "01 02 00 00 00 01"]


def test_try_says_which_channel_a_module_does_not_have(make_module, run):
    tcp_module = make_module(identify=None)
    tcp_module.highest_register = 19
    r = run("io", "try", str(tcp_module.file), tcp_module.address)
    assert r.exit_code == 2 and "the module has no register 20 (illegal data address)" in r.output, r.output
    assert "fan = 100 %    t_board = nothing heard" in r.output


@pytest.mark.parametrize("there", [False, True])
def test_try_with_channels_that_are_read_together(make_module, run, there):
    """The one that the module does not have is named, and the other is shown. Too long a question is no error."""
    module = make_module(outputs=None, actions=None, inputs={"a": {"register": 4}, "b": {"register": 5}})
    module.refuses = {"01 03 00 04 00 02": "3"} if there else dict.fromkeys(["01 03 00 04 00 02", "01 03 00 05 00 01"], "2")
    r = run("io", "try", str(module.file), module.address)
    assert r.exit_code == (0 if there else 2), r.output
    assert ("a = 0    b = 0" if there else "a = 0    b = nothing heard") in r.output
    assert ("the module has no register 5 (illegal data address)" in r.output) is not there
    assert [line for line in module.received if line.startswith("01 03 00 0")] == [
        "01 03 00 04 00 02", "01 03 00 04 00 01", "01 03 00 05 00 01"]              # nothing twice


def test_try_asks_each_module_that_can_only_be_written_to(make_module, run):
    """The question whether it is there is all that can be asked."""
    blind = {"safe": "off", "readback": "none"}
    module = make_module(outputs={"k1": {"coil": 0, **blind}, "k2": {"coil": 0, "device_id": 2, **blind}}, inputs=None,
                         actions=None)
    r = run("io", "try", str(module.file), module.address)
    assert r.exit_code == 0 and {line[:2] for line in module.received} == {"01", "02"}, r.output
    module.silent_modules.add(2)
    r = run("io", "try", str(module.file), module.address)
    assert r.exit_code == 2 and "device id 2" in r.output, r.output


# ---- check ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("timer, code, words", [(True, 0, "went safe by itself"), (False, 2, "did NOT go safe by itself")])
def test_check_finds_out_whether_the_timer_works(make_io, run, timer, code, words):
    io = make_io(timer=timer, timeout_s=2)                      # the file says in both cases that it has one
    r = run("io", "check", "fixture", "dut_power=on")
    assert r.exit_code == code and words in r.output, r.output
    assert not timer or "within 4 s without contact (by its file: after 2 s)" in r.output, r.output
    assert io.board.outputs["dut_power"] == "off"


@pytest.mark.parametrize("timer, code, words", [(True, 0, "went safe by itself"), (False, 2, "did NOT go safe by itself")])
def test_check_finds_out_whether_a_module_has_such_a_timer(make_io, run, timer, code, words):
    io = make_io(MODULE, timer=timer, timeout_s=2)
    r = run("io", "check", "fixture", "dut_power=on")
    assert r.exit_code == code and words in r.output, r.output
    assert io.board.outputs["dut_power"] == "off"


def test_check_finds_a_firmware_with_another_safe_value(make_io, run):
    io = make_io(timeout_s=2)
    io.board.firmware_safe["fan"] = 0.0
    r = run("io", "check", "fixture", "fan=40")
    assert r.exit_code == 2 and "fan: the board set it to 0 %, the file says 100 %" in r.output


def test_check_without_a_timer_or_without_an_output(make_io, run):
    make_io(keepalive=None)
    r = run("io", "check", "fixture", "dut_power=on")
    assert r.exit_code == 0 and "dut_power: set to on, reads on" in r.output and "stays on if this PC fails" in r.output


def test_check_needs_an_output_that_leaves_its_safe_value(io, run):
    for given in ((), ("dut_power=off",)):
        r = run("io", "check", "fixture", *given)
        assert r.exit_code == 0 and "whether it goes safe by itself was not looked at" in r.output, r.output


# ---- options that do not fit ------------------------------------------------------------------------------------
@pytest.mark.parametrize("option", ["timout_s=5", "timeout_s=0.1", "device_id=2", "stopbits=3"])
def test_an_option_that_does_not_fit_is_refused_when_the_board_is_added(io, run, option):
    before = instruments_path().read_text("utf-8")
    r = run("instruments", "add", "bench-fixture", "COM9", "--id", "second", "--option", option)
    assert r.exit_code == 2 and option.split("=")[0] in r.output, r.output
    assert instruments_path().read_text("utf-8") == before


def test_options_that_fit(io, run):
    r = run("instruments", "add", "bench-fixture", "COM9", "--id", "second", "--option", "timeout_s=3",
            "--option", "keep_outputs_on=true")
    assert r.exit_code == 0, r.output
    assert find_instrument("second").options_dict == {"timeout_s": 3, "keep_outputs_on": True}
