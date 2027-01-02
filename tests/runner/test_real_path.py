"""Plans on the way that real instruments go: through a real MetriDeck service, in real time. Only what is behind the service is
simulated. What the simulated way cannot show belongs here."""
from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from service.conftest import board_text, make_io, make_service, other_pid, own_registry, wait_until  # noqa: F401

from metrideck import open_instrument
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, ScopeNotFound
from metrideck.outputs.sim import SimInstrument
from metrideck.records.run_record import RunRecord
from metrideck.runner.api import prepare
from metrideck.runner.run import Runner
from metrideck.scope import Scope
from metrideck.service import launch
from metrideck.service.client import RemoteScpiTransport, RemoteTransport

from .bench import states, statuses

HEAD = """\
metrideck_plan: 1
name: real
roles:
  rail: {is: supply, max_volts: 13, max_amps: 1.5}
  sink: {is: load, max_amps: 1.2}
  box: {is: io, uses: [dut_power, lid, t_board]}
  gen: {is: generator}
  scope: {is: scope}
"""
BIND = {"rail": "psu1", "sink": "load1", "box": "fixture", "gen": "hantek", "scope": "hantek"}
POWER = "  - id: power\n    set_output: {role: rail, volts: 5, amps: 1, on: true}\n"
LOAD = "  - id: load\n    set_load: {role: sink, mode: CC, level: 0.5, on: true}\n"
RELAY = "  - id: relay\n    set_io: {role: box, dut_power: on}\n"
GENERATOR = "  - id: gen\n    set_generator: {role: gen, shape: sine, freq: 1000, amplitude: 1, on: true}\n"
SHOT = "  - id: shot\n    capture: {role: scope, channels: [1], timeout_s: 8}\n"
CHECK = "  - id: temperature\n    measure: {read: box.t_board, max: 80}\n"
HOT = "guards:\n  - {read: box.t_board, max: 80, trip: HOT}\n"


def wait(seconds: float) -> str:
    return f"  - id: wait\n    wait: {{seconds: {seconds}}}\n"


