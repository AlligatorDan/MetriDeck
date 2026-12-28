"""A person stops a script from the window: it loses its supplies, loads and boards, and does not get them back."""
from __future__ import annotations

import os
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.errors import ControlDenied, ControlEnded, DsoError, StaleDecision, UncertainExecution
from metrideck.outputs.client import OutputClient
from metrideck.service import bench as bench_module
from metrideck.service.client import RemoteTransport
from metrideck.service.stopped import allow_again, still_gets, stop_program

from outputs.rig import Pause, caught, in_thread

from . import test_bench_safe
from .conftest import OTHER_PID, other_pid, wait_until
from .test_bench_safe import WITH_A_BLIND_ONE, Bench, outcomes

make_bench, bench = test_bench_safe.make_bench, test_bench_safe.bench           # fixtures
PID, OTHER = OTHER_PID, other_pid(1)
AT = r"\d\d:\d\d:\d\d"
STOPPED = rf"ripple_test.py was stopped from the MetriDeck window at {AT}\. Nothing it sends is carried out until"


class Script:
    """`ripple_test.py` with a supply, a load and a board, as one process."""

    def __init__(self, bench: Bench, as_process, pid: int = PID, *, name: str = "ripple_test.py", keep: bool = False,
                 instruments: tuple[str, ...] = ("psu1", "load1", "fixture")) -> None:
        with as_process(pid):
            self.supply = self._power(bench, "psu1", name, keep) if "psu1" in instruments else None
            self.load = self._power(bench, "load1", name, keep) if "load1" in instruments else None
            self.board = bench.rig.client(name, keep_outputs_on=keep) if "fixture" in instruments else None

    @staticmethod
    def _power(bench: Bench, ident: str, name: str, keep: bool) -> OutputClient:
        c = OutputClient.connect(bench.rig.endpoint, ident, name=name, keep_outputs_on=keep)
        bench._programs.append(c)
        c.status()
        return c

    def all_on(self) -> None:
        if self.supply is not None:
            self.supply.apply("CH1", on=True)
        if self.load is not None:
            self.load.apply_load(mode="CC", level=0.5, on=True)
        if self.board is not None:
            self.board.set("dut_power", "on")
            self.board.set("fan", 40)


@pytest.fixture
def script(bench, as_process):
    return Script(bench, as_process)


def stopped(bench: Bench) -> list[dict]:
    return bench.rig.service.status_v2()["stopped"]


# ---- what it loses ------------------------------------------------------------------------------------------------
def test_a_stopped_script_loses_everything_and_stays_stopped(bench, as_process):
    with as_process(PID):
        supply = OutputClient.connect(bench.rig.endpoint, "psu1", name="ripple_test.py")
        board = bench.rig.client("ripple_test.py", keep_outputs_on=True)
    supply.status()
    supply.apply("CH1", on=True)
    board.set("dut_power", "on")
    done = stop_program("psu1", supply.session, PID)
    assert done.program.name == "ripple_test.py"
    assert {outcomes(done.results)[key] for key in (("psu1", "CH1"), ("fixture", "dut_power"))} == {"confirmed"}
    for change in (lambda: supply.apply("CH1", on=True), lambda: board.set("dut_power", "on")):
        with pytest.raises(ControlEnded, match=r"stopped from the MetriDeck window at \d\d:\d\d:\d\d"):
            change()
    supply.status(), supply.apply("CH1", on=False), supply.safe_state(), board.refresh(), board.all_safe()  # still works
    supply.close(), board.close()


@pytest.mark.parametrize("op", ["port_open", "port_send", "port_write_register", "port_registers"])
def test_stopped_windows_cannot_request_terminal_io(op):
    assert still_gets(op, {}) is None


