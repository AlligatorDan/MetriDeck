"""One Safe State for the whole bench: supplies, loads and I/O boards, in one service, in real time."""
from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from dataclasses import replace

import pytest

import metrideck
from metrideck.auxio import controller as controller_module
from metrideck.auxio import files
from metrideck.auxio import journal as journal_module
from metrideck.auxio.contact import steady
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, SafeStateError, SafeStateLatched
from metrideck.instruments.registry import InstrumentConfig
from metrideck.outputs import engine as engine_module
from metrideck.outputs.client import OutputClient
from metrideck.outputs.sim import SimInstrument
from metrideck.service import bench as bench_module
from metrideck.service import boards as boards_module
from metrideck.service import launch
from metrideck.service import server as server_module
from metrideck.service.bench import BenchResult
from metrideck.service.boards import Boards

from auxio.rig import MODULE, TEXT

from .conftest import raw_client, wait_until
from .io_rig import IoRig

ONE_OUTPUT, WITH_A_BLIND_ONE = "owon-spe6103", "siglent-spd3303x"
SECOND_BOARD = MODULE.replace("id: bench-fixture", "id: bench-module")


class Timed(SimInstrument):
    """`changes`: what its outputs really did, with the time."""

    def __init__(self, model: str) -> None:
        super().__init__(REGISTRY.get(model).profile)
        self.changes: list[tuple[float, str, str]] = []

    def _physical(self, channel: str, on: bool, *, kind: str = "physical") -> None:
        before = self.is_on(channel)
        super()._physical(channel, on, kind=kind)
        if before != on:
            self.changes.append((steady(), channel, "on" if on else "off"))


class Bench:
    """A supply, a load and two boards. Everything is switched on by a program of its own."""

    def __init__(self, make_io, supply: str = ONE_OUTPUT) -> None:
        self.supply, self.load = Timed(supply), Timed("siglent-sdl1020x")
        self.rig: IoRig = make_io(TEXT, power={"psu1": self.supply, "load1": self.load})
        self.rig.add_file("module", SECOND_BOARD)
        REGISTRY.reload()
        self.rig.register("module", "bench-module", "COM8")
        self.board = self.rig.board
        self._programs: list[OutputClient] = []
        self._held: list[threading.Event] = []

    @property
    def log(self) -> list[tuple[float, str]]:
        """What really happened to the outputs of all of them."""
        changes = [(at, f"{ident} {channel} {what}") for ident, sim in self.rig.power.items()
                   for at, channel, what in sim.changes]
        changes += [(at, f"{ident} {name} {value if isinstance(value, str) else format(value, 'g')}")
                    for ident, board in self.rig.boards.items() for at, name, value in board.history]
        return sorted(changes)

    def when(self, what: str) -> float:
        return next(at for at, happened in reversed(self.log) if happened == what)

    def program(self, ident: str) -> OutputClient:
        self._programs.append(OutputClient.connect(self.rig.endpoint, ident, name=f"the {ident} script"))
        return self._programs[-1]

    def supply_on(self) -> None:
        self.program("psu1").apply("CH1", on=True)

    def load_on(self) -> None:
        self.program("load1").apply_load(mode="CC", level=0.5, on=True)

    def relay_on(self, ident: str = "fixture") -> None:
        c = self.rig.client(f"the {ident} script", instrument=ident)
        c.set("fan", 40)
        c.set("dut_power", "on")

    def everything_on(self) -> None:
        self.supply_on()
        self.load_on()
        self.relay_on("fixture")
        self.relay_on("module")
        assert self.supply.is_on("CH1") and self.load.is_on("input")
        assert all(b.outputs["dut_power"] == "on" for b in self.rig.boards.values())

    def supply_hangs(self, seconds: float = 30.0) -> None:
        """It takes so long to do anything."""
        until, go = steady() + seconds, threading.Event()
        self._held.append(go)
        self.supply.hook = lambda _cmd, _conn: go.wait(max(0.0, until - steady()))

    def safe(self, name: str = "test") -> list[BenchResult]:
        try:
            return metrideck.bench_safe_state(name=name)
        except SafeStateError as exc:
            assert exc.results
            return exc.results

    def close(self) -> None:
        for go in self._held:
            go.set()
        for c in self._programs:
            c.abort()


@pytest.fixture
def make_bench(make_io):
    benches = []

    def make(**kw) -> Bench:
        benches.append(Bench(make_io, **kw))
        return benches[-1]
    yield make
    for b in benches:
        b.close()


@pytest.fixture
def bench(make_bench):
    return make_bench()


@pytest.fixture
def long_wait(monkeypatch) -> float:
    """Relays that wait would do so for 20 s here. An answer comes only once it is on record, and a busy PC's disk may take
    a second or two for that: so this is far enough away from "at once" to tell the two apart. Returns the limit."""
    monkeypatch.setattr(controller_module, "_POWER_OFF_WITHIN_S", 20.0)
    return 10.0


def outcomes(results) -> dict[tuple[str, str], str]:
    return {(r.instrument, r.channel): r.outcome for r in results}


# ---- the order --------------------------------------------------------------------------------------------------
def test_supplies_loads_and_fans_first_then_relays(bench):
    bench.everything_on()
    results = bench.safe()
    power_off = max(bench.when("psu1 CH1 off"), bench.when("load1 input off"))
    for board in ("fixture", "module"):
        assert power_off < bench.when(f"{board} dut_power off")
        assert bench.when(f"{board} fan 100") < bench.when(f"{board} dut_power off")
    assert outcomes(results) == {("psu1", "CH1"): "confirmed", ("load1", "input"): "confirmed",
                                 ("fixture", "dut_power"): "confirmed", ("fixture", "fan"): "confirmed",
                                 ("module", "dut_power"): "confirmed", ("module", "fan"): "confirmed"}


