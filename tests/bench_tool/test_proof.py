"""What counts as proof in the steps of the bench test, and what does not."""
from __future__ import annotations

import pytest

from .helpers import bad, only_the_first, run, switched_on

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
    assert code == 1 and [c["ok"] for c in results["tracking"]["checks"] if "series" in c["what"]] == [None]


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


@pytest.mark.parametrize("order", ["off last", "mode before off", "on before the level"])
def test_a_change_of_mode_has_to_come_between_an_off_and_an_on(tool, bench, monkeypatch, order):
    b = bench(SDL)
    real = b.wire

    def wire(mark=0):
        got = real(mark)
        mode = [e for e in got if e["kind"] == "write" and "FUNCtion RES" in e.get("cmd", "")]
        if b.now.get("step") != "live_change" or not mode:
            return got
        if order == "off last":
            got.sort(key=lambda e: e.get("cmd") == b.off_command)
        elif order == "mode before off":
            got.remove(mode[0])
            got.insert(0, mode[0])
        else:
            level = next(e for e in got if e["kind"] == "write" and ":RESistance:LEVel" in e["cmd"])
            got.remove(level)
            got.append(level)
        return got
    monkeypatch.setattr(b, "wire", wire)
    code, results = run(tool, b, "live_change")
    assert code == 1 and [w for w in bad(results["live_change"]) if "change of mode" in w]


def test_and_so_it_does(tool, bench):
    """Also with the level that is there already, which is not written then."""
    b = bench(SDL)
    b.sim.levels["CR"] = 120.0
    code, results = run(tool, b, "live_change")
    assert code == 0, bad(results["live_change"])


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


def test_nor_may_a_step_that_switches_nothing_on(tool, bench, monkeypatch):
    b = bench()
    real = tool.STEPS["settings"].fn

    def stray(b):
        real(b)
        with b.client() as c:
            b.on(c, b.hi)
            b.off(c)
    monkeypatch.setitem(tool.STEPS, "settings", tool.STEPS["settings"]._replace(fn=stray))
    code, results = run(tool, b, "settings", "first_on")
    assert code == 1 and "CH1" in results["settings"]["stopped"] and "first_on" not in results