def test_stopping_a_window_takes_back_its_terminal(bench, as_process, monkeypatch):
    from metrideck.service.bare_port import BarePortClient, PortSettings

    monkeypatch.setattr(bench.rig.service._ports, "_open_port", lambda *args: bench.board.connect())
    with as_process(PID):
        supply = bench.program("psu1")
        supply.apply("CH1", on=True)
        port = BarePortClient(PortSettings("text", ""), "fixture", service=bench.rig.endpoint)
    try:
        port.send("K1 1")
        wait_until(lambda: bench.board.outputs["dut_power"] == "on")
        done = stop_program("psu1", supply.session, PID)
        assert outcomes(done.results)["fixture", "dut_power"] == "confirmed"
        assert bench.board.outputs["dut_power"] == "off"
        port.watch(0)
        assert port.closed
        with pytest.raises(ControlEnded):
            port.send("K1 1")
        with as_process(PID), pytest.raises(ControlEnded):
            BarePortClient(PortSettings("text", ""), "fixture", service=bench.rig.endpoint)
    finally:
        port.abort()


def test_if_somebody_else_has_it_by_now_nothing_is_stopped(bench, as_process):
    with as_process(PID):
        first = OutputClient.connect(bench.rig.endpoint, "psu1", name="a.py")
    first.status(), first.apply("CH1", on=True)
    with pytest.raises(StaleDecision):
        stop_program("psu1", "another-session", PID)
    with pytest.raises(StaleDecision):
        stop_program("psu1", first.session, OTHER)
    with pytest.raises(StaleDecision):
        stop_program("load1", first.session, PID)
    assert bench.supply.is_on("CH1") and not stopped(bench)
    first.close()


@pytest.mark.parametrize("keep", [False, True])
def test_supplies_and_loads_go_off_before_the_relays(bench, as_process, keep):
    script = Script(bench, as_process, keep=keep)
    script.all_on()
    done = stop_program("fixture", script.board.view().controller, PID)
    off = max(bench.when("psu1 CH1 off"), bench.when("load1 input off"))
    assert off < bench.when("fixture dut_power off") and bench.when("fixture fan 100") < bench.when("fixture dut_power off")
    assert outcomes(done.results) == {("psu1", "CH1"): "confirmed", ("load1", "input"): "confirmed",
                                      ("fixture", "dut_power"): "confirmed", ("fixture", "fan"): "confirmed"}


def test_a_supply_that_does_not_answer_holds_the_relay_up_for_two_seconds_at_most(bench, script, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 4.0)
    script.all_on()
    bench.supply_hangs(8.0)
    began = steady()
    done = stop_program("fixture", script.board.view().controller, PID)
    assert 1.8 < bench.when("fixture dut_power off") - began < 2.7
    assert (done.results[0].instrument, done.results[0].channel, done.results[0].outcome) == ("psu1", "CH1", "failed")
    assert "still being tried" in done.results[0].detail and {r.outcome for r in done.results[1:]} == {"confirmed"}
    assert steady() - began < 7


def test_what_cannot_say_how_it_is_is_named_after_what_failed(make_bench, as_process):
    bench = make_bench(supply=WITH_A_BLIND_ONE)
    script = Script(bench, as_process, instruments=("psu1",))
    script.supply.apply("CH3", on=True)
    done = stop_program("psu1", script.supply.session, PID)
    assert outcomes(done.results) == {("psu1", "CH3"): "unconfirmed"} and not bench.supply.is_on("CH3")


# ---- what is on its way -------------------------------------------------------------------------------------------
def test_an_on_that_is_on_its_way_ends_off(bench, script):
    pause = Pause()
    bench.supply.hook = lambda cmd, _conn: pause() if cmd.startswith("OUTP") and cmd.split()[-1] in ("ON", "1") else None
    t, out = in_thread(lambda: script.supply.apply("CH1", on=True))
    assert pause.inside.wait(5)
    s, done = in_thread(lambda: stop_program("psu1", script.supply.session, PID))
    wait_until(lambda: stopped(bench), timeout=5)
    pause.go.set()
    t.join(10), s.join(10)
    assert isinstance(out[0], ControlEnded) and "ripple_test.py was stopped from the MetriDeck window at " in str(out[0]), out
    assert not bench.supply.is_on("CH1"), done
    time.sleep(0.3)
    assert not bench.supply.is_on("CH1")