def test_relays_go_as_soon_as_a_slow_supply_is_off(bench, long_wait):
    bench.everything_on()
    bench.supply_hangs(1.6)
    t = steady()
    assert set(outcomes(bench.safe()).values()) == {"confirmed"}
    assert 0.5 < bench.when("psu1 CH1 off") - t < bench.when("fixture dut_power off") - t < long_wait
    assert bench.when("fixture fan 100") - t < 1.4 and bench.when("load1 input off") - t < 1.4


def test_a_board_whose_outputs_take_long_gets_that_time(bench, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 1.0)
    monkeypatch.setattr(bench_module, "_THERE_AND_BACK_S", 0.5)
    bench.rig.edit("    safe: off\n", "    safe: off\n    settle_ms: 1800\n")
    bench.relay_on()
    r = bench.safe()
    assert outcomes(r)[("fixture", "dut_power")] == "confirmed", r


def test_a_supply_that_does_not_answer_holds_relays_up_for_two_seconds_at_most(bench, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 5.0)
    bench.everything_on()
    bench.supply_hangs()
    t = steady()
    results = bench.safe()
    assert 1.8 < bench.when("fixture dut_power off") - t < 3.5
    assert bench.when("fixture fan 100") - t < 1.5
    assert results[0] == BenchResult("psu1", "CH1", "failed", "no answer within 5 s; it is still being tried")
    assert {r.outcome for r in results[1:]} == {"confirmed"} and 4.9 < steady() - t < 10.0


def test_a_supply_that_is_gone_holds_relays_up_only_until_that_is_known(bench, long_wait):
    bench.everything_on()

    def gone(_cmd, conn) -> None:
        conn.lost = True
        raise DsoError("the cable")
    bench.supply.hook = gone
    t = steady()
    results = bench.safe()
    assert bench.when("fixture dut_power off") - t < long_wait
    assert (results[0].instrument, results[0].outcome) == ("psu1", "failed") and "the cable" in results[0].detail


def test_a_board_that_does_not_answer_holds_nobody_up(bench):
    bench.everything_on()
    bench.board.unplug()
    t = steady()
    results = bench.safe()
    assert steady() - t < bench_module.WITHIN_S / 3
    assert {r.outcome for r in results if r.instrument != "fixture"} == {"confirmed"}
    assert [(r.instrument, r.outcome) for r in results[:2]] == [("fixture", "failed")] * 2


def test_without_a_supply_relays_wait_for_nobody(io, long_wait):
    io.client().set("dut_power", "on")
    t = steady()
    metrideck.bench_safe_state()
    assert io.board.outputs == {"dut_power": "off", "fan": 100.0} and steady() - t < long_wait


# ---- afterwards -------------------------------------------------------------------------------------------------
def test_everything_is_locked_afterwards_until_each_is_enabled(bench):
    bench.safe("the red button")
    for change in (bench.supply_on, bench.load_on, bench.relay_on):
        with pytest.raises(SafeStateLatched, match="the red button"):
            change()
    c = bench.program("psu1")
    c.rearm(c.view().stop_revision)
    c.apply("CH1", on=True)
    with pytest.raises(SafeStateLatched):
        bench.relay_on()


