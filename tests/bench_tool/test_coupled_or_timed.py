"""Outputs that are coupled, or that a timer runs, may come on at something else than what was set: in series a supply puts
out twice the voltage, and a timer goes on where it stopped as soon as its output is on again. So nothing is switched on
unless the supply itself says "independent, no timer", and the person says so too (fourteenth review, R2)."""
from __future__ import annotations

import pytest

from .helpers import bad, only_the_first, run, switched_on

INDEPENDENT, PARALLEL, SERIES = 0b0100, 0b1000, 0b1100         # (its status word, bits 2 and 3)


@pytest.mark.parametrize("coupling", [SERIES, PARALLEL, 0])
def test_a_yes_does_not_outweigh_what_the_supply_says(tool, bench, coupling):
    b = bench(says={"INDEPENDENT": True})
    b.person.sim.coupling = coupling
    code, results = run(tool, b, "first_on")
    assert code == 1 and "independent" in results["off_first"]["stopped"] and not switched_on(b)


@pytest.mark.parametrize("timer", [0b0100_0000, 0b1000_0000])
def test_nothing_goes_on_with_a_timer_on(tool, bench, timer):
    b = bench(says={"INDEPENDENT": True})
    b.person.sim.timers = timer
    code, results = run(tool, b, "first_on")
    assert code == 1 and "timer" in results["off_first"]["stopped"] and not switched_on(b)


def test_it_stops_if_the_mode_changes_later(tool, bench):
    b = bench()
    b.person.note = lambda: b.now["step"] == "first_on" and setattr(b.person.sim, "coupling", SERIES) or ""
    code, results = run(tool, b, "killed")
    assert code == 1 and "independent" in results["killed"]["stopped"]
    assert b.sim.on_history("CH1") == [True, False], "only the first ON"


def test_also_if_it_does_in_the_middle_of_a_step(tool, bench, monkeypatch):
    b = bench()
    real, ons = b.it.switch, []

    def switch(c, on, seen=None, **kw):
        ons.append(on)
        if ons == [True, False, True, False]:       # (the first ON, and one of this step)
            b.person.sim.timers = 0b0100_0000
        return real(c, on, seen, **kw)
    monkeypatch.setattr(b.it, "switch", switch)
    code, results = run(tool, b, "on_off")
    assert code == 1 and "timer" in results["on_off"]["stopped"]
    assert b.sim.on_history("CH1") == [True, False, True, False]


def test_and_while_the_cable_was_out(tool, bench):
    b = bench()
    plug = b.person.sim.plug

    def plugged(there):
        if there:
            b.person.sim.coupling = SERIES
        plug(there)
    b.person.sim.plug = plugged
    code, results = run(tool, b, "cable")
    assert code == 1 and "independent" in results["cable"]["stopped"]
    assert b.sim.on_history("CH1") == [True, False, True, False], "not once more after the cable is back"


def test_the_person_is_asked_again_as_well(tool, bench):
    b = bench(says={"INDEPENDENT": only_the_first(1, None)})
    code, results = run(tool, b, "cable")
    assert code == 1 and "independent" in results["cable"]["stopped"]
    assert b.sim.on_history("CH1") == [True, False, True, False]


def test_the_report_in_each_mode_has_to_be_that_mode(tool, bench):
    b = bench()
    code, results = run(tool, b, "tracking")
    assert code == 0, bad(results["tracking"])
    assert not switched_on(b)


@pytest.mark.parametrize("stuck", [INDEPENDENT, PARALLEL])
def test_one_that_always_says_the_same_does_not_pass(tool, bench, stuck):
    """Else a supply that never says "series" would seem to have been checked for it."""
    b = bench(says={"in series mode": True, "in parallel mode": True})      # (the person sets it, and it does not say so)
    changed = []
    b.person.sim.couple = changed.append
    real = b.sim._interpret

    def interpret(cmd):
        got = real(cmd)
        if cmd == b.state_query and changed:
            got = f"0x{int(got, 16) & ~0b1100 | stuck:04X}"
        return got
    b.sim._interpret = interpret
    code, results = run(tool, b, "tracking")
    assert code == 1 and "stopped" in results["tracking"]
    assert bad(results["tracking"]) == ["it says so itself in series mode"], "at the first one that does not agree"
