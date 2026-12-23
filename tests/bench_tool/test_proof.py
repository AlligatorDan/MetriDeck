"""What counts as proof in the steps of the bench test, and what does not."""
from __future__ import annotations

import pytest

from .helpers import bad, only_the_first, run, switched_on, writes

SDL = "siglent-sdl1020x"


def test_other_bits_of_the_status_word_are_not_the_output(tool, bench):
    """The supply says in it, too, whether it is limiting its current: that changes while its output settles."""
    b = bench()
    real, asked = b.sim._interpret, []

    def interpret(cmd):
        got = real(cmd)
        if cmd == "SYSTem:STATus?":
            asked.append(cmd)
            got = f"0x{int(got, 16) | len(asked) % 2:04X}"
        return got
    b.sim._interpret = interpret
    code, results = run(tool, b, "on_off")
    assert code == 0, bad(results["on_off"])


def test_a_mode_that_was_skipped_is_not_checked(tool, bench):
    b = bench(says={"in series mode": None})
    code, results = run(tool, b, "tracking")
    assert code == 1 and [c["ok"] for c in results["tracking"]["checks"] if "says so itself in series" in c["what"]] == [None]


def test_nothing_goes_on_until_the_supply_is_independent_again(tool, bench):
    b = bench(says={"INDEPENDENT": only_the_first(1, None)})
    code, results = run(tool, b, "tracking", "left_on")
    assert code == 1 and "stopped" in results["tracking"] and not switched_on(b)


# ---- fourteenth review, R7 and R9 ----------------------------------------------------------------------------------------
def test_an_on_that_fails_for_another_reason_is_not_refused_by_the_safe_state(tool, bench, monkeypatch):
    from metrideck.errors import DsoError

    b = bench()
    real, failed = b.it.switch, []

    def switch(c, on, seen=None, **kw):
        if on and b.now["step"] == "safe_state" and not kw and b.sim.on_history("CH1").count(False) == 2 and not failed:
            failed.append(True)
            raise DsoError("the instrument is disconnected")
        return real(c, on, seen, **kw)
    monkeypatch.setattr(b.it, "switch", switch)
    code, results = run(tool, b, "safe_state")
    assert failed and code == 1 and "ON is refused until it is rearmed" in bad(results["safe_state"])


OFF, ON, MODE, LEVEL = (("write", c) for c in (":SOURce:INPut:STATe 0", ":SOURce:INPut:STATe 1", ":SOURce:FUNCtion RESistance",
                                               ":SOURce:RESistance:LEVel:IMMediate 120.0000"))
IS_OFF, IS_ON = ("query", ":SOURce:INPut:STATe?", "0"), ("query", ":SOURce:INPut:STATe?", "1")


@pytest.mark.parametrize("wire,ok", [
    ([OFF, IS_OFF, IS_OFF, MODE, LEVEL, ON, IS_ON], True),
    ([OFF, IS_ON, IS_OFF, IS_OFF, MODE, ON, IS_ON], True),              # (its first report was late, its level right already)
    ([MODE, LEVEL, ON, IS_ON, OFF, IS_OFF], False),
    ([MODE, OFF, IS_OFF, LEVEL, ON, IS_ON], False),
    ([OFF, IS_OFF, MODE, ON, LEVEL, IS_ON], False),
    ([OFF, MODE, LEVEL, IS_OFF, ON, IS_ON], False),
    ([OFF, IS_OFF, IS_OFF, IS_ON, MODE, LEVEL, ON, IS_ON], False),      # on again before the mode
    ([OFF, IS_OFF, IS_OFF, MODE, IS_ON, LEVEL, ON, IS_ON], False),      # or before its level
    ([OFF, IS_OFF, MODE, (*ON, "lost"), LEVEL, ON, IS_ON], False),      # that ON may have arrived
    ([(*OFF, "lost"), IS_OFF, MODE, LEVEL, ON, IS_ON], False),
    ([OFF, IS_OFF, MODE, LEVEL, ON, IS_OFF], False)])
def test_a_change_of_mode_has_to_come_between_an_off_and_an_on(bench, wire, ok):
    """R7, S7."""
    b = bench(SDL)
    b.wire = lambda _mark=0: [{"at": k, "kind": kind, "cmd": cmd, **({} if not more else {"reply": more[0]} if kind == "query"
                                                                     else {"error": more[0]})}
                              for k, (kind, cmd, *more) in enumerate(wire)]
    assert b.went_through_off(0) is ok
    assert len(b.sent(b.off_command, 0)) == wire.count(OFF), "one that was lost has not gone out"
    assert len(b.sent(b.on_command, 0, tried=True)) == sum(w[:2] == ON for w in wire), "but may have arrived"


def test_and_so_it_does(tool, bench):
    """Also with the level that is there already, which is not written then."""
    b = bench(SDL)
    b.sim.levels["CR"] = 120.0
    code, results = run(tool, b, "live_change")
    assert code == 0, bad(results["live_change"])


def test_nor_does_a_load_draw_more_than_was_chosen_in_another_mode(tool, bench):
    """S6: from a source of 3.3 V."""
    b = bench(SDL, amps=0.01)
    code, _results = run(tool, b, "live_change")
    [ohms] = [float(w.split()[1]) for w in writes(b) if "RESistance:LEVel" in w]
    assert code == 0 and 3.3 / ohms <= 0.01


def test_what_one_step_may_switch_on_another_may_not(tool, bench, monkeypatch):
    """CH3 is switched on in the wrong step; that a later one may do that does not make it right."""
    b = bench()
    real = tool.STEPS["on_off"].fn

    def stray(b):
        with b.client() as c:
            c.apply("CH3", on=True)
            c.apply("CH3", on=False)
            c.acknowledge_off("CH3")
        real(b)
    monkeypatch.setitem(tool.STEPS, "on_off", tool.STEPS["on_off"]._replace(fn=stray))
    code, results = run(tool, b, "on_off", "silent_output")
    assert code == 1 and "CH3" in results["on_off"]["stopped"] and "silent_output" not in results


def test_an_on_that_failed_may_have_arrived(tool, bench):
    """S7."""
    b = bench()
    b.now = {"checks": []}
    b.wire = lambda _mark=0: [{"at": 1, "kind": "write", "cmd": "OUTPut CH2,ON", "error": "timed out"}]
    with pytest.raises(tool.Stop, match="CH2"):
        b.must_only_have_switched_on({"CH1"}, 0)


@pytest.mark.parametrize("name", ["settings", "look"])
def test_nor_may_a_step_that_switches_nothing_on(tool, bench, monkeypatch, name):
    b = bench()
    real = tool.STEPS[name].fn

    def stray(b):
        real(b)
        with b.client() as c:
            b.on(c, b.hi)
            b.off(c)
    monkeypatch.setitem(tool.STEPS, name, tool.STEPS[name]._replace(fn=stray))
    code, results = run(tool, b, "off_first", name, "first_on")
    assert code == 1 and "CH1" in results[name]["stopped"] and "first_on" not in results