def test_two_at_once_both_get_an_answer(bench):
    bench.everything_on()
    bench.supply_hangs(0.5)
    answers = []
    threads = [threading.Thread(target=lambda n=n: answers.append(bench.safe(f"button {n}"))) for n in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert len(answers) == 2 and all(set(outcomes(a).values()) == {"confirmed"} and len(a) == 6 for a in answers)
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off")


def test_it_leaves_no_program_behind(bench):
    engine = bench.rig.service._slots["psu1"].engine
    before = set(engine._sessions)
    bench.safe()
    wait_until(lambda: not bench.rig.service._conns and set(engine._sessions) == before, timeout=5)


def test_what_was_switched_off_counts_even_if_the_engine_closes_right_after(bench, monkeypatch):
    def closed(*_args, **_kw):
        raise DsoError("psu1: closed")
    with monkeypatch.context() as patched:
        patched.setattr(bench.rig.service._slots["psu1"].engine, "end_session", closed)
        assert outcomes(bench.safe())[("psu1", "CH1")] == "confirmed"


def test_the_safe_state_of_one_instrument_leaves_the_others_alone(bench):
    bench.everything_on()
    bench.rig.client("other", instrument="fixture").safe_state()
    assert bench.supply.is_on("CH1") and bench.load.is_on("input")
    assert bench.rig.boards["module"].outputs["dut_power"] == "on"
    bench.program("psu1").safe_state()
    assert bench.load.is_on("input") and bench.rig.boards["module"].outputs["dut_power"] == "on"


# ---- whoever else uses the bench --------------------------------------------------------------------------------
def test_it_waits_for_nobody_who_has_the_oscilloscope(bench):
    bench.everything_on()
    holder = raw_client(bench.rig.endpoint, name="long capture")
    assert bench.rig.service.status_v1()["holder"]["name"] == "long capture"
    t = steady()
    with bench.rig.service._usb_mutex:                      # its transfer goes on meanwhile
        results = bench.safe()
    assert set(outcomes(results).values()) == {"confirmed"} and steady() - t < bench_module.WITHIN_S / 3
    assert bench.rig.service.status_v1()["holder"]["name"] == "long capture"
    assert bench.rig.service.status_v1()["usb"] == "closed"
    holder.close()


def test_a_board_that_is_being_removed_is_made_safe_too(bench):
    bench.everything_on()
    bench.rig.configs = [c for c in bench.rig.configs if c.id != "fixture"]
    bench.rig.save()
    threading.Thread(target=bench.rig.service.reload_instruments, daemon=True).start()
    wait_until(lambda: bench.rig.service._slots["fixture"].retiring, timeout=5)
    assert outcomes(bench.safe())[("fixture", "dut_power")] == "confirmed"
    assert bench.board.outputs["dut_power"] == "off"


@pytest.mark.parametrize("in_time", [True, False])
def test_a_board_whose_changed_file_is_just_being_taken_over_is_made_safe_too(bench, monkeypatch, in_time):
    """It has no controller for a moment."""
    service, closed, go_on = bench.rig.service, threading.Event(), threading.Event()
    make = service._boards._controller

    def slowly(*args, **kw):
        closed.set()
        go_on.wait(20)
        return make(*args, **kw)
    monkeypatch.setattr(service._boards, "_controller", slowly)
    monkeypatch.setattr(server_module, "_NEW_CONTROLLER_WAIT_S", 10.0 if in_time else 0.1)
    bench.supply_on()
    bench.rig.edit("safe: 100", "safe: 80")
    old = bench.rig.io
    opens = threading.Thread(target=service._look_at_the_file_of, args=("fixture",))
    opens.start()
    assert closed.wait(5) and old._worker.closing
    if in_time:
        threading.Timer(0.3, go_on.set).start()
    found = outcomes(bench.safe())
    assert not bench.supply.is_on("CH1") and found[("psu1", "CH1")] == "confirmed"
    assert found[("fixture", "dut_power")] == found[("fixture", "fan")] == ("confirmed" if in_time else "failed")
    go_on.set()
    opens.join(5)
    assert bench.rig.io is not old and bench.rig.io.view().latched is in_time
    assert bench.board.outputs["fan"] == (80.0 if in_time else 100.0)


# ---- what may still be on comes first ---------------------------------------------------------------------------
def test_what_failed_comes_first_then_what_nobody_can_confirm(make_bench):
    bench = make_bench(supply=WITH_A_BLIND_ONE)
    bench.everything_on()
    bench.board.unplug()
    results = bench.safe()
    order = [r.outcome for r in results]
    assert order == sorted(order, key=("failed", "unconfirmed", "confirmed").index)
    assert {r.outcome for r in results} == {"failed", "unconfirmed", "confirmed"}
    assert [(r.instrument, r.channel) for r in results if r.outcome == "unconfirmed"] == [("psu1", "CH3")]


def test_the_error_says_what_may_still_be_on(bench):
    bench.everything_on()
    bench.board.unplug()
    with pytest.raises(SafeStateError, match="fixture dut_power.*fixture fan") as caught:
        metrideck.bench_safe_state()
    assert len(caught.value.results) == 6


def test_a_board_that_nobody_looks_after_is_said_to_be_on(bench):
    bench.relay_on()
    bench.rig.dies()
    bench.rig.edit("outputs:", "outputs: [")                # its description can no longer be read
    REGISTRY.reload()
    bench.rig.start()
    results = bench.safe()
    left = [r for r in results if r.instrument == "bench-fixture on COM7"]
    assert [(r.channel, r.outcome) for r in left] == [("dut_power", "failed"), ("fan", "failed")]
    assert "nobody looks after" in left[0].detail and results[0].outcome == "failed"


def test_a_supply_that_is_no_longer_in_the_list_is_said_to_be_on(bench):
    bench.supply_on()
    bench.rig.dies()
    bench.rig.configs = [c for c in bench.rig.configs if c.id != "psu1"]
    bench.rig.save()
    bench.rig.start()
    first = bench.safe()[0]
    assert (first.instrument, first.channel, first.outcome) == (f"{ONE_OUTPUT} on COM20", "CH1", "failed")
    assert bench.supply.is_on("CH1")


def test_an_instrument_that_the_service_does_not_have_was_not_reached(bench):
    from metrideck.instruments.registry import add_instrument

    add_instrument("owon-spe6103", port="COM9", id="psu2")       # and nobody tells the service
    first = bench.safe()[0]
    assert (first.instrument, first.outcome) == ("psu2", "failed") and "service does not have it" in first.detail


def test_a_supply_that_a_plugin_drives_was_not_reached(bench):
    from dataclasses import replace

    from metrideck.drivers.loader import DriverRegistration

    model = replace(REGISTRY.get(ONE_OUTPUT).model, id="plugin-psu")
    REGISTRY.register(DriverRegistration(model=model, open_link=lambda _config: None))
    try:
        bench.rig.configs.append(InstrumentConfig("psu3", "plugin-psu", "COM11"))
        bench.rig.save()
        bench.rig.service.reload_instruments()
        first = bench.safe()[0]
    finally:
        bench.rig.remove("psu3")
        REGISTRY.unregister("plugin-psu")
    assert (first.instrument, first.outcome) == ("psu3", "failed") and "metrideck psu safe psu3" in first.detail


# ---- the service ------------------------------------------------------------------------------------------------
def goes_off_after_a_crash(bench: Bench) -> None:
    """A board whose first answers take long just then, as on a busy PC, is left alone until its own timer has run out (see
    `Contact`). `safe` says so, and it is made safe right after that."""
    first = bench.safe()
    assert all(r.outcome == "confirmed" or "no contact with the board" in r.detail for r in first), first
    wait_until(lambda: set(outcomes(bench.safe()).values()) == {"confirmed"}, timeout=10)
    assert not bench.supply.is_on("CH1") and not bench.load.is_on("input")
    assert all(b.outputs["dut_power"] == "off" for b in bench.rig.boards.values())


def test_after_a_crash_the_service_is_started_and_everything_goes_off(bench, monkeypatch):
    bench.everything_on()
    bench.rig.dies()
    assert bench.supply.is_on("CH1") and launch.find_service() is None

    def start(*_args, **_kw):
        bench.rig.start()
        return bench.rig.endpoint
    monkeypatch.setattr(launch, "start_service", start)
    goes_off_after_a_crash(bench)


def test_nothing_to_switch_off(spawn_env):
    assert metrideck.bench_safe_state() == []
    assert launch.find_service() is not None                # a service was started: something could have been on record


def test_if_the_service_goes_away_meanwhile_the_next_one_is_asked(bench):
    bench.everything_on()
    service, real, asked = bench.rig.service, bench.rig.service._ops["bench_safe"], []

    def first_time_the_connection_breaks(conn, h, payload):
        asked.append(h)
        if len(asked) == 1:
            conn.sock.shutdown(socket.SHUT_RDWR)
        return real(conn, h, payload)
    service._ops["bench_safe"] = first_time_the_connection_breaks
    assert set(outcomes(bench.safe()).values()) == {"confirmed"} and len(asked) == 2


def test_an_older_service_is_named(bench, monkeypatch):
    from metrideck.service import server

    monkeypatch.setattr(server, "FEATURES", [f for f in server.FEATURES if f != "bench_safe"])
    with pytest.raises(DsoError, match="older than this program.*metrideck psu safe"):
        metrideck.bench_safe_state()


# ---- when the service stops -------------------------------------------------------------------------------------
def test_when_the_service_stops_supplies_and_fans_go_first_too(bench):
    bench.everything_on()
    bench.supply_hangs(0.5)
    bench.rig.service.stop()
    power_off = max(bench.when("psu1 CH1 off"), bench.when("load1 input off"))
    for board in ("fixture", "module"):
        assert bench.when(f"{board} fan 100") < power_off < bench.when(f"{board} dut_power off")


def test_a_supply_that_does_not_answer_does_not_keep_the_relays_on_when_the_service_stops(bench):
    bench.everything_on()
    bench.supply_hangs(4.0)
    t = steady()
    bench.rig.service.stop()
    assert 1.8 < bench.when("fixture dut_power off") - t < 3.5 and bench.when("load1 input off") - t < 1.5


# ---- metrideck safe ---------------------------------------------------------------------------------------------
@pytest.fixture
def run():
    from click.testing import CliRunner

    from metrideck.cli import main

    return lambda *args: CliRunner().invoke(main, list(args))


def test_the_command_says_what_became_of_each_and_how_to_go_on(bench, run):
    bench.everything_on()
    r = run("safe")
    assert r.exit_code == 0, r.output
    assert set(r.stdout.splitlines()) == {
        "psu1 CH1: OFF (confirmed)", "load1 input: OFF (confirmed)", "fixture dut_power: safe (reads off)",
        "fixture fan: safe (reads 100)", "module dut_power: safe (reads off)", "module fan: safe (reads 100)"}
    for command in ("psu rearm psu1", "load rearm load1", "io rearm fixture", "io rearm module"):
        assert f"metrideck {command}" in r.stderr
        assert run(*command.split()).exit_code == 0
    bench.supply_on()
    bench.relay_on()


def test_the_command_names_what_may_still_be_on_first(make_bench, run):
    bench = make_bench(supply=WITH_A_BLIND_ONE)
    bench.everything_on()
    bench.board.unplug()
    r = run("safe")
    lines = r.stdout.splitlines()
    assert r.exit_code == 2 and len(lines) == 8
    assert all(line.startswith("fixture ") and "NOT SAFE: " in line and "no contact" in line for line in lines[:2])
    assert lines[2] == "psu1 CH3: OFF was sent; it cannot report itself: look at it"
    assert "fixture dut_power, fixture fan may still be on" in r.stderr
    assert "metrideck psu confirm-off psu1 --ch CH3" in r.stderr


def test_an_output_that_nobody_can_confirm_is_no_success(make_bench, run):
    make_bench(supply=WITH_A_BLIND_ONE)
    r = run("safe")
    assert r.exit_code == 2 and "error: psu1 CH3 cannot report itself" in r.stderr


def test_the_command_as_json(bench, run, monkeypatch):
    monkeypatch.setattr(journal_module, "_DISK_S", 20.0)           # a slow disk is said, and this is not about that
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 20.0)
    bench.everything_on()
    bench.board.unplug()
    r = run("--json", "safe")
    data = json.loads(r.stdout)
    assert r.exit_code == 2 and data["safe"] is False
    assert data["results"][0]["instrument"] == "fixture" and data["results"][0]["outcome"] == "failed"
    assert data["locked"] == {"psu1": "metrideck psu rearm psu1", "load1": "metrideck load rearm load1",
                              "fixture": "metrideck io rearm fixture", "module": "metrideck io rearm module"}
    assert data["record_errors"] == {}


