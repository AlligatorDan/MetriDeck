"""The bench test takes only a clear yes for a person's word that an output is off, and its end is a result."""
from __future__ import annotations

import pytest

from .helpers import bad, only_the_first, run, switched_on, writes


# ---- only a clear yes (Z1) --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [False, None])
def test_no_clear_yes_is_no_confirmation(tool, bench, words, answer):
    b = bench(says={"is CH3 OFF": answer})
    b.sim.press("CH3", True)
    b.sim.ignore("OUTPut CH3,OFF", 100)
    code, results = run(tool, b, "off_first", "left_on")
    assert code == 1 and "stopped" in results["off_first"] and "left_on" not in results
    assert not switched_on(b) and words == []


def test_nor_after_a_safe_state(tool, bench, words):
    """No rearm on a "can't tell"."""
    b = bench(says={"is CH3 OFF": only_the_first(1, None)})
    code, results = run(tool, b, "safe_state")
    assert code == 1 and "stopped" in results["safe_state"]
    assert b.sim.on_history("CH1").count(True) == 2, "the first ON, and the step's own: none after the Safe State"
    assert words == ["CH3"], "that of the start"


def test_nor_after_a_step_that_went_wrong(tool, bench, words, monkeypatch):
    b = bench(says={"is CH3 OFF": only_the_first(1, None)})

    def wrong(_b):
        raise RuntimeError("something else")
    monkeypatch.setitem(tool.STEPS, "live_change", tool.STEPS["live_change"]._replace(fn=wrong))
    code, results = run(tool, b, "live_change", "left_on")
    assert code == 1 and "stopped" in results["live_change"] and "left_on" not in results
    assert words == ["CH3"]


def test_a_step_that_went_wrong_does_not_end_the_run_if_all_is_off(tool, bench, monkeypatch):
    b = bench()

    def wrong(b):
        b.it.on(b.client("lost"), b.hi)
        raise RuntimeError("something else")
    monkeypatch.setitem(tool.STEPS, "live_change", tool.STEPS["live_change"]._replace(fn=wrong))
    code, results = run(tool, b, "live_change", "left_on")
    assert code == 1 and bad(results["live_change"]) == ["the step ran to its end"] and not bad(results["left_on"])


@pytest.mark.parametrize("needed", ["off_first", "first_on"])
def test_but_it_does_if_that_was_what_the_others_need(tool, bench, monkeypatch, needed):
    b = bench()

    def wrong(_b):
        raise RuntimeError("something else")
    monkeypatch.setitem(tool.STEPS, needed, tool.STEPS[needed]._replace(fn=wrong))
    code, results = run(tool, b, "left_on")
    assert code == 1 and "stopped" in results[needed] and "left_on" not in results and not switched_on(b)


def test_an_output_that_reads_on_is_not_off_whatever_the_person_says(tool, bench, words, monkeypatch):
    b = bench(says={"OFF?": True})

    def wrong(b):
        b.sim.press("CH2", True)
        b.sim.ignore("OUTPut CH2,OFF", 100)
        raise RuntimeError("something else")
    monkeypatch.setitem(tool.STEPS, "live_change", tool.STEPS["live_change"]._replace(fn=wrong))
    code, results = run(tool, b, "live_change", "left_on")
    assert code == 1 and "CH2 may still be ON" in results["live_change"]["stopped"] and "left_on" not in results
    assert words == ["CH3"], "that of the start: no rearm"


def test_the_silent_output_stays_owed_without_a_yes(tool, bench, words):
    b = bench(says={"is CH3 OFF": only_the_first(1, None)})
    code, results = run(tool, b, "silent_output")
    assert code == 1 and "stopped" in results["silent_output"] and words == ["CH3"]


def test_the_silent_output_is_not_switched_on_with_something_on_it(tool, bench):
    b = bench(says={"taken off": None})
    code, _results = run(tool, b, "silent_output")
    assert code == 1 and "CH3" not in switched_on(b)


def test_it_stops_and_switches_off_when_the_person_sees_it_on(tool, bench):
    b = bench(says={"is CH1 OFF": only_the_first(2, False)})
    code, results = run(tool, b, "killed", "left_on")
    assert code == 1 and "left_on" not in results and "ON where it has to be off" in results["killed"]["stopped"]
    assert writes(b)[-1] == "OUTPut CH3,OFF"     # Safe State


def test_it_stops_if_an_on_is_not_seen(tool, bench):
    """What the instrument reports is no proof for the rest of the test then."""
    b = bench(says={"is CH1 ON": None})
    measured = []
    b.person.number = lambda text, sim=None: measured.append(text)
    code, results = run(tool, b, "killed")
    assert code == 1 and "stopped" in results["first_on"] and "killed" not in results
    assert not measured, "it goes off at once"


# ---- how it ends (Z5) -------------------------------------------------------------------------------------------------
def test_ctrl_c_ends_with_everything_off(tool, bench):
    b = bench(says={"is CH1 ON": KeyboardInterrupt()})
    code, results = run(tool, b, "killed")
    assert code == 1 and b.sim.on_history("CH1") == [True, False] and not bad(results["the_end"])


def test_an_output_that_is_still_on_in_the_end_is_a_failure(tool, bench):
    b = bench()

    def note():
        if b.now["step"] == "left_on":
            b.sim.press("CH3", True)
            b.sim.ignore("OUTPut CH3,OFF", 100)
        return ""
    b.person.note = note
    code, results = run(tool, b, "left_on")
    assert code == 1 and not bad(results["left_on"])
    assert bad(results["the_end"]) == ["the person sees that everything is off"]


@pytest.mark.parametrize("answer", [None, KeyboardInterrupt(), EOFError()])
def test_so_is_an_end_nobody_confirms(tool, bench, answer):
    b = bench(says={"is everything OFF": answer})
    code, results = run(tool, b, "settings")
    assert code == 1 and bad(results["the_end"]) == ["the person sees that everything is off"]


def test_and_a_last_safe_state_that_did_not_go_through(tool, bench):
    b = bench()
    b.person.note = lambda: b.now["step"] == "settings" and b.person.sim.plug(False) or ""
    code, results = run(tool, b, "settings")
    assert code == 1 and [w for w in bad(results["the_end"]) if w.startswith("CH1")]


def test_nor_one_that_could_not_even_be_asked_for(tool, bench, monkeypatch):
    b = bench()

    def note():
        if b.now["step"] == "settings":
            b.kill_service()
            monkeypatch.setattr(b, "start", lambda: (_ for _ in ()).throw(tool.Stop("the service did not start")))
        return ""
    b.person.note = note
    code, results = run(tool, b, "settings")
    assert code == 1 and "a last Safe State went through" in bad(results["the_end"])
