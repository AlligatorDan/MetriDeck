"""How the I/O tab talks to a board: one connection that only looks, one that makes changes and is there only while the
window has control, and one of its own for each "All safe". Against a real service with a simulated board."""
from __future__ import annotations

import dataclasses
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402

from metrideck.auxio import controller  # noqa: E402
from metrideck.auxio.client import IoClient  # noqa: E402
from metrideck.desk import io_worker  # noqa: E402
from metrideck.desk.io_worker import BoardWorker, Done  # noqa: E402
from metrideck.errors import ControlDenied, DsoError  # noqa: E402

from auxio.rig import MODBUS, described  # noqa: E402
from outputs.rig import Pause  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)

ON, OFF = (lambda d: d.set("dut_power", "on")), (lambda d: d.set("dut_power", "off"))
SAFE = {"dut_power": "off", "fan": 100.0}


class Window:
    """The worker, and what it has said."""

    def __init__(self, rig, **kw) -> None:
        self.rig = rig
        self.worker = BoardWorker(next(c for c in rig.configs if c.id == "fixture"), **kw)
        self.described, self.seen, self.failed, self.done, self.control, self.file_changed = [], [], [], [], [], []
        for name in ("described", "seen", "failed", "done", "control", "file_changed"):
            getattr(self.worker, name).connect(getattr(self, name).append, Qt.DirectConnection)
        self.worker.start()

    @property
    def view(self):
        return self.seen[-1].view

    def looks(self) -> Window:
        before = len(self.described)
        self.worker.watch(True)
        wait_until(lambda: len(self.described) > before and self.seen and self.view.contact == "open", timeout=5)
        return self

    def what_became_of(self, number: int, timeout: float = 5) -> Done:
        wait_until(lambda: any(d.number == number for d in self.done), timeout=timeout)
        return next(d for d in self.done if d.number == number)

    def does(self, what: str, fn) -> Done:
        return self.what_became_of(self.worker.ask(what, fn))

    def switches_on(self) -> None:
        assert self.does("dut_power", ON) == Done(self.done[-1].number, "dut_power", "on")
        wait_until(lambda: self.control and self.control[-1], timeout=5)    # (it is said just after the change is)

    def lets_go(self) -> None:
        wait_until(lambda: self.rig.io.view().controller is None and not self.worker.in_control()
                   and (not self.control or self.control[-1] is False), timeout=5)

    def crashes(self) -> None:
        """Its process ends without a word."""
        for client in (self.worker._look, self.worker._changes):
            if client is not None:
                client.abort()
        self.worker.shutdown()


@pytest.fixture
def make_window():
    made: list[Window] = []

    def make(rig, **kw) -> Window:
        made.append(Window(rig, **kw))
        return made[-1]
    yield make
    for w in made:
        w.rig.board.silent, w.rig.board.delay = False, 0.002
        wait_until(w.worker.shutdown, timeout=20)


@pytest.fixture
def window(make_window, io):  # noqa: F811
    return make_window(io)


def sessions(rig) -> int:
    return len(rig.io._access.sessions)


@pytest.fixture
def script(as_process, io):  # noqa: F811
    """`script()`: another program that has opened the board."""
    def make(name: str = "ripple_test.py"):
        with as_process(OTHER_PID):
            return io.client(name)
    return make


def ports(rig) -> int:
    return len([s for s in rig.board._streams if not s.broken])


def holds_up(rig, line: str) -> Pause:
    """The board gets no further than this command until `go` is set."""
    pause = Pause()
    rig.board.before = lambda _n, sent: pause() if sent == line else None
    return pause


