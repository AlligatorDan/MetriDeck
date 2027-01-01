"""A person stops a script just while something of it ends by itself, or after it has lost a board: whatever may still be on is
named, and nobody else's instrument is touched, waited for or named."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.auxio.driver import IoDriver
from metrideck.errors import ControlEnded, DsoError, StaleDecision
from metrideck.outputs.client import OutputClient
from metrideck.pytest_plugin import _make_board_safe
from metrideck.service import bench as bench_module
from metrideck.service import boards as boards_module
from metrideck.service.stopped import Had, allow_again, stop_program

from auxio.rig import TEXT
from outputs.rig import Pause, caught, in_thread

from . import test_bench_safe
from .conftest import wait_until
from .test_bench_safe import ONE_OUTPUT, Bench, Timed, outcomes
from .test_stop_a_program import OTHER, PID, Script, stopped

make_bench, bench = test_bench_safe.make_bench, test_bench_safe.bench           # fixtures
RELAY, FAN, SUPPLY = ("fixture", "dut_power"), ("fixture", "fan"), ("psu1", "CH1")


def its_connection(bench: Bench, ident: str = "fixture", pid: int = PID):
    return next(c for c in bench.rig.service._conns if c.slot is not None and c.slot.config.id == ident and c.client.pid == pid)


@pytest.fixture
def before_the_ends(monkeypatch):
    """Everything has been taken from the script, and nothing of it has been ended yet: this runs then."""
    def meanwhile(what) -> None:
        side_by_side = bench_module.side_by_side

        def after_that(*args):
            what()
            return side_by_side(*args)
        monkeypatch.setattr(bench_module, "side_by_side", after_that)
    return meanwhile


# ---- its connections go ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("keep", [False, True])
def test_a_board_whose_connection_goes_just_then_goes_safe_all_the_same(bench, as_process, before_the_ends, keep):
    script = Script(bench, as_process, keep=keep, instruments=("psu1", "fixture"))
    script.all_on()

    def goes() -> None:
        script.board.abort()
        wait_until(lambda: all(c.io is None for c in bench.rig.service._conns), timeout=5)
        time.sleep(0.05)
    before_the_ends(goes)
    done = stop_program("psu1", script.supply.session, PID)
    assert outcomes(done.results) == {SUPPLY: "confirmed", RELAY: "confirmed", FAN: "confirmed"}
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off") and bench.board.outputs["dut_power"] == "off"


def test_a_board_whose_connection_goes_just_then_and_that_does_not_answer_is_named(bench, as_process, before_the_ends):
    script = Script(bench, as_process, instruments=("fixture",))
    script.all_on()
    controller = bench.rig.io.view().controller
    bench.board.unplug()
    before_the_ends(script.board.abort)
    done = stop_program("fixture", controller, PID)
    assert outcomes(done.results)[RELAY] == "failed" and bench.board.outputs["dut_power"] == "on"


def test_a_board_that_still_waits_for_its_supply_after_a_crash_is_waited_for(bench, script_with_both):
    """The script has lost the board first: its relay waits up to 2 s for the supply, which is still on."""
    script_with_both.board.abort()
    wait_until(lambda: bench.board.outputs["fan"] == 100, timeout=5)
    assert bench.board.outputs["dut_power"] == "on"
    done = stop_program("psu1", script_with_both.supply.session, PID)
    assert outcomes(done.results)[RELAY] == "confirmed" and bench.board.outputs["dut_power"] == "off"
    assert bench.when("psu1 CH1 off") < bench.when("fixture dut_power off")


def test_what_did_not_go_off_when_its_connection_went_is_named(bench, script_with_both, monkeypatch):
    bench.board.unplug()
    script_with_both.board.abort()
    wait_until(lambda: all(c.io is None for c in bench.rig.service._conns), timeout=5)
    time.sleep(0.2)
    done = stop_program("psu1", script_with_both.supply.session, PID)
    assert outcomes(done.results)[SUPPLY] == "confirmed" and outcomes(done.results)[RELAY] == "failed"


def test_a_supply_that_hangs_after_its_connection_went_is_named(bench, script_with_both, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 1.0)
    bench.supply_hangs(6.0)
    script_with_both.supply.abort()
    wait_until(lambda: len(bench.rig.service._conns) == 1, timeout=5)
    done = stop_program("fixture", bench.rig.io.view().controller, PID)
    assert outcomes(done.results)[SUPPLY] == "failed"


def test_what_it_has_left_on_on_purpose_by_closing_it_before_is_not_touched(bench, script_with_both):
    script_with_both.board.close()
    assert bench.board.outputs["dut_power"] == "on"
    done = stop_program("psu1", script_with_both.supply.session, PID)
    assert outcomes(done.results) == {SUPPLY: "confirmed"} and bench.board.outputs["dut_power"] == "on"


@pytest.fixture
def script_with_both(bench, as_process):
    script = Script(bench, as_process, instruments=("psu1", "fixture"))
    script.all_on()
    return script


@pytest.mark.parametrize("ident", ["psu1", "fixture"])
def test_one_that_is_just_being_closed_is_not_the_scripts_any_more(bench, script_with_both, monkeypatch, ident):
    """The window has to look again; the script is not stopped."""
    of, client = (bench.rig.io, script_with_both.board) if ident == "fixture" else \
        (bench.rig.service._slots["psu1"].engine, script_with_both.supply)
    pause, end = Pause(), of.end_session

    def slow(*args, **kw):
        pause()
        return end(*args, **kw)
    monkeypatch.setattr(of, "end_session", slow)
    t, _out = in_thread(client.close)
    assert pause.inside.wait(5)
    refused = caught(lambda: stop_program(ident, of.view().controller, PID))
    pause.go.set()
    t.join(10)
    assert isinstance(refused, StaleDecision) and not stopped(bench), refused


def its_sessions(bench: Bench, ident: str) -> list:
    slot = bench.rig.service._slots[ident]
    those = slot.board._access.sessions if slot.board is not None else slot.engine._sessions
    return [s for s in those.values() if s.pid == PID]


@pytest.mark.parametrize("ident", ["psu1", "fixture"])
def test_one_that_is_closed_while_the_window_asks_is_not_stopped(bench, script_with_both, monkeypatch, ident):
    """It was in control when the service looked, and has ended a moment later."""
    service, controller = bench.rig.service, bench.rig.service._slots[ident]
    controller = (controller.board or controller.engine).view().controller
    in_control = service._is_in_control
    monkeypatch.setattr(service, "_is_in_control", lambda conn, which: in_control(conn, which) and not conn.ends())
    assert isinstance(caught(lambda: stop_program(ident, controller, PID)), StaleDecision)
    assert not stopped(bench) and len(its_sessions(bench, ident)) == 1


@pytest.mark.parametrize("ident", ["psu1", "fixture"])
def test_a_close_that_comes_a_moment_after_the_stop_leaves_nothing_on(bench, script_with_both, monkeypatch, before_the_ends, ident):
    """It was under way already, and is there before anything has been switched off: it is about the new session then."""
    op, client = ("io_end", script_with_both.board) if ident == "fixture" else ("out_end", script_with_both.supply)
    ops, asked, closed = bench.rig.service._ops, [], threading.Event()
    before_the_ends(lambda: closed.wait(5))
    end, controller = ops[op], client.session

    def is_stopped_first(conn, header, payload):
        if not asked:
            asked.append(in_thread(lambda: stop_program(ident, controller, PID)))
            wait_until(lambda: conn.next_session is not None, timeout=5)
        try:
            return end(conn, header, payload)
        finally:
            closed.set()
    monkeypatch.setitem(ops, op, is_stopped_first)
    client.close()
    (thread, out), = asked
    thread.join(10)
    assert outcomes(out[0].results) == {SUPPLY: "confirmed", RELAY: "confirmed", FAN: "confirmed"}
    assert not bench.rig.power["psu1"].outputs["CH1"].on and bench.board.outputs["dut_power"] == "off"
    wait_until(lambda: not its_sessions(bench, ident), timeout=5)


def test_what_went_off_when_its_connection_went_is_not_named_again(bench, script_with_both):
    script_with_both.supply.abort()
    wait_until(lambda: not bench.rig.power["psu1"].outputs["CH1"].on and len(bench.rig.service._conns) == 1, timeout=5)
    time.sleep(0.2)
    done = stop_program("fixture", script_with_both.board.session, PID)
    assert outcomes(done.results) == {RELAY: "confirmed", FAN: "confirmed"}


def test_what_is_named_for_want_of_an_answer_is_its_own(bench, as_process):
    """It has looked at the board, which another program controls."""
    other, script = Script(bench, as_process, OTHER, instruments=("fixture",)), Script(bench, as_process, instruments=("fixture",))
    other.all_on()
    board = bench.rig.io
    assert Had("fixture", board, script.board.session, True).may_be_on() == []
    assert Had("fixture", board, other.board.session, True).may_be_on() == ["dut_power", "fan"]


# ---- a board it has lost before -------------------------------------------------------------------------------------
def test_a_board_without_contact_is_named(make_io, as_process):
    """It is not in control any more, but it is what has switched that on."""
    no_timer = "".join(line for line in TEXT.splitlines(True) if "keepalive" not in line).replace("timeout_s: 2 ", "timeout_s: 0.5 ")
    assert "keepalive" not in no_timer and "timeout_s: 0.5" in no_timer
    rig = make_io(no_timer, power={"psu1": Timed(ONE_OUTPUT)}, timer=False)
    with as_process(PID):
        supply, board = OutputClient.connect(rig.endpoint, "psu1", name="ripple_test.py"), rig.client("ripple_test.py")
    supply.status(), supply.apply("CH1", on=True), board.set("dut_power", "on")
    rig.board.unplug()
    wait_until(lambda: rig.io.view().contact == "lost", timeout=5)
    assert rig.io.view().controller is None and rig.board.outputs["dut_power"] == "on"
    done = stop_program("psu1", supply.session, PID)
    supply.abort()
    assert outcomes(done.results)[SUPPLY] == "confirmed" and outcomes(done.results)[RELAY] == "failed"


def test_a_board_that_a_safe_state_did_not_reach_is_named(bench, script_with_both):
    bench.board.unplug()
    assert {r.outcome for r in bench.rig.client("other").safe_state().results} == {"failed"}
    done = stop_program("psu1", script_with_both.supply.session, PID)
    assert outcomes(done.results)[RELAY] == "failed" and bench.board.outputs["dut_power"] == "on"


# ---- what is somebody else's ----------------------------------------------------------------------------------------
def test_a_board_it_only_reads_is_neither_waited_for_nor_named(bench, as_process, monkeypatch):
    monkeypatch.setattr(bench_module, "WITHIN_S", 5.0)
    other = Script(bench, as_process, OTHER, name="soak.py", instruments=("fixture",))
    other.all_on()
    script = Script(bench, as_process, instruments=("psu1", "fixture"))
    script.supply.apply("CH1", on=True)
    script.board.refresh()
    t, out = in_thread(lambda: other.board.check_timer(3))
    wait_until(lambda: bench.rig.io._silence, timeout=5)
    began = steady()
    done = stop_program("psu1", script.supply.session, PID)
    assert outcomes(done.results) == {SUPPLY: "confirmed"} and steady() - began < 2.0 and bench.rig.io._silence
    t.join(10)
    assert isinstance(out[0], dict), out


def test_each_output_is_named_once(bench, as_process, monkeypatch):
    """Also if it has two connections to a board that does not answer in time."""
    monkeypatch.setattr(bench_module, "WITHIN_S", 0.5)
    script, second = (Script(bench, as_process, instruments=("fixture",)) for _ in range(2))
    script.all_on()
    controller, bench.board.delay = bench.rig.io.view().controller, 2.0
    done = stop_program("fixture", controller, PID)
    bench.board.delay = 0.002
    assert sorted((r.instrument, r.channel) for r in done.results) == [RELAY, FAN]
    second.board.abort()


def test_the_service_goes_on_while_a_board_is_busy(bench, script_with_both):
    """Everybody else gets their answers at once, also if one of its connections ends just then."""
    conn, asked = its_connection(bench), threading.Event()
    gets = conn.gets

    def ends_just_then(*args) -> bool:
        conn.ended = True
        asked.set()
        return gets(*args)
    conn.gets = ends_just_then
    t, _out = in_thread(lambda: script_with_both.board.check_timer(3))
    wait_until(lambda: bench.rig.io._silence, timeout=5)
    s, _done = in_thread(lambda: stop_program("psu1", script_with_both.supply.session, PID))
    assert asked.wait(5)
    began = steady()
    bench.rig.service.status_v2()
    assert steady() - began < 1.5
    t.join(10), s.join(10)


# ---- allowed again at once ------------------------------------------------------------------------------------------
def held_back(bench: Bench, monkeypatch, ident: str) -> Pause:
    """The script's request has failed because it was stopped, and is held there until `go`."""
    conn, pause = its_connection(bench, ident), Pause()
    goes_on = conn.goes_on

    def after_that():
        if conn.next_session is not None:
            pause()
        return goes_on()
    monkeypatch.setattr(conn, "goes_on", after_that)
    return pause