def test_a_lock_that_is_not_on_record_is_said(bench, run):
    def full(*_args, **_kw):
        raise OSError("no space left")
    bench.rig.io._note._write = full
    r = run("safe")
    assert r.exit_code == 0 and "fixture" in r.stderr and "no space left" in r.stderr and "restarted service" in r.stderr


def test_nothing_to_switch_off_is_said(make_service, run):
    from metrideck.fake import FakeTransport

    make_service(lambda _r, _m: FakeTransport())
    r = run("safe")
    assert r.exit_code == 0 and "no supply, load or I/O board" in r.output
    assert run("--json", "safe").stdout.strip() == '{"safe": true, "results": [], "locked": {}, "record_errors": {}}'


def test_it_is_for_the_whole_bench_and_for_real_instruments(bench, run):
    bench.everything_on()
    r = run("-i", "psu1", "safe")
    assert r.exit_code == 2 and "metrideck psu safe psu1" in r.output
    r = run("--fake", "safe")
    assert r.exit_code == 2 and "simulated" in r.output
    assert bench.supply.is_on("CH1") and bench.board.outputs["dut_power"] == "on"


def test_records_that_cannot_be_read_do_not_hide_what_was_done(bench, monkeypatch):
    from metrideck.outputs.records import ObligationStore

    bench.everything_on()

    def busy(_self):
        raise PermissionError("in use")
    monkeypatch.setattr(ObligationStore, "entries", busy)
    results = bench.safe()
    assert results[0].outcome == "failed" and "in use" in results[0].detail and len(results) == 7
    assert not bench.supply.is_on("CH1")


@pytest.mark.filterwarnings("error")
def test_a_supply_whose_engine_is_closed_does_not_keep_the_boards_from_being_made_safe(bench, caplog):
    bench.everything_on()
    bench.rig.service._slots["psu1"].engine.close()
    bench.rig.service.stop()
    assert bench.board.outputs == {"dut_power": "off", "fan": 100.0} and not bench.load.is_on("input")
    assert "psu1: closed" in caplog.text


