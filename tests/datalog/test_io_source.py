"""An I/O board in a log: what the MetriDeck service knows of it, by the names in its description file. The board is a
simulated one behind a real service."""
from __future__ import annotations

import contextlib
import json
import re
import socket
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck.auxio.client import IoClient
from metrideck.cli import main
from metrideck.datalog import CsvLogWriter, IoSource, LogDefinition, LogRunner, ReadingRef, TriggerRule, header_units
from metrideck.datalog.runner import pc_now, with_the_names_known
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, ProtocolError
from metrideck.outputs.sim import SimInstrument

from auxio.rig import MODBUS, described
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, make_service, wait_until  # noqa: F401  (fixtures)
from service.io_rig import TcpBoard

BOTH = {"t_board": (23.5, None), "lid": (0.0, None)}


@pytest.fixture
def source(io):  # noqa: F811
    io.board.set_input("t_board", 23.5)
    made = IoSource(io.client("MetriDeck log"), "fixture")
    wait_until(lambda: made.read(["t_board", "lid"]) == BOTH, timeout=5)
    return made


class Log:
    """One that runs: `rows` of it, and what is in its files afterwards."""

    def __init__(self, folder: Path, sources: dict, readings: str, rows: int = 2, *triggers: str, after=None) -> None:
        wanted = LogDefinition("bench", tuple(map(ReadingRef.parse, readings.split())), 0.2, max_rows=rows,
                               triggers=tuple(map(TriggerRule.parse, triggers)))
        self.definition = with_the_names_known(wanted, sources)
        writer = CsvLogWriter(folder, self.definition, sources, started=pc_now(), units=header_units(wanted, sources))
        runner = LogRunner(self.definition, sources, writer,
                           on_row=lambda row: after(row["row"]) if after is not None else None)
        self.reason = runner.run()
        text = writer.csv_path.read_text("utf-8").splitlines()
        self.columns, self.cells = text[0].split(",")[2:], [line.split(",")[2:] for line in text[1:]]
        self.sidecar = json.loads(writer.sidecar_path.read_text("utf-8"))
        journal = [json.loads(line) for line in writer.journal_path.read_text("utf-8").splitlines()]
        self.events = [e for e in journal if e["kind"] != "delay"]              # (a slow machine makes a row late)

    def reasons(self) -> list[tuple[int, str, str]]:
        return [(e["row"], e["reading"], e["reason"]) for e in self.events if e["kind"] == "error"]


# ---- what a cell says ----------------------------------------------------------------------------------------------------
def test_named_values_are_numbers_and_the_column_says_so(io, source):  # noqa: F811
    assert source.units(["t_board", "lid", "dut_power"]) == {
        "t_board": "degC", "lid": "closed=0 open=1", "dut_power": "off=0 on=1"}
    io.board.set_input("lid", "open")
    wait_until(lambda: source.read(["lid"])["lid"] == (1.0, None), timeout=5)


def test_the_columns_of_a_log(source, tmp_path):
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board fixture:lid")
    assert log.columns == ["fixture.t_board [degC]", "fixture.lid [closed=0 open=1]"]
    assert log.cells == [["23.5", "0.0"]] * 2 and log.reason == "rows" and log.events == []


def test_the_order_in_the_file_counts_and_not_what_is_sent(make_io):  # noqa: F811
    """A relay that switches on with a 0, say."""
    outputs = {"dut_power": {"send": "K1 {value}", "reply": "OK", "values": {"on": 0, "off": 1}, "safe": "off"}}
    rig = make_io(outputs=outputs, reads=[{"send": "STATUS?", "reply": "K1={dut_power} T={t_board} LID={lid}"}])
    source = IoSource(rig.client(), "fixture")
    assert source.units(["dut_power"]) == {"dut_power": "on=0 off=1"}
    wait_until(lambda: source.read(["dut_power"])["dut_power"] == (1.0, None), timeout=5)
    rig.client("script").set("dut_power", "on")
    wait_until(lambda: source.read(["dut_power"])["dut_power"] == (0.0, None), timeout=5)


def test_an_output_is_what_the_board_says(io, source):  # noqa: F811
    assert source.units(["fan"]) == {"fan": "%"} and source.read(["fan"]) == {"fan": (100.0, None)}
    io.board.stuck["fan"] = 70.0
    wait_until(lambda: source.read(["fan"])["fan"] == (70.0, None), timeout=5)