def test_what_was_under_way_when_it_was_stopped_is_not_done_again(bench, as_process, monkeypatch):
    """...not even if the script may go on by then."""
    script = Script(bench, as_process, instruments=("fixture",))
    script.all_on()
    pause, begun, check_timer = held_back(bench, monkeypatch, "fixture"), [], bench.rig.io.check_timer
    monkeypatch.setattr(bench.rig.io, "check_timer", lambda *args, **kw: begun.append(args) or check_timer(*args, **kw))
    t, out = in_thread(lambda: script.board.check_timer(1.0))
    wait_until(lambda: bench.rig.io._silence, timeout=5)
    stop_program("fixture", bench.rig.io.view().controller, PID)
    assert pause.inside.wait(5)
    allow_again(PID)
    pause.go.set()
    t.join(10)
    assert isinstance(out[0], ControlEnded) and "was stopped from the MetriDeck window" in str(out[0]) and len(begun) == 1, out


def test_an_off_that_was_under_way_is_done_without_its_settings(bench, as_process, monkeypatch):
    script = Script(bench, as_process, instruments=("psu1",))
    script.supply.apply("CH1", volts=5.0, on=True)
    engine, pause = bench.rig.service._slots["psu1"].engine, held_back(bench, monkeypatch, "psu1")
    apply, first = engine.apply, Pause()

    def slow(*args, **kw):
        first()
        return apply(*args, **kw)
    monkeypatch.setattr(engine, "apply", slow)
    t, out = in_thread(lambda: script.supply.apply("CH1", volts=12.0, on=False))
    assert first.inside.wait(5)
    stop_program("psu1", script.supply.session, PID)
    first.go.set()
    assert pause.inside.wait(5)
    allow_again(PID)
    bench.supply.press("CH1", True)
    pause.go.set()
    t.join(10)
    assert isinstance(out[0], ControlEnded) and not bench.supply.is_on("CH1"), out
    assert script.supply.status().output("CH1").v_set == 5.0