# ---- a program that fails ---------------------------------------------------------------------------------------
LATER = "goes safe once this program's supplies and loads are off, 2 s later at most"


class Program:
    """One program with a supply and a board, both switched on."""

    def __init__(self, bench: Bench, **supply) -> None:
        self.supply = OutputClient.connect(bench.rig.endpoint, "psu1", name="a script", **supply)
        self.board = bench.rig.client("a script")
        bench._programs.append(self.supply)
        self.board.set("dut_power", "on")
        self.board.set("fan", 40)
        self.supply.apply("CH1", on=True)


def relay_is(bench: Bench, state: str) -> None:
    wait_until(lambda: bench.board.outputs["dut_power"] == state, timeout=5)


def test_a_script_that_fails_takes_the_power_off_before_the_relay(bench):
    with pytest.raises(ZeroDivisionError):
        with metrideck.open_instrument("psu1") as psu, metrideck.open_instrument("fixture") as io:
            io.set("dut_power", "on")
            io.set("fan", 40)
            psu.apply_output("CH1", volts=5, amps=1, on=True)
            t = steady()
            1 / 0                                           # the board is closed first, the supply after it
    assert steady() - t < 1.5
    relay_is(bench, "off")
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off") < t + 1.5
    assert bench.when("fixture fan 100") < t + 0.5


@pytest.mark.parametrize("first", ["board", "supply"])
def test_a_program_that_is_killed(bench, first):
    program = Program(bench)
    ends = [program.board.abort, program.supply.abort]
    t = steady()
    for end in ends if first == "board" else reversed(ends):
        end()
        time.sleep(0.1)
    relay_is(bench, "off")
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off") < t + 1.5


def test_the_answer_says_that_the_relay_goes_later(bench):
    program = Program(bench)
    t = steady()
    results = program.board.close(clean=False)
    assert steady() - t < 1.5 and bench.board.outputs["dut_power"] == "on"
    assert {(r.channel, r.outcome, r.detail) for r in results} == {
        ("dut_power", "unconfirmed", LATER), ("fan", "unconfirmed", LATER)}
    program.supply.close(clean=False)
    relay_is(bench, "off")
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off")


def test_somebody_elses_supply_is_not_waited_for(bench):
    bench.supply_on()
    with bench.rig.raw(pid=4711) as send:
        assert send("io_set", output="dut_power", value="on", decided_at=steady())["ok"]
        t = steady()
    relay_is(bench, "off")
    assert bench.when("fixture dut_power off") - t < 1.5 and bench.supply.is_on("CH1")


def test_a_supply_that_stays_on_costs_two_seconds_and_no_more(bench):
    program = Program(bench)
    t = steady()
    program.board.close(clean=False)
    relay_is(bench, "off")
    assert 1.8 < bench.when("fixture dut_power off") - t < 2.6 and bench.supply.is_on("CH1")


def test_a_supply_that_is_left_on_on_purpose_is_not_waited_for_once_its_program_has_gone(bench):
    program = Program(bench, keep_outputs_on=True)
    t = steady()
    program.supply.abort()
    program.board.abort()
    relay_is(bench, "off")
    assert bench.when("fixture dut_power off") - t < 2.6 and bench.supply.is_on("CH1")


def test_a_supply_that_cannot_report_itself_costs_no_time(make_bench):
    bench = make_bench(supply=WITH_A_BLIND_ONE)
    program = Program(bench)
    program.supply.apply("CH3", on=True)
    t = steady()
    program.board.abort()
    program.supply.abort()
    relay_is(bench, "off")
    assert bench.when("psu1 CH3 off") < bench.when("fixture dut_power off") < t + 1.5


def test_a_clean_end_waits_for_nothing_and_switches_nothing(bench):
    program = Program(bench)
    t = steady()
    assert program.board.close() == [] and steady() - t < 1.5
    time.sleep(0.3)
    assert bench.board.outputs["dut_power"] == "on"


def test_the_next_program_gets_the_board_only_once_it_is_safe(bench):
    program = Program(bench)
    program.board.close(clean=False)
    closing = threading.Timer(0.5, program.supply.close, kwargs={"clean": False})
    closing.start()
    n = len(bench.log)
    bench.rig.client("the next one").set("dut_power", "on")
    closing.join()
    after = [what for _at, what in bench.log[n:]]
    assert after.index("psu1 CH1 off") < after.index("fixture dut_power off") < after.index("fixture dut_power on")


def test_a_script_can_try_again_right_away(bench):
    for attempt in range(3):
        with pytest.raises(ZeroDivisionError):
            with metrideck.open_instrument("psu1") as psu, metrideck.open_instrument("fixture") as io:
                io.set("dut_power", "on")
                psu.apply_output("CH1", volts=5, amps=1, on=True)
                1 / 0
    relay_is(bench, "off")
    assert [what for _at, what in bench.log] == ["fixture dut_power on", "psu1 CH1 on", "psu1 CH1 off",
                                                 "fixture dut_power off"] * 3


def test_a_safe_state_of_the_board_meanwhile_does_not_wait(bench):
    program = Program(bench)
    program.board.close(clean=False)
    t = steady()
    stop = bench.rig.client("somebody").safe_state()
    assert {r.outcome for r in stop.results} == {"confirmed"}
    assert bench.when("fixture dut_power off") - t < 1.5 and bench.supply.is_on("CH1")


def test_a_safe_state_of_the_bench_meanwhile_still_takes_the_power_off_first(bench):
    program = Program(bench)
    program.board.close(clean=False)
    bench.supply_hangs(0.5)
    assert set(outcomes(bench.safe()).values()) == {"confirmed"}
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off")


def test_what_does_not_go_safe_afterwards_is_said(bench, caplog):
    program = Program(bench)
    program.board.close(clean=False)
    bench.board.unplug()
    wait_until(lambda: any(r.levelname == "ERROR" and "fixture" in r.message and "dut_power" in r.message
                           for r in caplog.records), timeout=5)
    assert "dut_power" in bench.rig.note()["bench-fixture@com7"]["records"][0]["outputs"]
    assert any("no connection" in e.why or "connection is gone" in e.why for e in bench.rig.io.errors())