def test_one_that_cannot_report_itself_is_what_it_was_told(make_io):  # noqa: F811
    fan = {"send": "FAN {value:.0f}", "reply": "OK", "min": 0, "max": 100, "unit": "%", "safe": 100, "readback": "none"}
    rig = make_io(reads=[{"send": "STATUS?", "reply": "K1={dut_power} T={t_board} LID={lid}"}],
                  outputs={"dut_power": described()["outputs"]["dut_power"], "fan": fan})
    source, script = IoSource(rig.client(), "fixture"), rig.client("script")
    script.set("fan", 40)
    assert source.read(["fan"]) == {"fan": (40.0, None)}
    assert source.snapshot()["fan"] == "cannot report itself: the log has what it was told last"
    assert not {"dut_power", "t_board"} & set(source.snapshot())


@pytest.mark.parametrize("name", ["half open, left", 'the "old" one', "two\nlines"])
def test_a_name_with_a_comma_is_still_one_column(make_io, tmp_path, name):  # noqa: F811
    import csv

    rig = make_io(inputs={"t_board": {"unit": "degC", "min": -40, "max": 150}, "lid": {"values": {name: 0, "open": 1}}})
    source = IoSource(rig.client(), "fixture")
    Log(tmp_path / "logs", {"fixture": source}, "fixture:lid fixture:t_board", 1)
    [path] = (tmp_path / "logs").glob("*.csv")
    with path.open(encoding="utf-8", newline="") as file:
        header, row = csv.reader(file)
    assert header[2:] == [f"fixture.lid [{' '.join(name.split())}=0 open=1]", "fixture.t_board [degC]"] and len(row) == 4


# ---- when there is nothing to write ----------------------------------------------------------------------------------------
def test_a_fault_leaves_the_cell_empty_and_says_why(io, source, tmp_path):  # noqa: F811
    io.board.set_input("t_board", "open")
    wait_until(lambda: source.read(["t_board"])["t_board"][0] is None, timeout=5)
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board fixture:lid", 1)
    assert log.cells == [["", "0.0"]]
    assert log.reasons() == [(0, "fixture.t_board", "fault: open")]


def test_the_log_goes_on_without_contact_and_has_the_values_again_with_it(io, source, tmp_path):  # noqa: F811
    """Contact counts as lost after `timeout_s`, 2 s."""
    at: dict[str, int] = {}

    def after(row: int) -> None:
        now = source.read(["t_board"])["t_board"]
        if row == 1:
            io.board.unplug()
        elif now[0] is None and "lost" not in at:
            at["lost"] = row
            io.board.plug_in()
        elif now[0] is not None and "lost" in at and "back" not in at:
            at["back"] = row
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board fixture:lid", 40, after=after)
    assert log.reason == "rows" and 1 < at["lost"] < at["back"] < 38
    empty = [n for n, row in enumerate(log.cells) if row == ["", ""]]
    assert empty and empty == list(range(empty[0], empty[-1] + 1)) and log.cells[-1] == ["23.5", "0.0"]
    (row, reading, why), *others = log.reasons()
    assert (row, reading) == (empty[0], "fixture.t_board") and why.startswith("No contact since ")
    assert [r for r, _, _ in others] == sorted([*empty, *empty])[1:]


def test_before_the_board_has_said_anything(make_io):  # noqa: F811
    rig = make_io(boot_delay_ms=1500)
    source = IoSource(rig.client(), "fixture")
    assert source.read(["t_board", "fan"]) == {"t_board": (None, "the board has not said anything yet"),
                                              "fan": (None, "the board has not said anything yet")}
    wait_until(lambda: source.read(["fan"])["fan"] == (100.0, None), timeout=8)


def test_its_port_is_lent_to_a_terminal(io, source):  # noqa: F811
    io.io.loan.to = "MetriDeck"             # (how that is done: `service.test_bare_port`)
    io.io._contact.closed()
    why = source.read(["fan"])["fan"][1]
    io.io.loan.to = ""
    assert why.startswith("MetriDeck has its port open as a terminal.")


def test_the_end_of_the_service_ends_the_log(io, source, tmp_path):  # noqa: F811
    def after(row: int) -> None:
        if row == 1:
            io.service.stop()
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board", 50, after=after)
    assert log.reason == "failed: lost connection to fixture" and len(log.cells) <= 4