def test_once_allowed_again_a_test_run_still_makes_its_board_safe(bench, as_process):
    """Afterwards it looks whether it is the one in control."""
    script = Script(bench, as_process, name="pytest", instruments=("fixture",))
    board = IoDriver(script.board.profile, script.board, instrument_id="fixture")
    board.set("dut_power", "on")
    stop_program("fixture", board.session, PID)
    assert isinstance(caught(lambda: board.set("dut_power", "on")), ControlEnded)
    allow_again(PID)
    board.set("dut_power", "on")
    assert board.session == bench.rig.io.view().controller
    assert _make_board_safe(board) == (True, None) and bench.board.outputs["dut_power"] == "off"


def test_once_allowed_again_its_safe_state_gets_a_connection_of_its_own(bench, as_process):
    script = Script(bench, as_process, instruments=("psu1",))
    script.supply.apply("CH1", on=True)
    stop_program("psu1", script.supply.session, PID)
    assert isinstance(caught(lambda: script.supply.apply("CH1", on=True)), ControlEnded)
    allow_again(PID)
    script.supply.status(), script.supply.apply("CH1", on=True)
    assert script.supply.session == bench.rig.service._slots["psu1"].engine.view().controller == script.supply.auth.session
    with as_process(PID):
        script.supply._reopen_urgent().abort()