def test_a_change_of_a_board_that_is_on_its_way_ends_safe(bench, script):
    script.board.set("fan", 50)
    bench.board.delay = 0.4
    t, out = in_thread(lambda: script.board.set("dut_power", "on"))
    wait_until(lambda: "K1 1" in bench.board.received, timeout=5)
    stop_program("fixture", script.board.view().controller if not t.is_alive() else bench.rig.io.view().controller, PID)
    t.join(10)
    assert isinstance(out[0], ControlEnded) and "stopped from the MetriDeck window" in str(out[0]), out
    assert bench.board.outputs["dut_power"] == "off"


def test_an_off_with_settings_still_switches_off(bench, script):
    """...and changes nothing else."""
    script.supply.apply("CH1", volts=5.0, on=True)
    script.load.status()
    stop_program("psu1", script.supply.session, PID)
    bench.supply.press("CH1", True)                             # somebody at the instrument
    with pytest.raises(ControlEnded, match=STOPPED):
        script.supply.apply("CH1", volts=12.0, on=False)
    assert not bench.supply.is_on("CH1") and script.supply.status().output("CH1").v_set == 5.0


# ---- who else is affected -----------------------------------------------------------------------------------------
def test_a_new_connection_of_the_same_process_may_only_look_and_switch_off(bench, script, as_process):
    script.all_on()
    stop_program("psu1", script.supply.session, PID)
    again = Script(bench, as_process)
    for change in (lambda: again.supply.apply("CH1", on=True), lambda: again.supply.apply("CH1", volts=3.0),
                   lambda: again.supply.set_keep_outputs_on(True),
                   lambda: again.load.apply_load(mode="CC", level=0.1, on=True), lambda: again.board.set("fan", 50),
                   lambda: again.board.run("move", {"steps": 1}), lambda: again.board.check_timer(1), again.board.let_go):
        with pytest.raises(ControlEnded, match=STOPPED):
            change()
    bench.supply.press("CH1", True)
    again.supply.apply("CH1", on=False)
    assert not bench.supply.is_on("CH1")
    assert again.board.refresh().contact == "open" and again.board.read("t_board").value is not None
    again.board.safe_state(), again.supply.safe_state()
    for enable in (lambda: again.board.rearm(again.board.view().stop_revision),
                   lambda: again.supply.rearm(again.supply.view().stop_revision)):
        with pytest.raises(ControlEnded, match=STOPPED):
            enable()


def test_another_process_is_not_affected(bench, script, as_process):
    script.supply.apply("CH1", on=True)
    other = Script(bench, as_process, OTHER, name="soak.py", instruments=("load1", "fixture"))
    other.all_on()
    stop_program("psu1", script.supply.session, PID)
    assert bench.load.is_on("input") and bench.board.outputs["dut_power"] == "on"
    other.board.set("fan", 60)
    third = Script(bench, as_process, OTHER + 1, name="next.py", instruments=("psu1",))
    third.supply.apply("CH1", on=True)                          # (it is free now)
    assert bench.supply.is_on("CH1")


def test_its_oscilloscope_goes_on_working(bench, script, as_process):
    with as_process(PID):
        scope = RemoteTransport.connect(bench.rig.endpoint, name="ripple_test.py", share=True)
    script.supply.apply("CH1", on=True)
    stop_program("psu1", script.supply.session, PID)
    assert "DSO2D15" in scope.query("*IDN?")
    scope.close()


def test_changes_of_supplies_loads_boards_and_raw_port_access_are_refused(bench):
    """Of everything a program can ask for."""
    refused = {op for op in bench.rig.service._ops if still_gets(op, {"op": op, "on": True}) is None}
    assert refused == {"out_apply", "out_apply_load", "out_rearm", "out_override", "out_acknowledge_off", "out_keep", "out_told",
                       "io_set", "io_told", "io_run", "io_check_timer", "io_rearm", "io_let_go", "io_line",
                       "io_write_register", "port_open", "port_send", "port_registers", "port_write_register"}
    off = {"op": "out_apply", "channel": "CH1", "on": False, "volts": None}
    assert still_gets("out_apply", off) == off
    assert still_gets("out_apply", {**off, "volts": 5.0, "amps": 1.0}) == {"op": "out_apply", "channel": "CH1", "on": False}
    assert still_gets("out_apply_load", {"on": False, "mode": "CC", "level": 0.5}) == {"on": False}