def test_a_board_that_is_to_stay_as_it_is_says_so(bench):
    program = Program(bench)
    keeps = bench.rig.client("a long test", instrument="module", keep_outputs_on=True)
    keeps.set("dut_power", "on")
    assert keeps.close(clean=False) == [] and program.supply.view().output("CH1").state == "on"
    time.sleep(0.2)
    assert bench.rig.boards["module"].outputs["dut_power"] == "on"


def test_a_board_with_nothing_on_waits_for_nothing(bench):
    bench.supply_on()
    c = bench.rig.client("a script")
    c.set("dut_power", "off")
    t = steady()
    assert c.close(clean=False) == [] and steady() - t < 1.5


def test_the_order_holds_after_an_earlier_safe_state_of_the_board(bench):
    c = bench.rig.client("somebody")
    c.rearm(c.safe_state().revision)
    program = Program(bench)
    program.board.close(clean=False)
    time.sleep(0.3)
    program.supply.close(clean=False)
    relay_is(bench, "off")
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off")


@pytest.mark.parametrize("off, view", [
    (True, {"state": "off"}), (False, {"state": "on"}), (False, {"state": "unknown"}),
    (False, {"state": "off", "needs_off": True}),                               # it has said so only once
    (True, {"state": "on", "responsible_pid": 2}),                              # somebody else's
    (True, {"state": "unknown", "reportable": False, "last_command": False}),
    (False, {"state": "unknown", "reportable": False, "last_command": True}),
    (False, {"state": "unknown", "reportable": False, "last_command": False, "uncertain": True}),
])
def test_when_the_power_is_off(off, view):
    from types import SimpleNamespace

    from metrideck.outputs.engine import OutputView

    known = {"channel": "CH1", "reportable": True, "settable": True, "last_command": None, "responsible": "x",
             "needs_off": False, "uncertain": False, "evidence_at": None, "responsible_pid": 1}
    engine = SimpleNamespace(view=lambda: SimpleNamespace(outputs=[OutputView(**{**known, **view})]))
    assert bench_module.power_off_of(1, [engine])() is off


# ---- the service stops, and a program goes on asking -----------------------------------------------------------
def test_nothing_goes_on_again_while_the_service_stops(bench):
    bench.everything_on()
    other, over = bench.rig.client("it waits for its turn"), threading.Event()

    def insists() -> None:
        while not over.is_set():
            try:
                other.set("dut_power", "on")
            except DsoError as exc:
                if "stopping" in str(exc) or "closed" in str(exc) or "connection" in str(exc):
                    return
    thread = threading.Thread(target=insists, daemon=True)
    thread.start()
    time.sleep(0.2)
    bench.rig.service.stop()
    over.set()
    thread.join(5)
    assert bench.board.outputs["dut_power"] == "off" and not bench.supply.is_on("CH1")
    assert [what for _at, what in bench.log if what.startswith("fixture dut_power")] == [
        "fixture dut_power on", "fixture dut_power off"]


# ---- a board that cannot be used -------------------------------------------------------------------------------
def with_options(rig: IoRig, **options) -> None:
    """As an instrument list may have it: written by hand, or the description file has changed since."""
    rig.configs = [replace(c, options=tuple(options.items())) if c.id == "fixture" else c for c in rig.configs]
    rig.save()


def test_a_board_with_an_option_that_does_not_fit_takes_nothing_else_away(bench, run, caplog):
    bench.supply_on()
    bench.relay_on()
    bench.rig.dies()
    with_options(bench.rig, timout_s=5)
    bench.rig.start()                                           # what it left on is still switched off
    assert any(r.levelname == "ERROR" and "fixture" in r.message and "timout_s" in r.message for r in caplog.records)
    with pytest.raises(DsoError, match="fixture cannot be used: .*timout_s"):
        bench.rig.client("a script")
    results = bench.safe()
    assert outcomes(results)[("psu1", "CH1")] == outcomes(results)[("module", "dut_power")] == "confirmed"
    mine = [r for r in results if r.instrument == "fixture"]
    assert [(r.channel, r.outcome) for r in mine] == [("all outputs", "failed")] and "timout_s" in mine[0].detail
    status = run("status")
    assert status.exit_code == 0 and "fixture cannot be used" in status.output and "timout_s" in status.output


def test_whoever_opens_it_is_told_why(bench, run):
    """And not that the service has to be restarted, which would not help."""
    with_options(bench.rig, timout_s=5)
    bench.rig.service.reload_instruments()
    wait_until(lambda: "fixture" not in bench.rig.service._slots)
    for command in (("io", "status", "fixture"), ("io", "safe", "fixture"), ("io", "read", "fixture", "lid")):
        r = run(*command)
        assert r.exit_code == 2 and "fixture cannot be used" in r.output and "timout_s" in r.output, r.output
    with pytest.raises(DsoError, match="fixture cannot be used: .*timout_s"):
        metrideck.open_instrument("fixture")


@pytest.mark.parametrize("opens", ["a program", "the status", "metrideck safe"])
def test_its_file_is_corrected_while_the_service_runs(bench, run, opens):
    bench.relay_on()
    bench.rig.dies()
    with_options(bench.rig, reply_timeout_ms=1000)              # (a quarter of `timeout_s` at most)
    bench.rig.start()
    assert "fixture cannot be used" in run("status").output
    bench.rig.edit("timeout_s: 2", "timeout_s: 3")
    assert "at most 750" in run("status").output
    bench.rig.edit("timeout_s: 3", "timeout_s: 5")
    if opens == "a program":
        with bench.rig.client("a script") as c:
            assert c.view().timeout_s == 5
    elif opens == "the status":
        assert "cannot be used" not in run("status").output
    else:
        assert run("safe").exit_code == 0
    wait_until(lambda: bench.board.outputs["dut_power"] == "off")      # what it had left on