class RealBench:
    """A supply, a load, a board and the Hantek behind a service, and one run."""

    def __init__(self, make_io: Callable[..., Any], folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        self.supply = SimInstrument(REGISTRY.get("owon-spe6103").profile)
        self.load = SimInstrument(REGISTRY.get("siglent-sdl1020x").profile)
        self.rig = make_io(power={"psu1": self.supply, "load1": self.load})
        self.folder, self.up, self.started_again = folder, True, 0
        self.events: list[dict[str, Any]] = []
        self.runner: Runner
        monkeypatch.setattr(launch, "ensure_service", self._ensure)
        monkeypatch.setattr(launch, "find_service", lambda *_a, **_k: self.rig.endpoint if self.up else None)

    def _ensure(self, *_args: Any, **_kw: Any) -> Any:
        if not self.up:
            self.rig.start()
            self.up, self.started_again = True, self.started_again + 1
        return self.rig.endpoint

    def dies(self) -> None:
        self.up = False
        self.rig.dies()

    @property
    def scope(self) -> Any:
        return self.rig.scope

    @property
    def generator_on(self) -> bool:
        return bool(self.scope.state["DDS:SWIT"])

    def no_trigger(self) -> None:
        self.scope.empty_packets = 10 ** 9

    def start(self, steps: str, *, before: str = "", at: dict[str, Callable[[], None]] | None = None, **kw: Any) -> None:
        """Carries it out in a thread of its own. `at`: what happens as a step starts."""
        path, happens = self.folder / "plan.yaml", dict(at or {})
        path.write_text(f"{HEAD}{before}steps:\n{steps}", "utf-8")

        def heard(event: Any) -> None:
            self.events.append(event)
            if event["event"] == "step_started" and event["step"] in happens:
                happens.pop(event["step"])()

        self.runner = Runner(prepare(path, bind=BIND), runs_dir=self.folder / "runs", on_event=heard, ask=lambda *_: True, **kw)
        self.runner._config.captures_dir = self.folder / "library"
        self.record: RunRecord | None = None
        self.error: BaseException | None = None
        self.began = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.record = self.runner.run()
        except BaseException as exc:  # noqa: BLE001 - for the test
            self.error = exc

    def until(self, step: str) -> None:
        """The step has started, and has got somewhere."""
        wait_until(lambda: self.error or any(e["event"] == "step_started" and e["step"] == step for e in self.events), 20)
        assert self.error is None, self.error
        time.sleep(0.3)

    def ended(self, within: float = 30) -> RunRecord:
        self.thread.join(within)
        assert not self.thread.is_alive(), "it has not ended"
        if self.error is not None:
            raise self.error
        assert self.record is not None
        return self.record

    def go(self, steps: str, **kw: Any) -> RunRecord:
        self.start(steps, **kw)
        return self.ended()

    def another(self, name: str = "other", **kw: Any) -> RemoteTransport:
        return RemoteTransport.connect(self.rig.endpoint, name=name, pid=other_pid(), **kw)


@pytest.fixture(autouse=True)
def board():
    """Not the one of the other tests here: `make_io` has its own."""


@pytest.fixture
def bench(make_io, tmp_path, monkeypatch):  # noqa: F811
    return RealBench(make_io, tmp_path, monkeypatch)


def time_until(what: Callable[[], bool], within: float = 15) -> float:
    began = time.monotonic()
    wait_until(what, within)
    return time.monotonic() - began


def multimeter(model: str = "owon-xdm1041", connection: str = "serial") -> Any:
    """Simulated, for `make_io(power=...)`. A scope on the network will do as well."""
    return SimpleNamespace(profile=SimpleNamespace(id=model, connection=connection),
                           connect=lambda: open_instrument(model, fake=True).transport)


# ---- nothing goes wrong ------------------------------------------------------------------------------------------
def test_a_good_run(bench):
    record = bench.go(POWER + LOAD + RELAY + GENERATOR + wait(2.5) + CHECK
                      + SHOT.replace("timeout_s: 8", "check: {ch1.vpp: {min: 0.1}}"), before=HOT)
    assert record.verdict == "PASS", record.why
    assert states(record) == {"rail.CH1": "off", "sink": "off", "box.dut_power": "safe", "gen.generator": "off"}
    assert not record.simulated and not bench.generator_on and not bench.supply.is_on("CH1") and not bench.load.load_on
    assert record.guards[0].count > 3
    shot, = record.step("shot").files
    assert Path(shot).is_relative_to(bench.folder / "library")


# ---- what the run has on goes off without it ---------------------------------------------------------------------
@pytest.mark.parametrize("how", ["press", "trip"])
def test_a_supply_goes_off_by_itself(bench, how):
    """Nothing after that reads the supply. The board had no power, so what was read means nothing."""
    off = {"press": lambda: bench.supply.press("CH1", False), "trip": lambda: bench.supply.trip("CH1")}[how]
    record = bench.go(POWER + wait(3) + CHECK, at={"wait": off})
    assert record.verdict == "ERROR" and "rail.CH1 is off" in record.why and record.seconds < 3, record.why
    assert states(record) == {"rail.CH1": "off"} and record.step("temperature").status == "not_run"


def test_a_load_goes_off_by_itself(bench):
    record = bench.go(LOAD + wait(3) + CHECK, at={"wait": lambda: bench.load.press("input", False)})
    assert record.verdict == "ERROR" and "sink is off" in record.why


def test_it_goes_off_in_the_last_step(bench):
    record = bench.go(POWER + CHECK, at={"temperature": lambda: bench.supply.press("CH1", False)})
    assert record.verdict == "ERROR" and "rail.CH1 is off" in record.why and statuses(record)["temperature"] == "passed"


def test_the_generator_is_switched_off_by_hand(bench):
    record = bench.go(GENERATOR + wait(3) + CHECK, at={"wait": lambda: bench.scope.state.update({"DDS:SWIT": False})})
    assert record.verdict == "ERROR" and "gen.generator is off" in record.why and states(record) == {"gen.generator": "off"}


def test_what_the_plan_itself_switches_off_may_be_off(bench):
    off = ("  - set_output: {role: rail, on: false}\n  - set_generator: {role: gen, on: false}\n"
           "  - set_io: {role: box, dut_power: off}\n  - set_load: {role: sink, on: false}\n")
    record = bench.go(POWER + LOAD + GENERATOR + RELAY + off + wait(1.3) + CHECK)
    assert record.verdict == "PASS", record.why


def test_the_window_takes_the_scope_away(bench):
    """**Override**. The service switches the generator off at once."""
    bench.start(GENERATOR + wait(4) + CHECK)
    bench.until("wait")
    window = bench.another("MetriDeck", kind="gui", share=True)
    window.override()
    assert time_until(lambda: not bench.generator_on) < 1
    record = bench.ended()
    window.close()
    assert record.verdict == "ERROR" and "pre-empted by MetriDeck" in record.why and record.seconds < 4
    assert states(record) == {"gen.generator": "unconfirmed"} and "look at it" in record.outputs["gen.generator"].detail


# ---- a step that waits -------------------------------------------------------------------------------------------
def test_a_stop_while_a_capture_waits_for_its_trigger(bench):
    bench.start(GENERATOR + SHOT, at={"shot": bench.no_trigger})
    bench.until("shot")
    began = time.monotonic()
    bench.runner.stop()
    record = bench.ended()
    assert time.monotonic() - began < 2.5 and (record.verdict, record.exit_code) == ("ABORTED", 130), record.why
    assert not bench.generator_on and states(record) == {"gen.generator": "off"}


def test_a_trip_while_a_capture_waits_for_its_trigger(bench):
    bench.start(POWER + GENERATOR + SHOT, before=HOT, at={"shot": bench.no_trigger})
    bench.until("shot")
    bench.rig.board.set_input("t_board", 95)
    assert time_until(lambda: not bench.supply.is_on("CH1")) < 3
    assert time_until(lambda: not bench.generator_on) < 1.5
    record = bench.ended()
    assert record.verdict == "TRIPPED" and states(record) == {"rail.CH1": "off", "gen.generator": "off"}


def test_the_generator_does_not_wait_for_the_safe_state(bench, monkeypatch):
    import metrideck.runner.opened as opened

    answer, real = threading.Event(), opened.bench_safe_state

    def slow(**kw):
        found = real(**kw)
        answer.wait(20)
        return found
    monkeypatch.setattr(opened, "bench_safe_state", slow)
    bench.start(GENERATOR + wait(10), before=HOT)
    bench.until("wait")
    bench.rig.board.set_input("t_board", 95)
    try:
        assert time_until(lambda: not bench.generator_on) < 4
        assert bench.thread.is_alive()
    finally:
        answer.set()
    assert bench.ended().verdict == "TRIPPED"


# ---- the end -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("on, name", [(POWER, "rail.CH1"), (RELAY, "box.dut_power"), (GENERATOR, "gen.generator")])
def test_the_service_dies(bench, on, name):
    """The run starts it again, and has it switch off what was left on."""
    bench.start(on + wait(8) + CHECK)
    bench.until("wait")
    bench.dies()
    record = bench.ended()
    assert record.verdict == "ERROR" and bench.started_again == 1, record.why
    assert states(record)[name] in ("off", "safe"), record.outputs
    assert not bench.supply.is_on("CH1") and not bench.generator_on and bench.rig.board.outputs["dut_power"] == "off"


def test_the_service_cannot_be_started_again(bench):
    bench.start(POWER + GENERATOR + wait(8) + CHECK)
    bench.until("wait")

    def cannot(*_a, **_k):
        bench.started_again += 1
        raise DsoError("could not start the scope service")
    launch.ensure_service = cannot                          # (the fixture puts it back)
    bench.dies()
    record = bench.ended()
    assert record.verdict == "ERROR" and set(states(record).values()) == {"may_be_on"} and bench.started_again == 1


def test_a_generator_that_does_not_go_off(bench):
    """The run cannot confirm it. Its connection is dropped, and so the service tries it, too."""
    def breaks() -> None:
        transport = bench.runner.bench.opened["gen"].driver.transport
        real = transport.query

        def query(cmd: str) -> str:
            if "DDS" in cmd:
                raise DsoError("timeout")
            return real(cmd)
        transport.query = query
    record = bench.go(GENERATOR + CHECK, at={"temperature": breaks})
    assert record.verdict == "ERROR" and states(record) == {"gen.generator": "may_be_on"}
    assert "switch it off at the scope" in record.outputs["gen.generator"].detail
    wait_until(lambda: not bench.generator_on, 5)


def test_the_cable_of_the_scope(bench):
    bench.start(GENERATOR + wait(6) + CHECK)
    bench.until("wait")

    def gone(*_args: Any) -> None:
        raise ScopeNotFound("USB I/O error: unplugged")
    scope = bench.scope
    scope.query = scope.write = scope.read_raw = gone
    record = bench.ended()
    del scope.query, scope.write, scope.read_raw
    assert record.verdict == "ERROR" and record.seconds < 6 and states(record) == {"gen.generator": "may_be_on"}


def test_an_emergency_abort_while_the_instruments_are_closed(bench, monkeypatch):
    """#99: it is waited for, and is in the result."""
    import metrideck.runner.opened as opened

    real, asked = opened.bench_safe_state, []

    def slow(**kw):
        time.sleep(0.8)
        asked.append(real(**kw))
        return asked[-1]
    monkeypatch.setattr(opened, "bench_safe_state", slow)
    let_go = Runner._let_go

    def pressed(self) -> None:
        self.emergency_abort()
        let_go(self)
    monkeypatch.setattr(Runner, "_let_go", pressed)
    record = bench.go(POWER + CHECK)
    assert asked and (record.verdict, record.exit_code) == ("ABORTED", 130) and "Emergency Abort" in record.why
    assert "PASS" in record.why and RunRecord.load(record.folder) == record


# ---- a bench that somebody else uses -----------------------------------------------------------------------------
def test_somebody_has_the_scope(bench, monkeypatch):
    import metrideck.runner.opened as opened

    monkeypatch.setattr(opened, "WAIT_S", 0.5)
    other = Scope(bench.another("my script"))
    bench.start(POWER + GENERATOR)
    with pytest.raises(DsoError, match=r"hantek.*my script \(PID"):
        bench.ended(10)
    other.close()
    assert not bench.supply.is_on("CH1") and not (bench.folder / "runs").exists()
    assert any(e["event"] == "waiting" and "my script" in e["text"] for e in bench.events)


def test_a_stop_while_it_waits_for_the_scope(bench):
    other = Scope(bench.another())
    bench.start(GENERATOR)
    wait_until(lambda: any(e["event"] == "waiting" for e in bench.events), 10)
    began = time.monotonic()
    bench.runner.stop()
    with pytest.raises(DsoError, match="nothing was switched"):
        bench.ended(5)
    assert time.monotonic() - began < 1.5
    other.close()


def test_the_scope_is_free_soon(bench):
    other = Scope(bench.another())
    bench.start(GENERATOR + CHECK)
    wait_until(lambda: any(e["event"] == "waiting" for e in bench.events), 10)
    other.close()
    assert bench.ended().verdict == "PASS"


def test_somebody_controls_the_supply(bench):
    """Refused now, and not at the first step that uses it."""
    from metrideck.outputs.client import OutputClient

    other = OutputClient.connect(bench.rig.endpoint, "psu1", name="my script")
    other.apply("CH1", volts=3.0, amps=0.5, on=False)
    bench.start(CHECK + POWER)
    with pytest.raises(DsoError, match="psu1.*my script"):
        bench.ended(10)
    other.close()


def test_nobody_else_gets_the_scope_meanwhile(bench):
    bench.start(CHECK + wait(1.5))
    bench.until("wait")
    with pytest.raises(DsoError, match="metrideck run"), contextlib.closing(bench.another(wait_s=0.2)):
        pass
    assert bench.ended().verdict == "PASS"


def test_it_never_goes_past_the_service(bench, monkeypatch):
    def cannot(*_a, **_k):
        raise DsoError("could not start the scope service")
    monkeypatch.setattr(launch, "ensure_service", cannot)
    bench.start(GENERATOR)
    with pytest.raises(DsoError, match="could not start the scope service"):
        bench.ended(10)


def test_two_runs_that_each_wait_for_the_other(make_io, tmp_path, monkeypatch):  # noqa: F811
    """Each has one instrument, and wants the other's. Neither waits for ever."""
    import metrideck.runner.opened as opened

    rig = make_io(power={"mine": multimeter()})
    monkeypatch.setattr(launch, "ensure_service", lambda *_a, **_k: rig.endpoint)
    monkeypatch.setattr(launch, "find_service", lambda *_a, **_k: rig.endpoint)
    monkeypatch.setattr(opened, "WAIT_S", 1.0)
    both_have_one, real, said, waited = threading.Barrier(2), opened._open_real, {}, set()

    def open_real(bound: Any, way: Any) -> Any:
        driver = real(bound, way)
        if threading.get_ident() not in waited:
            waited.add(threading.get_ident())
            both_have_one.wait(10)
        return driver
    monkeypatch.setattr(opened, "_open_real", open_real)

    def go(first: str, second: str) -> None:
        path = tmp_path / f"{first}.yaml"
        is_a = {"dmm": "meter", "scope": "scope"}
        path.write_text(f"metrideck_plan: 1\nname: x\nroles:\n  {first}: {{is: {is_a[first]}}}\n  {second}: {{is: {is_a[second]}}}\n"
                        "steps:\n  - measure: {read: dmm.vdc}\n  - measure: {read: scope.ch1.vpp}\n", "utf-8")
        try:
            Runner(prepare(path, bind={"dmm": "mine", "scope": "hantek"}), runs_dir=tmp_path / "runs").run()
        except DsoError as exc:
            said[first] = str(exc)
    runs = [threading.Thread(target=go, args=names, daemon=True) for names in (("dmm", "scope"), ("scope", "dmm"))]
    for each in runs:
        each.start()
    for each in runs:
        each.join(15)
    assert not any(each.is_alive() for each in runs) and said
    assert all("is in use by metrideck run (PID" in text for text in said.values()), said
    Scope(RemoteTransport.connect(rig.endpoint, name="other", pid=other_pid(), wait_s=2)).close()
    RemoteScpiTransport.connect(rig.endpoint, "mine", name="other", share=False, wait_s=2).close()


def test_a_run_that_is_killed(bench):
    """Nobody switches anything off but the service, which sees its connections end."""
    plan = bench.folder / "plan.yaml"
    plan.write_text(f"{HEAD}steps:\n{POWER}{LOAD}{RELAY}{GENERATOR}{wait(60)}", "utf-8")
    code = ("import sys\nfrom metrideck.runner import run_plan\nfrom metrideck.service import launch\n"
            "from metrideck.service.endpoint import Endpoint\n"
            f"there = {bench.rig.endpoint!r}\n"
            "launch.ensure_service = launch.find_service = lambda *a, **k: there\n"
            "def show(event):\n    print(event['event'], event.get('step', ''), flush=True)\n"
            f"run_plan({str(plan)!r}, bind={BIND!r}, runs_dir={str(bench.folder / 'runs')!r}, on_event=show)\n")
    run = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert run.stdout is not None
        assert any(line.split() == ["step_started", "wait"] for line in run.stdout), "it never got there"
        assert bench.supply.is_on("CH1") and bench.load.load_on and bench.generator_on
    finally:
        run.kill()
        run.communicate()
    wait_until(lambda: not (bench.supply.is_on("CH1") or bench.load.load_on or bench.generator_on
                            or bench.rig.board.outputs["dut_power"] != "off"), 10)
    folder, = (bench.folder / "runs").iterdir()
    assert (folder / "journal.jsonl").exists() and not (folder / "run.json").exists()


# ---- guards ------------------------------------------------------------------------------------------------------
def test_a_guard_that_is_not_read_any_more(bench, monkeypatch):
    """Its thread hangs in a reading: a guard that reads nothing guards nothing."""
    import metrideck.runner.guards as guards

    monkeypatch.setattr(guards, "UNREAD_S", 1.0)
    monkeypatch.setattr(guards, "_TIMES_EVERY_S", 2)
    hangs = threading.Event()

    def hang() -> None:
        unit = bench.runner.bench.opened["box"]
        unit.look = lambda *_a: hangs.wait(20)
    bench.start(POWER + wait(15), before=HOT, at={"wait": hang})
    bench.until("wait")
    assert time_until(lambda: not bench.supply.is_on("CH1")) < 4
    hangs.set()
    record = bench.ended()
    assert record.verdict == "TRIPPED" and record.trip.reason == "SENSOR_FAULT" and "not read" in record.trip.why


def test_the_longest_time_between_two_readings_is_in_the_record(bench):
    record = bench.go(CHECK + wait(1.5), before=HOT)
    assert 0.4 < record.guards[0].longest_gap_s < 3


# ---- the question ------------------------------------------------------------------------------------------------
@pytest.fixture
def cli(bench, monkeypatch):
    """`metrideck run` on the real bench. `says`: what the person at the terminal types; None: there is no terminal."""
    from click.testing import CliRunner

    from metrideck import cli_run
    from metrideck.cli import main
    from metrideck.config import DeskConfig

    real = DeskConfig.load()
    real.captures_dir = bench.folder / "library"
    monkeypatch.setattr(DeskConfig, "load", lambda *_a, **_k: real)

    def run(steps: str, *args: str, says: str | None = None, before: str = "", json: bool = False):
        path = bench.folder / "plan.yaml"
        path.write_text(f"{HEAD}{before}steps:\n{steps}", "utf-8")
        monkeypatch.setattr(cli_run, "_has_terminal", lambda: says is not None)
        where = () if "--check" in args else ("--out", str(bench.folder / "runs"))
        return CliRunner().invoke(main, [*(("--json",) if json else ()), "run", str(path), *where, *args,
                                         *(f"--bind={role}={ident}" for role, ident in BIND.items())], input=says)
    return run


def test_it_asks_before_it_switches_anything(bench, cli):
    r = cli(POWER + LOAD.replace("0.5", "0.7") + LOAD.replace("id: load", "id: less") + RELAY + GENERATOR + CHECK, "--uut", "SN-1",
            says="y\n")
    assert r.exit_code == 0, r.output
    asked = r.output[:r.output.index("Start?")].splitlines()
    assert asked[0] == "real, SN-1. This run will switch:"
    rows = {line.split()[0]: line for line in asked[1:]}
    assert set(rows) == {"rail", "sink", "box", "gen"}
    assert "psu1, OWON SPE6103" in rows["rail"] and "CH1, up to 5 V, up to 1 A (untested model)" in rows["rail"]
    assert "input, CC up to 700 mA" in rows["sink"] and rows["box"].endswith("dut_power")
    assert "hantek, Hantek DSO2D15" in rows["gen"] and rows["gen"].endswith("generator, up to 1 V peak to peak")


@pytest.mark.parametrize("says", ["n\n", "\n", ""])
def test_the_answer_is_no(bench, cli, says):
    r = cli(POWER + CHECK, says=says)
    assert r.exit_code == 130 and "nothing was switched" in r.output
    assert not bench.supply.on_history("CH1") and not (bench.folder / "runs").exists()


def test_it_does_not_ask(bench, cli):
    """Not if the plan only measures, and not if it was told."""
    only_measures = cli(CHECK)
    told = cli(POWER + CHECK, "--yes")
    assert only_measures.exit_code == told.exit_code == 0 and "Start?" not in only_measures.output + told.output
    assert cli(POWER + CHECK, "--yes", json=True).exit_code == 0


def test_the_report_shows_what_went_into_the_library(bench, cli):
    """The capture of a real run is not in the folder of the run."""
    r = cli(GENERATOR + wait(1) + SHOT, "--yes", "--excel")
    assert r.exit_code == 0, r.output
    folder, = (bench.folder / "runs").iterdir()
    page, (shot,) = (folder / "report.html").read_text("utf-8"), RunRecord.load(folder).step("shot").files
    assert Path(shot).is_relative_to(bench.folder / "library") and Path(shot).as_uri() in page
    assert page.count("<svg") == 1 and "cannot be shown" not in page and "Simulated instruments" not in page
    assert (folder / "report.xlsx").stat().st_size > 0


def test_nobody_is_there_to_be_asked(bench, cli):
    for r in (cli(POWER + CHECK), cli(POWER + CHECK, says="y\n", json=True)):
        assert r.exit_code == 2 and "switches rail on real instruments" in r.output and "--yes" in r.output
    assert not bench.supply.on_history("CH1") and not (bench.folder / "runs").exists()


def test_a_person_does_the_operator_steps(bench, cli):
    step = "  - id: led\n    operator: {ask: 'Is the LED green?'}\n"
    good, bad = (cli(RELAY + step, says=f"y\n{answer}\n") for answer in "yn")
    assert (good.exit_code, bad.exit_code) == (0, 1) and "Is the LED green?" in good.output, good.output + bad.output
    unasked = cli(RELAY + step, "--yes")
    assert unasked.exit_code == 2 and "nobody can answer here" in unasked.output


def test_it_says_what_it_waits_for(bench, cli, monkeypatch):
    import metrideck.runner.opened as opened

    monkeypatch.setattr(opened, "WAIT_S", 0.5)
    other = Scope(bench.another("my script"))
    r = cli(GENERATOR, "--yes")
    other.close()
    assert r.exit_code == 2 and "is in use by my script (PID" in r.stderr and "waiting for 0.5 s at most" in r.stderr
    assert "The run waited for 0.5 s" in r.stderr and "Traceback" not in r.output


def test_what_is_untested_is_said(bench, cli):
    checked = cli(POWER + CHECK, "--check").output
    assert "psu1: OWON SPE6103 (PSU), CH1 (untested model)" in checked and "Hantek DSO2D15 (untested" not in checked
    record = bench.go(CHECK)
    assert {name: role.tested for name, role in record.roles.items()} == {
        "rail": False, "sink": False, "box": None, "gen": True, "scope": True}


def test_a_guard_is_read_again_after_the_answer(bench):
    """Somebody may have gone for a coffee before they said yes."""
    def confirm(_what: list[str]) -> bool:
        bench.rig.board.set_input("t_board", 95)
        return True
    bench.start(POWER + CHECK, before=HOT, confirm=confirm)
    with pytest.raises(DsoError, match="a guard would end it at once. HOT"):
        bench.ended()
    assert not bench.supply.on_history("CH1")


# ---- from Python ---------------------------------------------------------------------------------------------------
def test_run_plan_without_fake_is_a_real_run(bench, monkeypatch):
    from metrideck.runner import api, run_plan

    monkeypatch.setattr(api, "only_simulated", False)       # (whatever these tests are run with)
    path = bench.folder / "plan.yaml"
    path.write_text(f"{HEAD}steps:\n{POWER}{CHECK}", "utf-8")
    run = run_plan(path, bind=BIND, runs_dir=bench.folder / "runs").assert_passed()
    assert not run.simulated and bench.supply.on_history("CH1") == [True, False]


def test_under_metrideck_fake_it_is_not(bench, monkeypatch):
    from metrideck.runner import api, run_plan

    monkeypatch.setattr(api, "only_simulated", True)
    path = bench.folder / "plan.yaml"
    path.write_text(f"{HEAD}steps:\n{POWER}{CHECK}", "utf-8")
    run = run_plan(path, bind=BIND, runs_dir=bench.folder / "runs").assert_passed()
    assert run.simulated and not bench.supply.on_history("CH1")


# ---- other instruments -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("model, kind, connection, reading", [
    ("owon-xdm1041", "meter", "serial", "vdc"), ("siglent-sds802x-hd", "scope", "tcp", "ch1.vpp")])