def test_a_program_that_gives_no_process_is_known_by_its_connection(bench, as_process):
    one = Script(bench, as_process, 0, name="a.vi", instruments=("psu1",))
    two = Script(bench, as_process, 0, name="b.vi", instruments=("load1",))
    one.all_on(), two.all_on()
    done = stop_program("psu1", one.supply.session, 0)
    assert not bench.supply.is_on("CH1") and bench.load.is_on("input")
    two.load.apply_load(level=0.6)
    with pytest.raises(ControlEnded):
        one.supply.apply("CH1", on=True)
    assert [p["name"] for p in stopped(bench)] == ["a.vi"]
    allow_again(done.program.pid)
    one.supply.status(), one.supply.apply("CH1", on=True)
    stop_program("psu1", one.supply.last_view.controller, 0)
    one.supply.close()                                          # (it is known by nothing else, so that is its end)
    wait_until(lambda: not stopped(bench), timeout=3)


# ---- allowed again ------------------------------------------------------------------------------------------------
def test_once_allowed_again_the_same_connections_work(bench, script):
    script.all_on()
    stop_program("psu1", script.supply.session, PID)
    assert [(p["pid"], p["name"]) for p in stopped(bench)] == [(PID, "ripple_test.py")]
    allow_again(PID)
    assert not stopped(bench)
    script.supply.status(), script.load.status(), script.board.refresh()
    script.all_on()
    assert bench.supply.is_on("CH1") and bench.load.is_on("input") and bench.board.outputs["dut_power"] == "on"
    script.supply.safe_state()                                  # (its second connection, too)
    assert not bench.supply.is_on("CH1")


def test_its_second_connection_goes_on_too_if_the_first_is_faster(bench, script):
    """The first one may have its new session before the second one is told of it."""
    script.supply.apply("CH1", on=True)
    first = next(c for c in bench.rig.service._conns if c.out_session and not c.out_urgent and c.slot.config.id == "psu1")
    gets = first.gets
    first.gets = lambda *args: gets(*args) and bool(first.goes_on())
    stop_program("psu1", script.supply.session, PID)
    second = next(c for c in bench.rig.service._conns if c.out_urgent and c.slot.config.id == "psu1")
    assert second.session == first.session == first.out_session


def test_a_script_that_wanted_its_outputs_to_stay_gets_that_again(bench, as_process):
    script = Script(bench, as_process, keep=True, instruments=("psu1", "fixture"))
    script.all_on()
    stop_program("psu1", script.supply.session, PID)
    allow_again(PID)
    script.supply.status()
    script.all_on()
    script.supply.abort(), script.board.abort()
    wait_until(lambda: not bench.rig.service._conns, timeout=5)
    assert bench.supply.is_on("CH1") and bench.board.outputs["dut_power"] == "on"


def test_a_level_lost_on_its_way_when_it_was_stopped_is_waited_for_before_its_next_on(bench, as_process):
    """It may still arrive, on an input that is on by then: the script is told to wait, and then goes on."""
    script = Script(bench, as_process, instruments=("load1",))
    script.all_on()

    def lost(cmd: str, conn) -> None:
        if "CURR" in cmd.upper() and not cmd.endswith("?"):
            conn.lost = True
    bench.load.hook = lost
    assert caught(lambda: script.load.apply_load(level=0.7)) is not None
    stop_program("load1", bench.rig.service._slots["load1"].engine.view().controller, PID)
    bench.load.hook = None
    allow_again(PID)
    script.load.status()
    refused = caught(lambda: script.load.apply_load(mode="CC", level=0.5, on=True))
    assert isinstance(refused, UncertainExecution) and "may still take effect for" in str(refused)
    assert not bench.load.is_on("input")

    def goes_on() -> bool:                                      # (it looks again each time: the level may have changed)
        script.load.status()
        return not isinstance(caught(lambda: script.load.apply_load(mode="CC", level=0.5, on=True)), Exception)
    wait_until(goes_on, timeout=5)
    assert bench.load.is_on("input")