# ---- looking -----------------------------------------------------------------------------------------------------
def test_it_says_what_the_board_is_and_then_how_it_is_five_times_a_second(window):
    window.looks()
    for _ in range(4):                          # a machine that stands still for a moment sees fewer, never more
        began, before = time.perf_counter(), len(window.seen)
        time.sleep(1.5)
        rate = (len(window.seen) - before) / (time.perf_counter() - began)
        assert rate < 5.5
        if rate > 3:
            break
    assert rate > 3
    assert [p.id for p in window.described] == ["bench-fixture"] and window.failed == [] == window.control
    assert window.view.output("fan").value == 100.0
    numbers = [m.number for s in window.seen for m in s.messages]
    assert numbers == list(range(1, numbers[-1] + 1))                   # each message once, from the first on


def test_nothing_is_connected_before_somebody_looks(window, io):  # noqa: F811
    time.sleep(0.4)
    assert sessions(io) == 0 and window.seen == []


def test_a_slow_change_does_not_hold_it_up(window, io):  # noqa: F811
    window.looks()
    pause = holds_up(io, "FAN 40")
    number = window.worker.ask("fan", lambda d: d.set("fan", 40))
    assert pause.inside.wait(5)
    before = len(window.seen)
    time.sleep(1.0)
    assert len(window.seen) - before >= 3 and not window.done
    pause.go.set()
    window.what_became_of(number)


# ---- who has control ---------------------------------------------------------------------------------------------
def test_the_first_change_takes_control_and_the_safe_value_gives_it_back(window, io, script):  # noqa: F811
    window.looks()
    window.switches_on()
    wait_until(lambda: window.control == [True])
    assert window.worker.in_control() and io.io.view().controller_name == "MetriDeck"
    time.sleep(1.2)                                             # (it stays so as long as that is on)
    assert window.worker.in_control() and io.board.outputs["dut_power"] == "on"
    window.does("dut_power", OFF)
    window.lets_go()
    assert window.control == [True, False] and sessions(io) == 1
    script().set("dut_power", "on")


def test_a_script_hears_what_to_do_about_it(window, script):
    window.switches_on()
    with pytest.raises(ControlDenied) as said:
        script().set("fan", 50)
    assert str(said.value) == ("fixture is controlled by the MetriDeck window (dut_power is on). Set it to its safe value "
                               "there, or close the window.")


def test_a_command_takes_control_only_for_as_long_as_it_takes(window, io):  # noqa: F811
    assert window.does("move", lambda d: d.run("move", steps=5)).error == ""
    window.lets_go()
    assert "MOVE 5" in io.board.received


def test_a_board_without_outputs_is_let_go_at_once(make_io, make_window):  # noqa: F811
    rig = make_io(outputs=None, reads=[{"send": "STATUS?", "reply": "T={t_board} LID={lid}"}])
    w = make_window(rig)
    assert w.does("move", lambda d: d.run("move", steps=5)).error == ""
    w.lets_go()


def test_an_output_that_cannot_report_itself_is_let_go_once_it_was_told_its_safe_value(make_io, make_window):  # noqa: F811
    outputs = described()["outputs"]
    outputs["dut_power"]["readback"] = "none"
    w = make_window(make_io(outputs=outputs, reads=[{"send": "S", "reply": "FAN={fan} T={t_board} LID={lid}"}]))
    w.switches_on()
    time.sleep(0.3)
    assert w.worker.in_control()
    w.does("dut_power", OFF)
    w.lets_go()


def test_changes_are_made_one_after_the_other(window, io):  # noqa: F811
    numbers = [window.worker.ask("fan", lambda d, v=v: d.set("fan", v)) for v in (10, 20, 30)]
    window.what_became_of(numbers[-1])
    assert [d.number for d in window.done] == numbers and [d.result for d in window.done] == [10.0, 20.0, 30.0]
    assert [line for line in io.board.received if line.startswith("FAN")][-3:] == ["FAN 10", "FAN 20", "FAN 30"]


