"""Stopping the service leaves on what a program has left on on purpose, and makes the I/O boards safe: a relay may open
under load (K46). Whoever stops it is told first."""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

from metrideck.errors import DsoError, ServiceGone
from metrideck.outputs.client import OutputClient
from metrideck.outputs.engine import OutputEngine, OutputView
from metrideck.service import bench as bench_module
from metrideck.service.client import RemoteTransport
from metrideck.service.server import ScopeService

from . import test_bench_safe
from .conftest import wait_until
from .test_bench_safe import WITH_A_BLIND_ONE, Bench, steady

bench, make_bench, run = test_bench_safe.bench, test_bench_safe.make_bench, test_bench_safe.run     # fixtures

STOP = ("service", "--stop")
FORCED = (*STOP, "--force")


def left_on(bench: Bench, *, relay: bool = True, power: bool = True, channel: str = "CH1") -> None:
    """A script switches these on, and ends without switching them off: that is its right."""
    if power:
        psu = bench.program("psu1")
        psu.apply(channel, on=True)
        psu.close()
    if relay:
        bench.relay_on()
    bench.rig.close_all()


def stopped(bench: Bench) -> bool:
    return bench.rig.service.is_stopped()


def test_it_is_refused_and_says_why_and_what_to_do(bench, run):
    left_on(bench)
    r = run(*STOP)
    assert r.exit_code == 1 and not r.stdout
    assert r.stderr.strip() == (
        "When the service stops, this stays as it is: psu1 CH1 is on. Its I/O boards go safe all the same (fixture: "
        "dut_power, fan), and a relay may open under load. To switch everything off first, in the right order: metrideck "
        "safe. To stop it all the same: metrideck service --stop --force")
    assert not stopped(bench) and bench.supply.is_on("CH1") and bench.board.outputs["dut_power"] == "on"


def test_with_force_it_says_so_and_stops(bench, run, caplog):
    left_on(bench)
    r = run(*FORCED)
    assert r.exit_code == 0
    assert r.stderr.startswith("warning: When the service stops, this stays as it is: psu1 CH1 is on.")
    assert "--force" not in r.stderr
    wait_until(lambda: stopped(bench), timeout=10)
    assert bench.supply.is_on("CH1") and bench.board.outputs["dut_power"] == "off"
    assert any("psu1 CH1 is on" in each.message for each in caplog.records)


def test_after_a_safe_state_there_is_nothing_to_say(bench, run):
    left_on(bench)
    assert run("safe").exit_code == 0
    r = run(*STOP)
    assert (r.exit_code, r.output) == (0, "")


@pytest.mark.parametrize("what", [{"relay": False}, {"power": False}], ids=["no board is connected", "no power is on"])
def test_nothing_is_said_without_need(bench, run, what):
    left_on(bench, **what)
    r = run(*STOP)
    assert (r.exit_code, r.output) == (0, "")
    wait_until(lambda: stopped(bench), timeout=10)


def test_a_load_and_a_second_board_are_named_too(bench, run):
    left_on(bench)
    load = bench.program("load1")
    load.apply_load(mode="CC", level=0.5, on=True)
    load.close()
    bench.relay_on("module")
    bench.rig.close_all()
    said = run(*STOP).stderr
    assert "psu1 CH1 is on, load1 input is on." in said and "(fixture: dut_power, fan; module: dut_power, fan)" in said


def test_a_board_that_is_safe_already_is_no_danger_but_the_supply_still_stays_on(bench, run):
    left_on(bench, relay=False)
    with bench.rig.client("looks") as c:
        c.refresh()
        bench.rig.close_all()
    r = run(*STOP)
    assert r.exit_code == 1
    assert "psu1 CH1 is on. Its I/O boards are at their safe values already (fixture)." in r.stderr