# ---- it only looks -----------------------------------------------------------------------------------------------------------
def test_twenty_rows_a_second_ask_the_board_for_nothing_more(io, source):  # noqa: F811
    before, rows = len(io.board.received), 0
    until = time.monotonic() + 3
    while time.monotonic() < until:
        source.read(["t_board", "lid", "fan"])
        rows += 1
        time.sleep(0.05)
    assert len(io.board.received) - before <= 12 < 30 < rows            # (once a second, and whether it is still there)


def test_it_runs_beside_a_script_and_beside_the_window(io, source, as_process, tmp_path):  # noqa: F811
    with as_process(OTHER_PID):
        script = io.client("ripple_test.py")
    window = io.client("MetriDeck", kind="gui")
    script.set("fan", 40)

    def after(row: int) -> None:
        if row < 3:
            script.set("fan", 50 + row)
    log = Log(tmp_path, {"fixture": source}, "fixture:fan", 4, after=after)
    assert log.cells[-1] == ["52.0"]
    view = window.view()
    assert (view.controller_name, view.output("fan").responsible, view.output("fan").value) == ("ripple_test.py",) * 2 + (52.0,)
    source._client.close()                                          # its end makes nothing safe
    assert script.view().controller_name == "ripple_test.py" and io.board.outputs["fan"] == 52.0


def test_it_captures_nothing(source):
    with pytest.raises(ProtocolError, match="Bench fixture .Mega. has no waveforms"):
        source.capture()


# ---- what the sidecar says -----------------------------------------------------------------------------------------------------
def test_whose_values_those_are(io, source, tmp_path):  # noqa: F811
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board", 3, after=lambda _row: io.board.set_input("t_board", 30))
    of_it = log.sidecar["instruments"]["fixture"]
    assert (of_it["model"], of_it["identity"]) == ("bench-fixture", "Bench fixture (Mega), as fixture.yaml describes it")
    assert of_it["settings_at_start"] == {"poll_s": "1", "description": source.snapshot()["description"]}
    assert len(source.snapshot()["description"]) == 64 and str(tmp_path) not in json.dumps(log.sidecar["instruments"])
    assert [e for e in log.events if e["kind"] == "settings_change"] == []


def test_a_board_that_reports_by_itself_is_not_asked(make_io):  # noqa: F811
    rig = make_io(reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}])
    assert "poll_s" not in IoSource(rig.client(), "fixture").snapshot()


def test_a_modbus_module(make_io):  # noqa: F811
    rig = make_io(MODBUS)
    source = IoSource(rig.client(), "fixture")
    assert source.units(["door", "heater", "t_sink"]) == {"door": "off=0 on=1", "heater": "%", "t_sink": "degC"}
    wait_until(lambda: source.read(["door"])["door"] == (0.0, None), timeout=8)
    assert source.snapshot()["poll_s"] == "1"


def test_a_channel_that_the_board_in_the_service_does_not_have(source):
    """The file has it by now, but the service still goes by what it said before."""
    with pytest.raises(ValueError, match="bench-fixture has no channel 't_bord'; did you mean 't_board'?"):
        source.units(["t_bord"])
    with pytest.raises(ValueError, match="no channel"):
        source.places("humidity")


# ---- triggers on named values --------------------------------------------------------------------------------------------------
def test_the_row_in_which_the_value_appears_gets_a_bookmark(io, source, tmp_path):  # noqa: F811
    """Not every row in which it is still so."""
    def after(row: int) -> None:
        if row in (1, 12, 20):
            io.board.set_input("lid", "closed" if row == 12 else "open")
    log = Log(tmp_path, {"fixture": source}, "fixture:t_board fixture:lid", 30, "fixture:lid is open:bookmark", after=after)
    lid = [row[1] for row in log.cells]
    appears = [n for n in range(1, len(lid)) if lid[n] == "1.0" and lid[n - 1] == "0.0"]
    marks = [(e["row"], e["reading"], e["value"], e["rule"]) for e in log.events if e["kind"] == "bookmark"]
    assert len(appears) == 2 and marks == [(n, "fixture:lid", 1.0, "fixture:lid is open") for n in appears]


def test_what_cannot_be_is_refused_before_there_is_a_file(source, tmp_path):
    def refusal(trigger: str) -> str:
        with pytest.raises(ValueError) as refused:
            Log(tmp_path / "logs", {"fixture": source}, "fixture:t_board fixture:lid", 1, trigger)
        return str(refused.value)
    assert refusal("fixture:lid is ajar") == "fixture:lid is ajar: it can be closed or open"
    assert refusal("fixture:lid > 0.5") == 'fixture:lid > 0.5: its values have names: use "is" (closed, open)'
    assert refusal("fixture:lid outside 0.2..0.8").endswith('use "is" (closed, open)')
    assert refusal("fixture:t_board is 20") == "fixture:t_board is 20: its values are numbers: use >, < or outside"
    assert not (tmp_path / "logs").exists()