def test_when_its_process_ends_it_is_forgotten(bench, script, as_process):
    script.all_on()
    stop_program("psu1", script.supply.session, PID)
    for c in (script.supply, script.load, script.board):
        c.abort()
    time.sleep(1.2)
    assert stopped(bench)                                       # (the process still lives)
    as_process.ends(PID)
    wait_until(lambda: not stopped(bench), timeout=3)
    new = Script(bench, as_process)                             # the system gives the number to another one
    new.all_on()
    assert bench.supply.is_on("CH1")


# ---- who may stop it ----------------------------------------------------------------------------------------------
def test_only_a_window_can_stop_a_program(bench, script):
    script.supply.apply("CH1", on=True)
    t = RemoteTransport.connect(bench.rig.endpoint, name="another script", share=True, protocol=2)
    for request in ({"op": "stop_program", "instrument": "psu1", "controller": script.supply.session, "pid": PID},
                    {"op": "allow_program", "pid": PID}):
        with pytest.raises(DsoError, match="only the MetriDeck window"):
            t._request(request)
    t.close()
    assert bench.supply.is_on("CH1") and not stopped(bench)


def test_a_window_does_not_stop_itself(bench, as_process):
    mine = Script(bench, as_process, os.getpid(), name="MetriDeck", instruments=("psu1",))
    mine.supply.apply("CH1", on=True)
    with pytest.raises(DsoError, match="that is this window itself"):
        stop_program("psu1", mine.supply.session, os.getpid())
    assert bench.supply.is_on("CH1")


def test_two_windows_that_stop_it_at_once_both_get_an_answer(bench, script):
    script.all_on()
    bench.supply_hangs(0.6)
    controller = script.supply.session
    answers = [in_thread(lambda: stop_program("psu1", controller, PID)) for _ in range(2)]
    for t, _out in answers:
        t.join(20)
    for _t, out in answers:
        assert outcomes(out[0].results)[("psu1", "CH1")] == "confirmed", out
    assert len(stopped(bench)) == 1


# ---- afterwards ---------------------------------------------------------------------------------------------------
def test_it_leaves_no_session_behind(bench, script):
    engine, io = bench.rig.service._slots["psu1"].engine, bench.rig.io
    script.all_on()
    stop_program("psu1", script.supply.session, PID)
    script.supply.status()                                      # (this one has used what it has now, the others not)
    for c in (script.supply, script.load, script.board):
        c.abort()
    wait_until(lambda: not bench.rig.service._conns and not engine._sessions and not io._access.sessions, timeout=5)


def test_somebody_else_can_have_its_board_at_once(bench, script, as_process):
    script.all_on()
    other = Script(bench, as_process, OTHER, name="soak.py", instruments=("fixture",))
    with pytest.raises(ControlDenied, match="ripple_test.py"):
        other.board.set("fan", 30)
    stop_program("fixture", bench.rig.io.view().controller, PID)
    other.board.set("fan", 30)
    assert bench.board.outputs["fan"] == 30


def test_a_window_without_a_service_is_told_so(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    for ask in (lambda: stop_program("psu1", "x", PID), lambda: allow_again(PID)):
        assert "service is not running" in str(caught(ask))


def test_a_board_that_is_closed_just_then_does_not_keep_the_rest(bench, script):
    """...from going off (its instrument is being removed, say)."""
    script.supply.apply("CH1", on=True)
    bench.rig.io.close()
    assert outcomes(stop_program("psu1", script.supply.session, PID).results) == {("psu1", "CH1"): "confirmed"}
    assert not bench.supply.is_on("CH1")


def test_what_could_not_be_switched_off_is_an_error_in_the_log(bench, script, monkeypatch, caplog):
    monkeypatch.setattr(bench_module, "WITHIN_S", 1.0)
    script.supply.apply("CH1", on=True)
    bench.supply_hangs(3.0)
    stop_program("psu1", script.supply.session, PID)
    assert any(r.levelname == "ERROR" and "psu1 CH1 after ripple_test.py: failed" in r.message for r in caplog.records)