# ---- programs that are still connected --------------------------------------------------------------------------
def test_what_a_connected_program_answers_for_goes_off_and_needs_no_warning(bench, run):
    bench.supply_on()
    bench.relay_on()
    r = run(*STOP)
    assert r.exit_code == 1 and "clients connected: " in r.stderr and "CH1" not in r.stderr
    r = run(*FORCED)
    assert (r.exit_code, r.output) == (0, "")
    wait_until(lambda: stopped(bench), timeout=10)
    assert not bench.supply.is_on("CH1")


@pytest.mark.parametrize("said_later", [False, True])
def test_unless_it_is_to_stay_on_whatever_happens(bench, run, said_later):
    psu = OutputClient.connect(bench.rig.endpoint, "psu1", name="a script", keep_outputs_on=not said_later)
    bench._programs.append(psu)
    if said_later:
        psu.set_keep_outputs_on(True)
    psu.apply("CH1", on=True)
    bench.relay_on()
    r = run(*STOP)
    assert r.exit_code == 1 and r.stderr.startswith("clients connected: ")
    assert f"the fixture script (PID {os.getpid()}). When the service stops, this stays as it is: psu1 CH1 is on." in r.stderr


# ---- what is known about the supply -----------------------------------------------------------------------------
def test_a_button_pressed_at_the_supply_since_counts(bench, run):
    left_on(bench)
    bench.supply.press("CH1", False)
    assert run(*STOP).exit_code == 0


def test_also_if_it_was_switched_on_there(bench, run):
    psu = bench.program("psu1")
    psu.status()
    psu.close()
    left_on(bench, power=False)
    bench.supply.press("CH1", True)
    r = run(*STOP)
    assert r.exit_code == 1 and "psu1 CH1 is on" in r.stderr


def test_a_supply_that_hangs_holds_it_up_for_a_second_and_counts_as_last_seen(bench):
    left_on(bench)
    bench.supply_hangs(4.0)
    t = steady()
    assert "psu1 CH1 is on" in bench.rig.service.before_a_stop()
    assert steady() - t < bench_module._LOOK_S + 0.7


def test_an_output_that_cannot_report_itself_may_be_on(make_bench, run):
    bench = make_bench(supply=WITH_A_BLIND_ONE)
    left_on(bench, channel="CH3")
    assert "psu1 CH3 may be on" in run(*STOP).stderr
    # `safe` has sent it OFF. That only a person can confirm it is said by `safe`, and must not keep the service running
    assert run("safe").exit_code == 2
    assert run(*STOP).exit_code == 0


def test_an_off_that_did_not_get_there_is_on(bench, run):
    left_on(bench)

    def gone(_cmd, conn) -> None:
        conn.lost = True
    bench.supply.hook = gone
    assert run("safe").exit_code == 2
    r = run(*STOP)
    assert r.exit_code == 1 and "psu1 CH1 may be on" in r.stderr


def test_an_older_service_says_nothing(bench, monkeypatch, run):
    left_on(bench)
    ops = bench.rig.service._ops
    real = ops["shutdown"]
    monkeypatch.setitem(ops, "shutdown", lambda conn, h, payload: (real(conn, h, payload), ({"ok": True}, b""))[1])
    r = run(*FORCED)
    assert (r.exit_code, r.output) == (0, "")


def test_an_off_of_a_connected_program_that_did_not_get_there(bench):
    """The program answers for it, and yet the stop will not switch it off either."""
    bench.supply_on()
    bench.relay_on()
    assert bench.rig.service.before_a_stop() == ""

    def gone(_cmd, conn) -> None:
        conn.lost = True
    bench.supply.hook = gone
    with pytest.raises(DsoError):
        bench._programs[0].apply("CH1", on=False)
    assert "psu1 CH1 may be on" in bench.rig.service.before_a_stop()


def is_unreachable(bench: Bench) -> None:
    def gone(_cmd, conn) -> None:
        conn.lost = True
    bench.supply.hook = gone


def pressed(bench: Bench, *on: bool) -> None:
    """Switched at the instrument itself, so no command says it, and a program has seen it each time."""
    psu = bench.program("psu1")
    psu.status()
    for each in on:
        bench.supply.press("CH1", each)
        psu.status()
    psu.close()
    bench.relay_on()