def test_the_log_itself_is_no_reason_not_to_end_the_script(io, source):  # noqa: F811
    """What "wait or stop" is about is whoever controls the board, and that is never a log."""
    source.read(["fan"])
    assert io.service.status_v2()["instruments"]["fixture"]["io"]["controller_name"] is None


@pytest.mark.parametrize("when", ["at once", "during the hello", "while it is described"])
def test_a_connect_can_be_given_up(io, when):  # noqa: F811
    """By another thread: it says so, and closes the sockets."""
    cancel, socks, asked, answers = threading.Event(), [], threading.Event(), threading.Event()
    done: list[object] = []
    ops = io.service._ops
    describe = ops["io_describe"]

    def slowly(*args):
        asked.set()
        answers.wait(10)
        return describe(*args)
    if when == "at once":
        cancel.set()
    elif when == "while it is described":
        ops["io_describe"] = slowly

    def connect() -> None:
        try:
            done.append(IoClient.connect(io.endpoint, "fixture", cancel=cancel, on_socket=socks.append))
        except DsoError as exc:
            done.append(str(exc))
    with io.io._lock if when == "during the hello" else contextlib.nullcontext():
        thread = threading.Thread(target=connect, daemon=True)
        thread.start()
        if when != "at once":
            wait_until(lambda: socks)
            assert when == "during the hello" or asked.wait(5)
            time.sleep(0.2)
            cancel.set()
            socks[0].shutdown(socket.SHUT_RDWR)
            socks[0].close()
        thread.join(5)
    answers.set()
    assert done == ["cancelled"]


# ---- metrideck log --------------------------------------------------------------------------------------------------------------
@pytest.fixture
def logs(tmp_path):
    def run(*args: str) -> tuple[int, str, str]:
        made = CliRunner().invoke(main, args, catch_exceptions=False)
        return made.exit_code, made.stdout, made.stderr
    run.folder = tmp_path / "out"
    return run


def test_metrideck_log(io, source, logs):  # noqa: F811
    code, out, err = logs("log", "--read", "fixture:lid", "--read", "fixture:t_board", "--read", "fixture:fan", "--every", "0.2",
                          "--rows", "2", "--trigger", "fixture:lid is CLOSED:bookmark", "--out", str(logs.folder))
    assert code == 0, err
    assert [line.split("  ", 1)[1] for line in out.splitlines()] == [
        "fixture.lid=closed  fixture.t_board=23.5 degC  fixture.fan=100 %"] * 2
    assert "bookmark row 0 fixture:lid: fixture:lid is closed" in err and err.count("bookmark") == 1
    [path] = logs.folder.glob("*.csv")
    assert path.read_text("utf-8").splitlines()[0] == \
        "time,elapsed_s,fixture.lid [closed=0 open=1],fixture.t_board [degC],fixture.fan [%]"
    sidecar = json.loads(path.with_suffix(".json").read_text("utf-8"))
    assert sidecar["definition"]["triggers"][0]["value"] == "closed" and sidecar["definition"]["triggers"][0]["threshold"] == 0.0
    wait_until(lambda: not [c for c in io.service.status_v2()["clients"] if c["name"] == "metrideck log"])


def test_once_it_is_closed_the_service_has_one_less(io):  # noqa: F811
    source = IoSource(io.client(), "fixture")
    source.read(["fan"])
    source.close()
    wait_until(lambda: io.service.status_v2()["clients"] == [])


def test_the_service_sees_that_it_is_the_log(io, logs, monkeypatch):  # noqa: F811
    names = []
    monkeypatch.setattr(IoSource, "snapshot", lambda _self: names.extend(c["name"] for c in io.service.status_v2()["clients"]) or {})
    assert logs("log", "--read", "fixture:fan", "--rows", "1", "--out", str(logs.folder))[0] == 0
    assert set(names) == {"metrideck log"}


def test_metrideck_log_as_json_has_the_numbers(source, logs):
    code, out, _err = logs("--json", "log", "--read", "fixture:lid", "--rows", "1", "--out", str(logs.folder))
    assert code == 0 and json.loads(out)["values"] == {"fixture.lid": 0.0}