def test_a_mistake_in_a_corrected_file_is_named(bench, run):
    with_options(bench.rig, timout_s=5)
    bench.rig.service.reload_instruments()
    wait_until(lambda: "fixture" not in bench.rig.service._slots)
    bench.rig.edit("archetype: io", "archetype: io\nbaudrat: 9600")
    assert "baudrat" in run("status").output


def test_a_slow_disk_holds_up_neither_the_status_nor_a_safe_state(bench, run, monkeypatch):
    with_options(bench.rig, timout_s=5)
    bench.rig.service.reload_instruments()
    wait_until(lambda: "fixture" not in bench.rig.service._slots)
    bench.supply_on()
    reads, looked = threading.Event(), []

    def why_unusable(config: InstrumentConfig) -> str:
        looked.append(bench.supply.is_on("CH1"))
        return "" if reads.wait(20) else "slow"
    monkeypatch.setattr(Boards, "why_unusable", staticmethod(why_unusable))
    try:
        since = time.monotonic()
        assert "psu1 CH1" in run("safe").output
        assert looked == [False]                                # only once everything else was off
        assert "fixture cannot be used" in run("status").output
        assert time.monotonic() - since < 5
    finally:
        reads.set()


@pytest.fixture
def slow(monkeypatch):
    """The disk hangs from now on, at the files of `slow.ident`s, until `slow.goes_on` is set."""
    class Slow:
        def __init__(self) -> None:
            self.goes_on, self.idents, self.asked = threading.Event(), set(), []

        def wait(self, model: str) -> None:
            self.asked.append(model)
            if model in self.idents:
                self.goes_on.wait(30)
    s = Slow()
    text_now = files.text_now

    def slowly(profile):
        text = text_now(profile)
        s.wait(profile.id)
        return text
    for module in (files, boards_module):               # (the service asks for itself, and `as_it_is_now` does)
        monkeypatch.setattr(module, "text_now", slowly)
    yield s
    s.goes_on.set()


@pytest.mark.parametrize("usable", [False, True])
def test_a_slow_disk_holds_up_no_other_board(bench, run, slow, usable):
    """`io safe` of a board that works does not wait for the file of another one, nor for its own."""
    bench.relay_on("module")
    if not usable:
        with_options(bench.rig, timout_s=5)
        bench.rig.service.reload_instruments()
        wait_until(lambda: "fixture" not in bench.rig.service._slots)

    def opens() -> None:
        with contextlib.suppress(DsoError):
            bench.rig.client("another script").close()
    slow.idents, slow.asked[:] = {"bench-fixture"}, []
    since = time.monotonic()
    waiting = threading.Thread(target=opens, daemon=True)
    waiting.start()
    wait_until(lambda: "bench-fixture" in slow.asked)
    r = run("io", "safe", "module")
    assert r.exit_code == 0 and bench.rig.boards["module"].outputs["dut_power"] == "off", r.output
    waiting.join(5)
    assert not waiting.is_alive() and time.monotonic() - since < 5
    r = run("io", "safe", "fixture")
    assert r.exit_code == (0 if usable else 2) and time.monotonic() - since < 6, r.output
    assert slow.asked.count("bench-fixture") == 1                   # (and it is not asked again and again meanwhile)


@pytest.mark.parametrize("then", ["removed", "corrected"])
def test_a_board_that_is_removed_while_its_file_is_read(bench, run, slow, then):
    """What was found out about it then is out of date."""
    with_options(bench.rig, timout_s=5)
    bench.rig.service.reload_instruments()
    wait_until(lambda: "fixture" not in bench.rig.service._slots)
    slow.idents, slow.asked[:] = {"bench-fixture"}, []
    assert "fixture cannot be used" in run("status").output
    slow.idents, since = set(), time.monotonic()                    # (the look above still hangs)
    if then == "removed":
        bench.rig.remove("fixture")
    else:
        with_options(bench.rig, timeout_s=5)
        bench.rig.service.reload_instruments()
    assert time.monotonic() - since < 5
    slow.goes_on.set()
    time.sleep(0.3)
    assert bench.rig.service._unusable == {}
    assert ("fixture" in bench.rig.service._slots) is (then == "corrected")
    r = run("safe")
    assert r.exit_code == 0 and "cannot be used" not in r.output, r.output


def test_a_file_that_was_edited_before_the_board_was_added(bench):
    """`instruments add` has looked at the file as it is now. So does the service."""
    bench.rig.edit("timeout_s: 2", "timeout_s: 5")
    bench.rig.configs.append(InstrumentConfig("second", "bench-fixture", "COM9", options=(("reply_timeout_ms", 1000),)))
    bench.rig.boards["second"] = bench.board
    bench.rig.save()
    bench.rig.service.reload_instruments()
    assert "second" in bench.rig.service._slots and not bench.rig.service._unusable


def test_an_option_that_does_not_fit_the_old_file_does_not_make_it_unusable(bench):
    """What it left on was switched on by the old file. If that cannot be used any more, the new one has to do."""
    bench.relay_on()
    bench.rig.dies()
    bench.rig.edit("timeout_s: 2", "timeout_s: 5")
    with_options(bench.rig, reply_timeout_ms=1000)
    REGISTRY.reload()
    bench.rig.start()
    wait_until(lambda: bench.board.outputs["dut_power"] == "off")
    assert not bench.rig.service._unusable


def test_what_is_added_after_a_board_that_cannot_be_used_is_there(bench):
    bench.rig.configs += [InstrumentConfig("second", "bench-fixture", "COM9", options=(("stopbits", 3),)),
                          InstrumentConfig("psu2", ONE_OUTPUT, "COM30")]
    bench.rig.save()
    bench.rig.service.reload_instruments()
    assert "psu2" in bench.rig.service._slots and "second" not in bench.rig.service._slots


