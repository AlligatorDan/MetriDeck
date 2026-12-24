"""One Safe State for the whole bench: supplies, loads and I/O boards, in one service, in real time."""
from __future__ import annotations

import socket
import threading

import pytest

import metrideck
from metrideck.auxio.contact import steady
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, SafeStateError, SafeStateLatched
from metrideck.instruments.registry import InstrumentConfig
from metrideck.outputs.client import OutputClient
from metrideck.outputs.sim import SimInstrument
from metrideck.service import bench as bench_module
from metrideck.service import launch
from metrideck.service.bench import BenchResult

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


def test_relays_go_as_soon_as_a_slow_supply_is_off(bench):
    bench.everything_on()
    bench.supply_hangs(0.6)
    t = steady()
    assert set(outcomes(bench.safe()).values()) == {"confirmed"}
    assert 0.5 < bench.when("psu1 CH1 off") - t < bench.when("fixture dut_power off") - t < 1.7
    assert bench.when("fixture fan 100") - t < 0.5 and bench.when("load1 input off") - t < 0.5


def test_a_supply_that_does_not_answer_holds_relays_up_for_two_seconds_at_most(bench, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 3.0)
    bench.everything_on()
    bench.supply_hangs()
    t = steady()
    results = bench.safe()
    assert 1.8 < bench.when("fixture dut_power off") - t < 2.5
    assert bench.when("fixture fan 100") - t < 0.5
    assert results[0] == BenchResult("psu1", "CH1", "failed", "no answer within 3 s; it is still being tried")
    assert {r.outcome for r in results[1:]} == {"confirmed"} and 2.9 < steady() - t < 4.0


def test_a_supply_that_is_gone_holds_relays_up_only_until_that_is_known(bench):
    bench.everything_on()

    def gone(_cmd, conn) -> None:
        conn.lost = True
        raise DsoError("the cable")
    bench.supply.hook = gone
    t = steady()
    results = bench.safe()
    assert bench.when("fixture dut_power off") - t < 1.5
    assert (results[0].instrument, results[0].outcome) == ("psu1", "failed") and "the cable" in results[0].detail


def test_a_board_that_does_not_answer_holds_nobody_up(bench):
    bench.everything_on()
    bench.board.unplug()
    t = steady()
    results = bench.safe()
    assert steady() - t < 1.5
    assert {r.outcome for r in results if r.instrument != "fixture"} == {"confirmed"}
    assert [(r.instrument, r.outcome) for r in results[:2]] == [("fixture", "failed")] * 2


def test_without_a_supply_relays_wait_for_nobody(io):
    io.client().set("dut_power", "on")
    t = steady()
    metrideck.bench_safe_state()
    assert io.board.outputs == {"dut_power": "off", "fan": 100.0} and steady() - t < 1.0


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
    assert set(outcomes(results).values()) == {"confirmed"} and steady() - t < 2.0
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
def test_after_a_crash_the_service_is_started_and_everything_goes_off(bench, monkeypatch):
    bench.everything_on()
    bench.rig.dies()
    assert bench.supply.is_on("CH1") and launch.find_service() is None

    def start(*_args, **_kw):
        bench.rig.start()
        return bench.rig.endpoint
    monkeypatch.setattr(launch, "start_service", start)
    assert set(outcomes(bench.safe()).values()) == {"confirmed"}
    assert not bench.supply.is_on("CH1") and not bench.load.is_on("input")
    assert all(b.outputs["dut_power"] == "off" for b in bench.rig.boards.values())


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
    assert 1.8 < bench.when("fixture dut_power off") - t < 2.6 and bench.when("load1 input off") - t < 0.5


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


def test_the_command_as_json(bench, run):
    import json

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