@pytest.mark.parametrize("args, why", [
    (("--read", "fixture:lid", "--trigger", "fixture:lid is ajar"), "error: fixture:lid is ajar: it can be closed or open"),
    (("--read", "fixture:lid", "--trigger", "fixture:lid>0.5"), 'use "is" (closed, open)'),
    (("--read", "fixture:lids",), "bench-fixture has no channel 'lids'; did you mean 'lid'?"),
    (("--read", "hantek:ch1.vpp", "--trigger", "hantek:ch1.vpp is high"), "its values are numbers")])
def test_metrideck_log_refuses_what_cannot_be(io, logs, args, why):  # noqa: F811
    code, _out, err = logs("log", *args, "--rows", "1", "--out", str(logs.folder))
    assert code == 2 and why in err and not logs.folder.exists()


def test_a_board_at_an_address(make_io, logs):  # noqa: F811
    rig = make_io(served=TcpBoard, connection="tcp")
    source = IoSource(rig.client(), "fixture")
    wait_until(lambda: source.read(["fan"])["fan"][0] == 100.0, timeout=5)
    code, out, err = logs("log", "--read", "fixture:fan", "--rows", "1", "--out", str(logs.folder))
    assert code == 0 and "fixture.fan=100 %" in out, err


def test_a_simulated_one(io, logs):  # noqa: F811
    io.service.stop()
    code, out, err = logs("--fake", "log", "--read", "fixture:dut_power", "--read", "fixture:t_board", "--rows", "2", "--every", "0.2",
                          "--out", str(logs.folder))
    assert code == 0 and out.count("fixture.dut_power=off  fixture.t_board=") == 2, err


def test_metrideck_log_reads_supplies_and_loads(make_io, logs):  # noqa: F811
    """As the desktop does. Until 0.5 the command refused every instrument that has a description file."""
    make_io(power={"psu": SimInstrument(REGISTRY.get("siglent-spd3303x").profile)})
    code, out, err = logs("log", "--read", "psu:CH1.voltage", "--rows", "1", "--out", str(logs.folder))
    assert code == 0 and re.search(r"  psu\.CH1\.voltage=\S+ V$", out.rstrip()), err


def test_metrideck_log_ends_with_the_service(io, source, logs):  # noqa: F811
    threading.Timer(1.0, io.service.stop).start()
    code, _out, err = logs("log", "--read", "fixture:fan", "--rows", "50", "--every", "0.2", "--out", str(logs.folder))
    assert code == 2 and "failed: lost connection to fixture" in err


# ---- captures --------------------------------------------------------------------------------------------------------------------
class ScopeSource:
    """One that has waveforms."""

    id, model, lost = "hantek", "dso2d15", None

    def __init__(self) -> None:
        self.captured = 0

    def identity(self) -> str:
        return "scope"

    def units(self, readings):
        return dict.fromkeys(readings, "V")

    def hold(self, _wait_s):
        return contextlib.nullcontext()

    def snapshot(self):
        return {}

    def read(self, readings):
        return dict.fromkeys(readings, (1.0, None))

    def capture(self):
        self.captured += 1
        return "waveform", {}


@pytest.mark.parametrize("readings, more", [("fixture:lid", {"waveform_every": None}), ("fixture:lid hantek:ch1.vpp", {"waveform_every": 2})])
def test_a_board_starts_a_capture_on_the_scope_and_never_has_one_itself(source, tmp_path, readings, more):
    scope, saved = ScopeSource(), []
    refs = tuple(map(ReadingRef.parse, readings.split()))
    wanted = LogDefinition("bench", refs, 0.2, max_rows=2, **more, triggers=(
        () if more["waveform_every"] else (TriggerRule.parse("fixture:lid is closed"),)))
    sources = {"fixture": source, **({"hantek": scope} if len(refs) == 2 else {})}
    wanted = with_the_names_known(wanted, sources)
    writer = CsvLogWriter(tmp_path, wanted, sources, started=pc_now(), units=header_units(wanted, sources))
    LogRunner(wanted, sources, writer, capture_sources={"hantek": scope},
              save_capture=lambda _capture, _settings, instrument, row: saved.append((instrument, row)) or f"{row}.npz").run()
    assert saved == [("hantek", 1 if more["waveform_every"] else 0)] and scope.captured == 1
    assert '"error"' not in writer.journal_path.read_text("utf-8")