def test_a_supply_that_was_on_and_cannot_be_reached_any_more(bench):
    """What was seen last counts, not that nothing is seen now, however often it is asked."""
    pressed(bench, True)
    is_unreachable(bench)
    for _ in range(3):
        assert "psu1 CH1 may be on" in bench.rig.service.before_a_stop()


def test_asked_again_the_service_does_not_stop_either(bench, run):
    pressed(bench, True)
    bench.rig.close_all()
    is_unreachable(bench)
    for _ in range(2):
        r = run(*STOP)
        assert r.exit_code == 1 and "psu1 CH1 may be on" in r.stderr
    assert not stopped(bench)


def test_somebody_else_has_noticed_first_that_it_cannot_be_reached(bench):
    pressed(bench, True)
    is_unreachable(bench)
    looks = bench.program("psu1")
    assert looks.status().output("CH1").state == "unknown"
    assert "psu1 CH1 may be on" in bench.rig.service.before_a_stop()


def test_what_was_seen_before_the_service_was_ready_counts(bench, monkeypatch):
    """What an earlier service left on is switched off as soon as there is an engine for it, on a thread of its own."""
    bench.rig.dies()
    bench.supply.press("CH1", True)
    real, listens = ScopeService._new_engine, OutputEngine.add_listener

    def looks_first(service, config, open_link):
        if (engine := real(service, config, open_link)) is not None:
            engine.status(engine.open_session("the first", pid=1))
        return engine

    def is_told_at_once(engine, fn):
        remove = listens(engine, fn)
        fn(engine.view())
        return remove
    monkeypatch.setattr(ScopeService, "_new_engine", looks_first)
    bench.rig.start()
    bench.relay_on()
    is_unreachable(bench)
    assert "psu1 CH1 may be on" in bench.rig.service.before_a_stop()
    monkeypatch.setattr(OutputEngine, "add_listener", is_told_at_once)
    bench.rig.dies()
    bench.rig.start()                                   # (its status can be asked for that early)


def test_a_supply_that_was_off_when_it_was_seen_last_is_not_named(bench):
    pressed(bench, True, False)
    is_unreachable(bench)
    for _ in range(2):
        assert bench.rig.service.before_a_stop() == ""


def test_the_supply_of_a_connected_program_that_cannot_be_reached(bench):
    """The end of its program would switch it off, if that got there."""
    bench.supply_on()
    bench.relay_on()
    is_unreachable(bench)
    assert "psu1 CH1 may be on" in bench.rig.service.before_a_stop()


def test_a_supply_that_hangs_and_has_nothing_on_does_not_hold_up_the_relays(bench):
    """It is asked for a second what is on, and that is all: nothing has to be switched off there first."""
    left_on(bench, power=False)
    bench.program("psu1").status()
    bench.supply_hangs(6.0)
    t, begun = RemoteTransport.connect(bench.rig.endpoint, name="stops it", kind="gui"), steady()
    t.shutdown(True)
    t.close()
    wait_until(lambda: bench.board.outputs["dut_power"] == "off", timeout=10)
    assert bench.when("fixture dut_power off") - begun < bench_module._LOOK_S + 1.0