def test_control_is_kept_until_the_last_of_them(window, io):  # noqa: F811
    """Between two clicks nobody else gets the board."""
    pause = holds_up(io, "MOVE 5")
    first, second = (window.worker.ask("move", lambda d: d.run("move", steps=5)) for _ in range(2))
    assert pause.inside.wait(5)
    pause.go.set()
    window.what_became_of(second)
    window.lets_go()
    assert window.control == [True, False] and [d.error for d in window.done] == ["", ""] and first < second


def test_what_has_failed_is_said_and_the_next_one_works(window, io):  # noqa: F811
    io.board.refuses["FAN 40"] = "out of range"
    done = window.does("fan", lambda d: d.set("fan", 40))
    assert "out of range" in done.error and not done.held and done.result is None and done.what == "fan"
    assert "from 0 to 100 %, not 400" in window.does("fan", lambda d: d.set("fan", 400)).error
    assert window.does("fan", lambda d: d.set("fan", 50)).result == 50.0


def test_what_may_have_been_done_all_the_same_is_said_so(window, io):  # noqa: F811
    io.board.before = lambda _n, sent: io.board.unplug(1.0) if sent == "FAN 40" else None
    assert window.does("fan", lambda d: d.set("fan", 40)).uncertain
    io.board.refuses["FAN 50"] = "out of range"
    done = window.what_became_of(window.worker.type_line("FAN 50"), timeout=10)
    assert not done.uncertain


def test_a_mistake_in_the_program_does_not_end_its_thread(window):
    assert "division" in window.does("fan", lambda d: 1 / 0).error
    assert window.does("fan", lambda d: d.set("fan", 50)).result == 50.0


# ---- leaving the tab ---------------------------------------------------------------------------------------------
def test_whoever_does_not_look_any_more_gives_the_port_back(window, io, monkeypatch):  # noqa: F811
    monkeypatch.setattr(controller, "_UNUSED_S", 0.3)
    window.looks()
    window.does("dut_power", ON)
    window.does("dut_power", OFF)
    window.worker.watch(False)
    wait_until(lambda: sessions(io) == 0)
    wait_until(lambda: ports(io) == 0, timeout=5)
    seen = len(window.seen)
    time.sleep(0.5)
    assert len(window.seen) == seen and window.failed == []
    window.looks()
    assert len(window.described) == 2


def test_but_not_while_something_is_on(window, io, monkeypatch):  # noqa: F811
    monkeypatch.setattr(controller, "_UNUSED_S", 0.3)
    window.looks()
    window.switches_on()
    window.worker.watch(False)
    wait_until(lambda: sessions(io) == 1)
    time.sleep(1.5)
    assert window.worker.in_control() and io.board.outputs["dut_power"] == "on" and ports(io) == 1