# ---- odd programs ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("pid", [-999999, True, "x", None])
def test_a_process_number_that_is_none_counts_as_not_given(bench, as_process, pid):
    """The program is known by its connection then, and stays stopped as long as that is there."""
    with bench.rig.raw(pid=pid, name="a.vi") as send:
        assert send("io_set", output="dut_power", value="on", decided_at=steady())["ok"]
        stop_program("fixture", bench.rig.io.view().controller, 0)
        time.sleep(1.3)
        assert stopped(bench) and not send("io_set", output="dut_power", value="on", decided_at=steady())["ok"]
    wait_until(lambda: not stopped(bench), timeout=3)


def test_a_connection_for_a_safe_state_ends_well_on_a_board_that_is_closed(bench):
    """...so that the service still knows that nobody uses it."""
    busy = bench.rig.slot._sessions
    with bench.rig.raw(io_urgent=True):
        wait_until(lambda: bench.rig.slot._sessions == busy + 1)
        bench.rig.io.close()
    wait_until(lambda: bench.rig.slot._sessions == busy)


# ---- what tells the others of changes -------------------------------------------------------------------------------
def test_many_changes_at_once_take_one_thread():
    pause, told, threads = Pause(), [], []

    def tell() -> None:
        told.append(threading.current_thread())
        pause()
    aside = boards_module._Aside(tell)
    run = aside._run

    def counted() -> None:                                      # (only its own: one of another test may end just now)
        threads.append(threading.current_thread())
        run()
    aside._run = counted
    aside()
    assert pause.inside.wait(5)
    for _ in range(50):
        aside()
    pause.go.set()
    wait_until(lambda: len(told) == 2)
    time.sleep(0.05)
    assert len(threads) == 1 and set(told) == set(threads)
    assert len(told) == 2                                       # (once for all that came meanwhile)
    aside()
    wait_until(lambda: len(told) == 3)


def test_a_change_that_cannot_be_told_does_not_keep_the_next_from_it(caplog):
    told = []

    def tell() -> None:
        told.append(1)
        if len(told) == 1:
            raise DsoError("not now")
    aside = boards_module._Aside(tell)
    aside()
    wait_until(lambda: "not now" in caplog.text)
    aside()
    wait_until(lambda: len(told) == 2)


def test_the_messages_of_one_answer_never_take_more_than_their_share():
    from metrideck.auxio.messages import Message

    long = [Message(n, 0.0, "?", "x" * 1000, "routine", "y" * 1000) for n in range(1, 500)]
    data = boards_module._what_fits(long)
    assert boards_module.MAX_PAYLOAD // 2 - 3000 < len(data) <= boards_module.MAX_PAYLOAD // 2
    assert boards_module._what_fits(long[:1]) != b"[]"