def test_two_who_stop_it_do_not_refuse_each_other(bench):
    bench.relay_on()
    bench.rig.close_all()
    done: list[str] = []

    def stop() -> None:
        t = RemoteTransport.connect(bench.rig.endpoint, name="stops it", kind="gui")
        both.wait(5)
        try:
            t.shutdown(False)
        except ServiceGone:
            pass                                        # the other one was first
        except DsoError as exc:
            done.append(str(exc))
        t.close()
    both = threading.Barrier(2)
    threads = [threading.Thread(target=stop) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert done == []
    wait_until(lambda: stopped(bench), timeout=10)


def test_the_question_leaves_no_program_behind(bench):
    left_on(bench)
    engine = bench.rig.service._slots["psu1"].engine
    assert bench.rig.service.before_a_stop()
    wait_until(lambda: not engine._sessions, timeout=5)


# ---- the rule by itself -----------------------------------------------------------------------------------------
class Supply:
    """As far as `before_a_stop` looks at an engine."""

    def __init__(self, link_open: bool = True, says: str | Exception | None = None, **output) -> None:
        o = OutputView(**{"channel": "CH1", "state": "unknown", "reportable": True, "settable": True, "last_command": None,
                          "responsible": None, "needs_off": False, "uncertain": False, "evidence_at": None, **output})
        self.now, self.asked, self.says = SimpleNamespace(link_open=link_open, outputs=(o,), error=says), 0, says

    def view(self):
        return self.now

    def open_session(self, _name: str, *, pid: int) -> str:
        return "it"

    def status(self, _session: str, **_kw) -> SimpleNamespace:
        self.asked += 1
        if isinstance(self.says, Exception):
            raise self.says
        return self.now

    def end_session(self, _session: str, **_kw) -> None:
        pass


def board(away: list[str], contact: str):
    return SimpleNamespace(away=lambda: bool(away), what_is_away=lambda: away, view=lambda: SimpleNamespace(contact=contact))


def asked(engines: dict, boards: dict, ends=()) -> str:
    return bench_module.before_a_stop(lambda: bench_module.Connected(engines, boards, ends))


@pytest.mark.parametrize("how, output", [
    ("is on", {"state": "on"}),
    ("", {"state": "off", "last_command": True}),
    ("", {}),                                                       # nothing is known, and nothing says that it is on
    ("may be on", {"last_command": True}),
    ("may be on", {"last_command": False, "uncertain": True}),      # an ON before that may still arrive
    ("may be on", {"last_command": False, "needs_off": True}),
    ("", {"last_command": False, "needs_off": True, "reportable": False}),
    ("", {"last_command": False, "needs_off": True, "contradicted": True}),
])
def test_what_counts_as_on(how, output):
    said = asked({"psu1": Supply(**output)}, {"fixture": board(["dut_power"], "open")})
    assert said.startswith(f"When the service stops, this stays as it is: psu1 CH1 {how}. ") if how else said == ""


@pytest.mark.parametrize("says, named", [(None, False), (TimeoutError(), True), ("it said 'x7'", True)])
def test_only_what_has_said_how_it_is_can_be_left_to_the_end_of_its_program(says, named):
    """A question that was given up is over, too, and sometimes a moment before the time to answer is."""
    supply = Supply(says=says, state="on", responsible_session="its program")
    assert ("psu1 CH1 is on" in asked({"psu1": supply}, {"fixture": board(["dut_power"], "open")}, {"its program"})) == named


def test_what_was_seen_last_counts_in_whatever_order_it_is_told():
    seen = bench_module.LastSeen()

    def note(seq: int, state: str, needs_off: bool = False) -> None:
        seen.note(SimpleNamespace(seq=seq, outputs=[SimpleNamespace(channel="CH1", state=state, needs_off=needs_off)]))
    assert not seen.on("CH1")
    note(2, "on")
    note(3, "unknown")
    note(1, "off")
    assert seen.on("CH1") and not seen.on("CH2")
    note(5, "off")
    note(4, "on")
    assert not seen.on("CH1")
    note(6, "on")
    note(7, "on", needs_off=True)               # an OFF that has not been confirmed: the engine says so, until it is
    note(8, "unknown")
    assert not seen.on("CH1")


@pytest.mark.parametrize("away, contact, counts", [([], "closed", False), ([], "open", True), (["dut_power"], "closed", True),
                                                   (["dut_power"], "lost", True)])
def test_which_boards_count(away, contact, counts):
    assert bool(asked({"psu1": Supply(state="on")}, {"fixture": board(away, contact)})) == counts


@pytest.mark.parametrize("link_open", [True, False])
def test_no_connection_is_opened_just_to_ask(link_open):
    supply = Supply(link_open, last_command=True)
    assert "may be on" in asked({"psu1": supply}, {"fixture": board([], "open")})
    assert supply.asked == link_open