def test_a_multimeter_or_network_scope_belongs_to_the_run(make_io, tmp_path, monkeypatch, model, kind, connection, reading):  # noqa: F811
    """Another program could select another range between two steps."""
    rig = make_io(power={"mine": multimeter(model, connection)})
    monkeypatch.setattr(launch, "ensure_service", lambda *_a, **_k: rig.endpoint)
    monkeypatch.setattr(launch, "find_service", lambda *_a, **_k: rig.endpoint)
    seen = []

    def heard(event: Any) -> None:
        if event["event"] == "step_started" and event["step"] == "m":
            with pytest.raises(DsoError, match="metrideck run"):
                RemoteScpiTransport.connect(rig.endpoint, "mine", name="other", share=False, wait_s=0.2).close()
            seen.append(True)
    path = tmp_path / "plan.yaml"
    path.write_text(f"metrideck_plan: 1\nname: x\nroles:\n  x: {{is: {kind}}}\nsteps:\n  - id: m\n    measure: {{read: x.{reading}}}\n",
                    "utf-8")
    record = Runner(prepare(path, bind={"x": "mine"}), runs_dir=tmp_path / "runs", on_event=heard).run()
    assert record.verdict == "DONE" and seen, record.why
    RemoteScpiTransport.connect(rig.endpoint, "mine", name="other", share=False, wait_s=2).close()


def test_the_pc_stays_awake(bench, monkeypatch):
    from metrideck.runner import run

    asked = []

    @contextlib.contextmanager
    def awake():
        asked.append("on")
        yield
        asked.append("off")
    monkeypatch.setattr(run, "awake", awake)
    bench.go(CHECK)
    assert asked == ["on", "off"]