@pytest.mark.filterwarnings("error")
def test_a_board_can_be_used_again_once_its_option_is_corrected(bench):
    with_options(bench.rig, stopbits=3)
    bench.rig.service.reload_instruments()
    wait_until(lambda: "fixture" not in bench.rig.service._slots)
    with_options(bench.rig, timeout_s=3)
    bench.rig.service.reload_instruments()
    bench.relay_on()
    assert bench.rig.io.profile.settings.timeout_s == 3
    assert {r.outcome for r in bench.safe()} == {"confirmed"}


# ---- what was left on by something that is no longer there -----------------------------------------------------
def out_of_reach(bench: Bench) -> None:
    """The cable is pulled with the relay on."""
    bench.relay_on()
    bench.board.unplug()
    wait_until(lambda: bench.rig.io.view().contact == "lost", timeout=5)
    for c in bench.rig.clients:
        c.abort()


def removed(bench: Bench) -> None:
    bench.rig.remove()
    wait_until(lambda: "fixture" not in bench.rig.service._slots, timeout=5)


def moved_to_another_port(bench: Bench) -> None:
    """The cable was pulled with the relay on, and the board is COM12 now."""
    out_of_reach(bench)
    board = bench.board
    removed(bench)
    board.plug_in()
    bench.rig.boards["moved"] = board
    bench.rig.configs.append(InstrumentConfig("moved", "bench-fixture", "COM12"))
    bench.rig.save()
    bench.rig.service.reload_instruments()


def test_a_person_can_say_that_what_was_left_on_is_off(bench, run):
    moved_to_another_port(bench)
    r = run("safe")
    assert r.exit_code == 2 and "bench-fixture on COM7 dut_power" in r.output
    assert "metrideck instruments forget COM7" in r.output and "metrideck instruments forget COM7" in run("status").output
    r = run("instruments", "forget", "com7")
    assert r.exit_code == 0 and "bench-fixture on COM7: dut_power" in r.output, r.output
    assert run("safe").exit_code == 0 and "COM7" not in run("status").output
    bench.rig.service.stop()
    bench.rig.start()                                           # nor does the next service know of it
    assert run("safe").exit_code == 0


def test_also_if_something_else_has_its_port_now(bench, run):
    """Windows gives the number to whatever is plugged in next."""
    moved_to_another_port(bench)
    bench.rig.configs.append(InstrumentConfig("meter", "fluke123", "COM7"))
    bench.rig.save()
    bench.rig.service.reload_instruments()
    assert run("safe").exit_code == 2
    r = run("instruments", "forget", "COM7")
    assert r.exit_code == 0 and "bench-fixture on COM7: dut_power" in r.output, r.output
    assert run("safe").exit_code == 0
    r = run("instruments", "forget", "COM7")
    assert r.exit_code == 2 and "nothing is on record" in r.output and "as meter" in r.output


def test_two_that_were_on_the_same_port_are_not_forgotten_together(bench, run):
    """A person has looked at one of them."""
    out_of_reach(bench)
    removed(bench)
    bench.rig.service._supply_records().save_state(
        f"{ONE_OUTPUT}@com7", model=ONE_OUTPUT, endpoint="COM7", identity="PSU-1", latch=None,
        records=[{"channel": "CH1", "by": "a script"}])
    r = run("instruments", "forget", "COM7")
    assert r.exit_code == 2 and f"--model {ONE_OUTPUT}" in r.output and "--model bench-fixture" in r.output, r.output
    assert "forget COM7 --model bench-fixture" in run("safe").output
    r = run("instruments", "forget", "COM7", "--model", "bench-fixture")
    assert r.exit_code == 0 and ONE_OUTPUT not in r.output
    r = run("safe")
    assert r.exit_code == 2 and f"{ONE_OUTPUT} on COM7" in r.output and "bench-fixture on COM7" not in r.output
    assert run("instruments", "forget", "COM7").exit_code == 0 and run("safe").exit_code == 0


def test_a_board_in_the_list_that_cannot_be_used_is_not_to_be_forgotten(bench, run):
    """It is corrected, and then made safe. Nobody is sent to a command that refuses."""
    out_of_reach(bench)
    bench.rig.dies()
    with_options(bench.rig, timout_s=5)
    bench.rig.start()
    for command in ("status", "safe"):
        output = run(command).output
        assert "dut_power" in output and "forget" not in output and "fixture cannot be used" in output.replace(
            "it cannot", "fixture cannot"), output
    r = run("instruments", "forget", "COM7")
    assert r.exit_code == 2 and "fixture" in r.output and "timout_s" in r.output and "remove it first" in r.output, r.output
    removed(bench)
    assert "metrideck instruments forget COM7" in run("safe").output
    assert run("instruments", "forget", "COM7").exit_code == 0


def test_that_does_not_lift_its_safe_state(bench, run):
    out_of_reach(bench)
    bench.safe()
    removed(bench)
    assert run("instruments", "forget", "COM7").exit_code == 0
    note = bench.rig.note()["bench-fixture@com7"]
    assert not note["records"] and note["latch"]


def test_the_same_for_a_supply(bench, run):
    bench.supply_on()
    bench.rig.dies()
    bench.rig.configs = [c for c in bench.rig.configs if c.id != "psu1"]
    bench.rig.save()
    bench.rig.start()
    assert "metrideck instruments forget COM20" in run("safe").output
    assert json.loads(run("--json", "instruments", "forget", "COM20").output) == {
        "forgotten": [{"model": ONE_OUTPUT, "endpoint": "COM20", "outputs": ["CH1"]}]}
    assert run("safe").exit_code == 0


def test_only_what_nobody_looks_after_can_be_forgotten(bench, run):
    bench.everything_on()
    for endpoint in ("COM7", "COM20"):
        r = run("instruments", "forget", endpoint)
        assert r.exit_code == 2 and "is in the instrument list" in r.output, r.output
    r = run("instruments", "forget", "COM99")
    assert r.exit_code == 2 and "nothing is on record" in r.output
    bench.rig.dies()
    bench.rig.start()                                           # both are still on record
    assert bench.rig.note()["bench-fixture@com7"]["records"]
    goes_off_after_a_crash(bench)
