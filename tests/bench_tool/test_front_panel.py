"""The step in which a person presses ON at the front panel right after an OFF."""
from __future__ import annotations

import threading
import time

import pytest

from .helpers import bad, run


def _pressed_later(b, late, ignored=0):
    """The second press (the one right after an OFF) comes `late`, or never. Returns when each press came."""
    real, asked, at = b.sim.press, [], []

    def press(ch, on):
        at.append(time.perf_counter())
        real(ch, on)

    def pressed(ch, on):
        asked.append(ch)
        if len(asked) < 2:
            return press(ch, on)
        if ignored:
            b.sim.ignore("OUTPut CH1,OFF", ignored)
        if late is not None:
            threading.Timer(late, press, (ch, on)).start()
        return None
    b.sim.press = pressed
    return at


@pytest.mark.parametrize("ignored,late,said", [(0, 0.0, True), (4, 0.0, False), (0, 4.0, None), (0, 5.2, None), (0, None, None)])
def test_a_press_right_after_an_off(tool, bench, ignored, late, said):
    """Z14, S5: seen on in time, it has to go off again; seen on late, or not at all, nothing is shown of that. Nor is the
    test's own OFF taken for the automatic one then."""
    b = bench()
    pressed = _pressed_later(b, late, ignored)
    code, results = run(tool, b, "front_panel")
    [check] = [c for c in results["front_panel"]["checks"] if c["what"].startswith("a press")]
    assert check["ok"] is said and code == (0 if said else 1), check
    if late:
        off = next(e["at"] for e in b.wire() if e.get("cmd") == b.off_command and e["at"] > pressed[-1])
        assert off - pressed[-1] > 2.5 and "stopped" not in results["front_panel"]


def test_one_that_never_says_on_is_switched_off_before_that_is_asked(tool, bench):
    b = bench()
    was_on = []
    b.person.says["Did CH1 come ON"] = lambda: was_on.append(b.sim.is_on("CH1")) or True
    real = b.sim._interpret

    def interpret(cmd):
        got = real(cmd)
        if cmd == b.state_query and b.now.get("step") == "front_panel":
            got = f"0x{int(got, 16) & ~0b11_0000:04X}"
        return got
    b.sim._interpret = interpret
    b.wait_for = lambda what, timeout, every=0.05, wait=b.wait_for: wait(what, min(timeout, 10), every)
    code, results = run(tool, b, "front_panel")
    assert code == 1 and "does not report" in results["front_panel"]["stopped"] and was_on == [False]


def test_an_off_that_was_only_reported_does_not_pass(tool, bench):
    """R8: it ignores the automatic OFF and says that it is off. The tool's own OFF after that works, so in the end it is
    off all the same: what the person saw before that counts."""
    b = bench()
    _pressed_later(b, 0.0, ignored=1)
    real = b.sim._interpret

    def interpret(cmd):
        got = real(cmd)
        if cmd == b.state_query and any(e.kind == "ignored" for e in b.sim.trace):
            got = f"0x{int(got, 16) & ~0b11_0000:04X}"
        return got
    b.sim._interpret = interpret
    code, results = run(tool, b, "front_panel")
    assert code == 1 and [w for w in bad(results["front_panel"]) if "the person saw" in w]
    assert "stopped" in results["front_panel"], "nothing it reports can be relied on after that"
    assert not b.sim.is_on("CH1")


@pytest.mark.parametrize("late", [0.0, 4.0])
def test_nor_what_nobody_saw(tool, bench, late):
    b = bench(says={"did it go off again by itself": None})
    _pressed_later(b, late)
    code, results = run(tool, b, "front_panel")
    assert code == 1 and [c["ok"] for c in results["front_panel"]["checks"] if "the person saw" in c["what"]] == [None]


def test_it_is_switched_off_before_that_is_asked(tool, bench):
    """A press well after the OFF is left on; nobody has to answer something while it is."""
    b = bench()
    was_on = []
    b.person.says["did it go off again by itself"] = lambda: was_on.append(b.sim.is_on("CH1"))
    _pressed_later(b, 4.0)
    run(tool, b, "front_panel")
    assert was_on == [False] and b.sim.on_history("CH1")[-2:] == [True, False]