# ---- its end -----------------------------------------------------------------------------------------------------
def test_a_window_that_crashes_leaves_the_board_safe(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    window.crashes()
    wait_until(lambda: io.board.outputs == SAFE, timeout=5)


def test_a_window_that_is_closed_leaves_it_as_it_is(window, io):  # noqa: F811
    """It has asked before, and somebody has said that it is to stay on."""
    window.looks()
    window.switches_on()
    assert window.worker.shutdown()
    wait_until(lambda: sessions(io) == 0)
    time.sleep(0.5)
    assert io.board.outputs["dut_power"] == "on" and io.io.view().controller is None


def test_closing_takes_two_seconds_at_most(window, io):  # noqa: F811
    window.looks()
    pause = holds_up(io, "K1 1")
    window.worker.ask("dut_power", ON)
    assert pause.inside.wait(5)
    began = time.perf_counter()
    assert not window.worker.shutdown()                         # (that change is still under way)
    assert 1.8 < time.perf_counter() - began < 2.6
    pause.go.set()
    wait_until(window.worker.shutdown, timeout=10)
    assert len(window.done) == 1


def test_a_silent_board_does_not_hold_it_up(window, io):  # noqa: F811
    window.looks()
    io.board.silent = True
    wait_until(lambda: window.view.contact == "lost", timeout=8)
    began = time.perf_counter()
    assert window.worker.shutdown() and time.perf_counter() - began < 1.0


def test_nor_does_a_service_that_does_not_answer(window, io, monkeypatch):  # noqa: F811
    window.looks()
    pause, view = Pause(), io.io.view
    monkeypatch.setattr(io.io, "view", lambda: (pause(), view())[1])
    assert pause.inside.wait(5)
    began = time.perf_counter()
    assert window.worker.shutdown() and time.perf_counter() - began < 1.0
    pause.go.set()


def test_what_has_not_been_begun_is_not_done_any_more(window, io):  # noqa: F811
    pause = holds_up(io, "FAN 40")
    window.worker.ask("fan", lambda d: d.set("fan", 40))
    window.worker.ask("dut_power", ON)
    assert pause.inside.wait(5)
    assert not window.worker.shutdown(timeout_s=0.1)
    pause.go.set()
    wait_until(window.worker.shutdown, timeout=10)
    assert "K1 1" not in io.board.received and len(window.done) == 1


# ---- all safe ----------------------------------------------------------------------------------------------------
def test_all_safe_waits_for_nothing_and_what_was_asked_before_is_not_done(make_io, make_window):  # noqa: F811
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 3000
    rig = make_io(outputs=outputs)
    w = make_window(rig)
    w.switches_on()
    slow = w.worker.ask("fan", lambda d: d.set("fan", 40))
    wait_until(lambda: "FAN 40" in rig.board.received)
    waiting = w.worker.ask("dut_power", ON)
    ons = rig.board.received.count("K1 1")
    at = time.perf_counter()
    number = w.worker.make_safe(lock=False)
    wait_until(lambda: rig.board.outputs["dut_power"] == "off", timeout=1.0)
    assert time.perf_counter() - at < 1.0
    done = w.what_became_of(number, timeout=8)
    assert {r.channel: r.outcome for r in done.result} == {"dut_power": "confirmed", "fan": "confirmed"} and not done.error
    assert "cut short" in w.what_became_of(slow).error
    assert w.what_became_of(waiting).error == "not done: everything was made safe after that click"
    assert rig.board.outputs == SAFE and rig.board.received.count("K1 1") == ons and not rig.io.view().latched
    w.lets_go()
    w.switches_on()                                             # (and a click after that counts)


def test_but_registers_are_read_all_the_same(make_io, make_window):  # noqa: F811
    """That is no change."""
    rig = make_io(MODBUS)
    w = make_window(rig)
    pause = holds_up(rig, "01 05 00 00 FF 00")
    w.worker.ask("dut_power", ON)
    assert pause.inside.wait(5)
    number = w.worker.read_registers(1, "register", 4, 1)
    safe = w.worker.make_safe(lock=False)
    pause.go.set()
    assert w.what_became_of(safe, timeout=10).error == ""
    assert w.what_became_of(number, timeout=10) == Done(number, "the registers", [0])


def test_nor_what_was_clicked_while_the_window_was_only_connecting(io, make_window):  # noqa: F811
    pause = Pause()

    def connect(config, *, start):
        if threading.current_thread().name.endswith("changes"):
            pause()
        return io_worker.connect(config, start=start)
    w = make_window(io, connect=connect)
    number = w.worker.ask("dut_power", ON)
    assert pause.inside.wait(5)
    assert w.what_became_of(w.worker.make_safe(lock=False)).error == ""
    pause.go.set()
    assert "made safe after that click" in w.what_became_of(number).error and "K1 1" not in io.board.received


def test_all_safe_beside_a_script_is_a_safe_state(window, io, script):  # noqa: F811
    script().set("dut_power", "on")
    done = window.what_became_of(window.worker.make_safe(lock=False))
    assert [r.outcome for r in done.result] == ["confirmed", "confirmed"]
    assert io.io.view().latched and io.board.outputs == SAFE


def test_a_safe_state_locks_the_window_out_as_well(window, io):  # noqa: F811
    window.switches_on()
    done = window.what_became_of(window.worker.make_safe(lock=True))
    assert [r.outcome for r in done.result] == ["confirmed", "confirmed"] and io.io.view().latched
    window.lets_go()
    refused = window.does("dut_power", ON)
    assert "locked by the Safe State of MetriDeck" in refused.error and not refused.held
    window.does("rearm", lambda d: d.rearm())
    window.switches_on()


def test_all_safe_that_reaches_no_service_says_so(io, make_window):  # noqa: F811
    def connect(config, *, start):
        raise DsoError("the MetriDeck service does not answer")
    w = make_window(io, connect=connect)
    assert w.what_became_of(w.worker.make_safe(lock=False)) == \
        Done(1, "All safe", None, "the MetriDeck service does not answer")


# ---- a script has it ---------------------------------------------------------------------------------------------
def test_a_script_that_has_it_is_named(window, script):
    ripple = script()
    ripple.set("fan", 50)
    done = window.does("dut_power", ON)
    assert done.held and "controlled by ripple_test.py" in done.error
    ripple.set("fan", 100)
    ripple.close()
    window.switches_on()


def test_a_board_that_was_removed_is_no_script(window, io, script):  # noqa: F811
    keeper = script()                                           # (it is only let go once nobody uses it)
    keeper.set("fan", 50)
    io.remove()
    done = window.does("fan", lambda d: d.set("fan", 40))
    assert "just letting go of fixture" in done.error and not done.held
    keeper.close()


def test_control_that_was_taken_away_and_given_back_does_not_cost_a_click(window, io, script):  # noqa: F811
    window.switches_on()
    bench = script("bench")
    bench.rearm(bench.safe_state().revision)
    window.switches_on()


def test_a_click_from_before_somebodys_safe_state_is_not_carried_out(io, make_window, script):  # noqa: F811
    pause = Pause()

    def connect(config, *, start):
        pause()
        return io_worker.connect(config, start=start)
    w = make_window(io, connect=connect)
    number = w.worker.ask("dut_power", ON)
    assert pause.inside.wait(5)
    other = script("bench")
    other.rearm(other.safe_state().revision)
    pause.go.set()
    assert "look again" in w.what_became_of(number).error and "K1 1" not in io.board.received


@pytest.mark.parametrize("what", ["a Safe State", "the board has restarted"])
def test_nor_one_from_before_control_was_taken_away(window, io, script, what):  # noqa: F811
    """While something else was still under way: when the window notices, it opens the board anew, and that does not make the
    click any newer."""
    window.switches_on()
    under_way, goes_on = threading.Event(), threading.Event()
    slow = window.worker.ask("slow", lambda _d: (under_way.set(), goes_on.wait(10)))
    assert under_way.wait(5)
    number = window.worker.ask("dut_power", ON)
    time.sleep(0.05)
    if what == "a Safe State":
        bench = script("bench")
        bench.rearm(bench.safe_state().revision)
    else:
        io.board.change("dut_power", "off")
        wait_until(lambda: io.io.view().controller is None and not io.io.on_record(), timeout=5)
    sent = io.board.received.count("K1 1")
    goes_on.set()
    assert window.what_became_of(slow).error == "" and "look again" in window.what_became_of(number).error
    assert io.board.received.count("K1 1") == sent and io.board.outputs["dut_power"] == "off"
    window.switches_on()                                    # (a new click)


def test_a_click_while_the_window_lets_go_counts(io, make_window, monkeypatch):  # noqa: F811
    pause, close = Pause(), IoClient.close

    def slowly(client, **kw):
        if threading.current_thread().name.endswith("changes"):
            pause()
        return close(client, **kw)
    monkeypatch.setattr(IoClient, "close", slowly)
    w = make_window(io)
    w.does("move", lambda d: d.run("move", steps=5))
    assert pause.inside.wait(5)
    number = w.worker.ask("dut_power", ON)
    time.sleep(0.05)
    pause.go.set()
    assert w.what_became_of(number).error == ""


# ---- the service goes --------------------------------------------------------------------------------------------
def test_the_service_ends_and_comes_back(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    io.service.stop()
    wait_until(lambda: window.failed, timeout=5)
    assert window.failed[0] == ("The MetriDeck service is not running or cannot be reached. The board is connected again as "
                                "soon as it can be.")
    wait_until(lambda: not window.worker.in_control() and window.control == [True, False], timeout=5)
    time.sleep(1.5)
    assert len(window.failed) == 1                              # (it is said once)
    seen = len(window.seen)
    io.start()
    wait_until(lambda: len(window.seen) > seen + 2, timeout=8)
    assert len(window.described) == 2
    window.switches_on()
    io.service.stop()
    wait_until(lambda: len(window.failed) == 2, timeout=5)      # (and again when it goes again)


def test_a_board_that_cannot_be_used_says_why_and_is_tried_again(io, make_window):  # noqa: F811
    refusals = [DsoError("fixture cannot be used: its file is broken")] * 2

    def connect(config, *, start):
        if refusals:
            raise refusals.pop()
        return io_worker.connect(config, start=start)
    w = make_window(io, connect=connect).looks()
    assert w.failed == ["fixture cannot be used: its file is broken"]


@pytest.mark.parametrize("start", [False, True])
def test_only_a_click_starts_a_service(io, monkeypatch, start):  # noqa: F811
    started = []
    monkeypatch.setattr(io_worker.launch, "ensure_service", lambda: started.append(True))
    monkeypatch.setattr(io_worker.launch, "service_entry", lambda *a, **kw: None)
    monkeypatch.setattr(io_worker.launch, "find_service", lambda: None)
    with pytest.raises(DsoError, match="service is not running"):
        io_worker.connect(io.configs[-1], start=start)
    assert started == [True] * start


def test_it_is_started_once_and_not_again_and_again(io, make_window):  # noqa: F811
    """Whoever stops the service on purpose does not want it back a second later."""
    starts = []

    def connect(config, *, start):
        starts.append(start)
        raise DsoError("no")
    w = make_window(io, connect=connect)
    w.worker.watch(True)
    wait_until(lambda: len(starts) >= 2, timeout=5)
    assert starts[:2] == [True, False]


def test_a_service_that_does_not_have_the_board_is_named(io, monkeypatch):  # noqa: F811
    monkeypatch.setattr(io_worker.launch, "service_entry", lambda *a, **kw: None)
    with pytest.raises(DsoError, match="the running MetriDeck service does not have 'fixture'"):
        io_worker.connect(io.configs[-1], start=True)


# ---- letting go --------------------------------------------------------------------------------------------------
def test_letting_go_frees_the_port_at_once_until_somebody_connects_again(window, io):  # noqa: F811
    window.looks()
    window.does("dut_power", ON)
    window.does("dut_power", OFF)
    assert window.what_became_of(window.worker.let_go()) == Done(3, "Disconnect", None, "")
    assert ports(io) == 0 and sessions(io) == 0
    seen = len(window.seen)
    time.sleep(1.3)
    assert len(window.seen) == seen and ports(io) == 0 and window.failed == []
    assert window.does("dut_power", ON).error == "not done: fixture is disconnected"
    window.worker.watch(False)
    window.worker.watch(True)                                   # (also after another tab was open)
    time.sleep(0.4)
    assert len(window.seen) == seen and "K1 1" not in io.board.received[-3:]
    window.worker.connect_again()
    wait_until(lambda: len(window.seen) > seen, timeout=5)
    window.switches_on()


def test_also_right_after_the_last_click(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    window.worker.ask("dut_power", OFF)
    assert window.what_became_of(window.worker.let_go()).error == "" and ports(io) == 0


def test_it_is_not_let_go_while_something_is_on(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    assert window.what_became_of(window.worker.let_go()).error == \
        "fixture stays connected: dut_power is not at its safe value"
    seen = len(window.seen)
    wait_until(lambda: len(window.seen) > seen + 2)
    assert window.worker.in_control() and io.board.outputs["dut_power"] == "on"


def test_nor_while_a_script_uses_it(window, script):
    window.looks()
    ripple = script()
    assert window.what_became_of(window.worker.let_go()).error == "fixture stays connected: ripple_test.py uses it"
    ripple.close()
    assert window.what_became_of(window.worker.let_go()).error == ""


def test_connecting_again_while_it_is_connected_changes_nothing(window):
    window.looks()
    window.worker.connect_again()
    before = len(window.seen)
    time.sleep(1.0)
    assert len(window.described) == 1 and len(window.seen) - before <= 6


def test_whoever_comes_back_is_told_again_why_it_cannot_be_looked_at(make_window, io):  # noqa: F811
    def refused(_config, *, start):
        raise DsoError("no such port: COM7")
    window = make_window(io, connect=refused)
    for times in (1, 2):
        window.worker.watch(True)
        wait_until(lambda: len(window.failed) >= times, timeout=3)
        time.sleep(1.3)
        assert window.failed == ["no such port: COM7"] * times, "and not once a second"
        window.worker.watch(False)


def test_nor_does_it_start_a_service_that_ends_later(io, make_window):  # noqa: F811
    starts = []

    def connect(config, *, start):
        starts.append(start)
        return io_worker.connect(config, start=False)
    w = make_window(io, connect=connect).looks()
    w.worker.connect_again()
    w.worker._look.abort()
    wait_until(lambda: len(starts) == 2, timeout=5)
    assert starts == [True, False]


def test_it_stays_disconnected_when_the_service_comes_back(window, io):  # noqa: F811
    window.looks()
    window.what_became_of(window.worker.let_go())
    io.service.stop()
    io.start()
    time.sleep(1.5)
    assert len(window.described) == 1 and window.failed == []


def test_letting_go_just_as_the_connection_is_lost(window):
    window.looks()
    window.worker._look.abort()
    assert window.what_became_of(window.worker.let_go()).error == ""


def test_letting_go_while_there_is_no_contact_with_the_service(window, io):  # noqa: F811
    window.looks()
    io.service.stop()
    wait_until(lambda: window.failed, timeout=5)
    assert window.what_became_of(window.worker.let_go()).error == ""
    io.start()
    time.sleep(1.5)
    assert len(window.described) == 1


def test_letting_go_just_as_the_connection_that_makes_changes_is_lost(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    window.worker._changes.abort()
    wait_until(lambda: io.board.outputs["dut_power"] == "off" and not io.io.on_record(), timeout=5)
    assert window.what_became_of(window.worker.let_go()).error == ""
    wait_until(lambda: ports(io) == 0, timeout=5)


# ---- its description file ------------------------------------------------------------------------------------------
NEW_NAME = "Bench fixture (Mega)", "Fixture, new"


def test_it_says_within_two_seconds_that_the_file_has_changed(window, io):  # noqa: F811
    window.looks()
    time.sleep(1.2)
    assert window.file_changed == []
    io.edit(*NEW_NAME)
    wait_until(lambda: window.file_changed == [True], timeout=2)
    io.edit(*reversed(NEW_NAME))
    wait_until(lambda: window.file_changed == [True, False], timeout=2)


def test_it_says_that_the_file_is_gone(window, io):  # noqa: F811
    window.file_gone = []
    window.worker.file_gone.connect(window.file_gone.append, Qt.DirectConnection)
    window.looks()
    source = Path(window.described[-1].source)
    text = source.read_bytes()
    source.unlink()
    wait_until(lambda: window.file_gone == [True], timeout=3)
    assert "is gone" in window.what_became_of(window.worker.use_new_file()).error and window.view.contact == "open"
    source.write_bytes(text)
    wait_until(lambda: window.file_gone == [True, False], timeout=3)
    assert window.file_changed == []


def test_the_new_file_counts_once_somebody_says_so(window, io):  # noqa: F811
    window.looks()
    io.edit(*NEW_NAME)
    wait_until(lambda: window.file_changed == [True], timeout=2)
    assert window.view.contact == "open" and window.described[-1].display_name == NEW_NAME[0]
    began = time.monotonic()
    assert window.what_became_of(window.worker.use_new_file()).error == ""
    wait_until(lambda: window.described[-1].display_name == NEW_NAME[1], timeout=3)
    wait_until(lambda: window.file_changed == [True, False], timeout=2)
    assert time.monotonic() - began < 2.5 and window.failed == [] and sessions(io) == 1
    window.switches_on()


def test_a_mistake_in_it_is_said_and_the_old_one_goes_on(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    window.does("dut_power", OFF)
    connected = len(io.board._streams)
    io.edit("safe: off", "safe: maybe")
    assert "maybe" in window.what_became_of(window.worker.use_new_file()).error
    seen = len(window.seen)
    wait_until(lambda: len(window.seen) > seen + 2, timeout=3)
    assert len(window.described) == 1 and len(io.board._streams) == connected and window.view.contact == "open"


def test_a_file_that_describes_another_board_by_now(window, io):  # noqa: F811
    window.looks()
    io.edit("id: bench-fixture", "id: other")
    assert "'other'" in window.what_became_of(window.worker.use_new_file()).error


def test_options_of_the_list_have_to_fit_the_new_file(make_io, make_window):  # noqa: F811
    rig = make_io()
    w = make_window(rig)
    w.worker.config = dataclasses.replace(w.worker.config, options=(("timeout_s", 0.1),))
    w.looks()
    rig.edit(*NEW_NAME)
    assert "timeout_s" in w.what_became_of(w.worker.use_new_file()).error


def test_not_while_something_is_on(window, io):  # noqa: F811
    window.looks()
    window.switches_on()
    io.edit(*NEW_NAME)
    done = window.what_became_of(window.worker.use_new_file())
    assert done.error == "The old file still counts: dut_power is not at its safe value"
    assert io.board.outputs["dut_power"] == "on" and window.worker.in_control()
    window.does("dut_power", OFF)
    assert window.what_became_of(window.worker.use_new_file()).error == ""


def test_nor_while_a_script_uses_the_board(window, io, script):  # noqa: F811
    window.looks()
    other = script()
    io.edit(*NEW_NAME)
    assert window.what_became_of(window.worker.use_new_file()).error == "The old file still counts: ripple_test.py uses it"
    other.set("dut_power", "on")
    assert window.view.contact == "open"


def test_a_slow_disk_holds_up_no_readout(window, io, monkeypatch):  # noqa: F811
    pause = Pause()

    def slow(profile):
        pause()
        return True
    monkeypatch.setattr(io_worker, "file_has_changed", slow)
    window.looks()
    assert pause.inside.wait(3)
    seen = len(window.seen)
    time.sleep(1.0)
    assert len(window.seen) - seen >= 3 and window.file_changed == []
    pause.go.set()
    wait_until(lambda: window.file_changed == [True], timeout=2)


def test_nobody_looks_at_the_file_while_the_tab_is_closed(window, io, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(io_worker, "file_has_changed", lambda profile: asked.append(profile.id) or False)
    window.looks()
    wait_until(lambda: asked, timeout=3)
    window.worker.watch(False)
    time.sleep(0.3)
    before = len(asked)
    time.sleep(1.5)
    assert len(asked) == before


def test_no_new_file_for_a_board_that_was_never_reached(io, make_window):  # noqa: F811
    assert "is not connected" in (w := make_window(io)).what_became_of(w.worker.use_new_file()).error
