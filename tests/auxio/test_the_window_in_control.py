"""The MetriDeck window as the program in control: what others are told, and making everything safe from another connection
of the same program."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import ControlDenied, DsoError, SafeStateLatched, StaleDecision

from .rig import described

WINDOW = {"name": "MetriDeck", "pid": 77, "window": True}


def refusal(rig, session) -> str:
    with pytest.raises(ControlDenied) as said:
        rig.io.set(session, "fan", 50)
    return str(said.value)


# ---- what a script is told --------------------------------------------------------------------------------------
def test_a_script_is_told_what_is_on_and_where_to_switch_it_off(rig):
    window, script = rig.session(**WINDOW), rig.session("ripple_test.py", pid=5)
    rig.io.set(window, "dut_power", "on")
    assert refusal(rig, script) == ("fixture is controlled by the MetriDeck window (dut_power is on). Set it to its safe "
                                    "value there, or close the window.")
    rig.io.set(window, "fan", 40)
    assert refusal(rig, script) == ("fixture is controlled by the MetriDeck window (dut_power is on, fan is 40 %). Set them "
                                    "to their safe values there, or close the window.")
    rig.io.set(window, "dut_power", "off")
    assert "(fan is 40 %). Set it to its safe value" in refusal(rig, script)


def test_that_it_is_only_busy(rig):
    """A command, for example: nothing is on, and it lets go as soon as that is done."""
    window, script = rig.session(**WINDOW), rig.session("ripple_test.py", pid=5)
    rig.io.run(window, "move", {"steps": 5})
    assert refusal(rig, script) == ("fixture is controlled by the MetriDeck window, which is just changing something. Try "
                                    "again in a moment.")


def test_that_the_board_has_not_said_what_it_is(rig):
    window, script = rig.session(**WINDOW), rig.session("ripple_test.py", pid=5)
    rig.io.set(window, "dut_power", "on")
    rig.io._outs["dut_power"].forget_reading()
    assert "window (dut_power is UNKNOWN). Set it to its safe value" in refusal(rig, script)


def test_that_the_board_cannot_say_it(make_rig):
    outputs = described()["outputs"]
    outputs["dut_power"]["readback"] = "none"
    rig = make_rig(outputs=outputs, reads=[{"send": "S", "reply": "FAN={fan} T={t_board} LID={lid}"}])
    window, script = rig.session(**WINDOW), rig.session("ripple_test.py", pid=5)
    rig.io.set(window, "dut_power", "on")
    assert "window (dut_power was set to on). Set it to its safe value" in refusal(rig, script)


def test_a_script_in_control_is_named_as_before(rig):
    a, window = rig.session("ripple_test.py", pid=5), rig.session(**WINDOW)
    rig.io.set(a, "dut_power", "on")
    assert refusal(rig, window) == ("Bench fixture (Mega) is controlled by ripple_test.py (process 5). Others can read it "
                                    "and make it safe.")


# ---- all safe, from another connection of the window ------------------------------------------------------------
def test_making_everything_safe_by_the_program_in_control_locks_nothing(rig):
    changes, other = rig.session(**WINDOW), rig.session(**WINDOW)
    rig.io.set(changes, "dut_power", "on")
    rig.io.set(changes, "fan", 40)
    assert [r.outcome for r in rig.io.all_safe(other)] == ["confirmed", "confirmed"]
    view = rig.io.view()
    assert not view.latched and view.controller == changes and rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    rig.clock.sleep(0.01)
    rig.io.set(changes, "dut_power", "on")                      # (a click after that counts)


def test_what_it_asked_for_before_is_not_done_any_more(rig):
    changes, other = rig.session(**WINDOW), rig.session(**WINDOW)
    rig.io.set(changes, "dut_power", "on")
    decided = rig.clock.now
    rig.clock.sleep(0.01)
    rig.io.all_safe(other)
    sent = len(rig.board.received)
    for late in (lambda: rig.io.set(changes, "dut_power", "on", decided_at=decided),
                 lambda: rig.io.set(changes, "fan", 100, decided_at=decided),
                 lambda: rig.io.run(changes, "move", {"steps": 5}, decided_at=decided)):
        with pytest.raises(StaleDecision, match="look again"):
            late()
    assert len(rig.board.received) == sent


def test_also_if_it_was_not_in_control_yet(rig):
    """Its first change has been clicked, and is still on its way."""
    changes, other = rig.session(**WINDOW), rig.session(**WINDOW)
    decided = rig.clock.now
    rig.clock.sleep(0.01)
    rig.io.all_safe(other)
    with pytest.raises(StaleDecision):
        rig.io.set(changes, "dut_power", "on", decided_at=decided)
    assert "K1 1" not in rig.board.received


def test_what_other_programs_have_asked_for_is_done(rig):
    script, other = rig.session("ripple_test.py", pid=5), rig.session(**WINDOW)
    decided = rig.clock.now
    rig.clock.sleep(0.01)
    rig.io.all_safe(other)
    rig.io.set(script, "dut_power", "on", decided_at=decided)
    assert rig.board.outputs["dut_power"] == "on"


def test_a_program_without_a_process_number_has_only_one_connection(rig):
    a, b = rig.session("A", pid=0), rig.session("A", pid=0)
    rig.io.set(a, "dut_power", "on")
    rig.io.all_safe(b)
    with pytest.raises(SafeStateLatched, match="Safe State of A"):
        rig.io.set(a, "dut_power", "on")


def test_nor_is_it_known_whether_another_one_is_the_same_program(rig):
    a, b = rig.session("A", pid=0), rig.session("B", pid=0)
    decided = rig.clock.now
    rig.clock.sleep(0.01)
    rig.io.all_safe(b)
    rig.io.set(a, "dut_power", "on", decided_at=decided)
    assert rig.board.outputs["dut_power"] == "on"


def test_it_does_not_wait_for_a_slow_change(threaded):
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 3000
    io, board = threaded(outputs=outputs)
    changes, other = io.open_session(**WINDOW), io.open_session(**WINDOW)
    io.set(changes, "dut_power", "on")
    begun, out = threading.Event(), []
    board.before = lambda _n, line: begun.set() if line == "FAN 40" else None

    def slowly() -> None:
        try:
            io.set(changes, "fan", 40)
        except DsoError as exc:
            out.append(exc)
    t = threading.Thread(target=slowly)
    t.start()
    assert begun.wait(2)
    time.sleep(0.1)
    at = time.perf_counter()
    done = threading.Thread(target=io.all_safe, args=(other,))
    done.start()
    while board.outputs["dut_power"] == "on":
        assert time.perf_counter() - at < 1.0, "it waits for the fan"
        time.sleep(0.005)
    t.join(5)
    assert out and "cut short" in str(out[0])                   # (and that one hears of it)
    done.join(10)
    assert not io.away() and not io.view().latched and board.outputs == {"dut_power": "off", "fan": 100.0}
