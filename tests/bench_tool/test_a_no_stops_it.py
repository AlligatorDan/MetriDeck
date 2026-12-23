"""What a person has to agree with before anything goes on: a "no", a "can't tell" or no reading ends the test
(fourteenth review, R1 and R3)."""
from __future__ import annotations

import json

import pytest

from .helpers import bad, run, switched_on

SDL, OWON = "siglent-sdl1020x", "owon-spe6103"


@pytest.mark.parametrize("answer", [False, None])
@pytest.mark.parametrize("question,at", [("same settings and states", "look"), ("display show", "settings")])
@pytest.mark.parametrize("model", ["siglent-spd3303x", SDL])
def test_a_display_that_does_not_agree(tool, bench, model, question, at, answer):
    b = bench(model, says={question: answer})
    code, results = run(tool, b, at, "first_on")
    assert code == 1 and "stopped" in results[at] and "first_on" not in results and not switched_on(b)


@pytest.mark.parametrize("model,all_of_it", [("siglent-spd3303x", "3.3 V and 0.1 A"), (SDL, "0.05 A in CC")])
def test_the_question_names_all_it_would_come_on_with(tool, bench, model, all_of_it):
    b = bench(model, says={"display show": True})
    run(tool, b, "settings")
    assert [t for t in b.person.asked if all_of_it in t]


def test_that_it_is_still_off_after_its_settings_is_a_question_of_its_own(tool, bench):
    b = bench(says={"is CH1 OFF": iter([True, None]).__next__})
    code, results = run(tool, b, "settings", "first_on")
    assert code == 1 and "stopped" in results["settings"] and not switched_on(b)


@pytest.mark.parametrize("step", ["killed", "service_killed"])
def test_an_on_that_is_not_seen_later(tool, bench, step):
    b = bench(says={"is CH1 ON": lambda: b.now["step"] != step})
    code, results = run(tool, b, step, "left_on")
    assert code == 1 and "stopped" in results[step] and "left_on" not in results and not b.sim.is_on("CH1")


@pytest.mark.parametrize("reading", [None, float("nan"), float("inf"), 3.0, 3.6])
def test_no_reading_or_another_one_at_the_first_on(tool, bench, reading):
    b = bench()
    b.person.number = lambda text, sim=None: reading
    code, results = run(tool, b, "live_change")
    assert code == 1 and "stopped" in results["first_on"] and "live_change" not in results


@pytest.mark.parametrize("typed,got", [("nan", None), ("inf", None), ("3,31", 3.31), ("", None)])
def test_what_counts_as_a_number(tool, monkeypatch, typed, got):
    answers = iter([typed, ""])
    monkeypatch.setattr("builtins.input", lambda _text="": next(answers))
    assert tool.Person(None).number("?") == got


@pytest.mark.parametrize("reading,ok", [(0.05, True), (0.052, True), (0.04, False), (0.0, False), (None, False)])
def test_a_load_with_a_source_has_to_draw_what_was_set(tool, bench, reading, ok):
    b = bench(SDL)
    b.person.number = lambda text, sim=None: reading
    code, results = run(tool, b, "left_on")
    assert code == (0 if ok else 1) and ("left_on" in results) is ok
    if reading == 0.0:
        assert "Von" in results["first_on"]["stopped"]


def test_without_a_source_it_is_said_that_the_current_was_not_checked(tool, bench, capsys):
    b = bench(SDL, says={"Is a source connected": False})
    b.person.number = lambda text, sim=None: pytest.fail("there is nothing to read")
    code, _results = run(tool, b, "first_on")
    assert code == 0 and "Not tested: the current" in capsys.readouterr().out


def test_after_something_unexpected_the_person_decides_whether_it_goes_on(tool, bench, monkeypatch):
    def odd(b):
        b.check("something", False)
    for answer, goes_on in ((True, True), (None, False)):
        b = bench(says={"Go on": answer})
        monkeypatch.setitem(tool.STEPS, "live_change", tool.STEPS["live_change"]._replace(fn=odd))
        code, results = run(tool, b, "live_change", "left_on")
        assert code == 1 and ("left_on" in results) is goes_on


def test_what_the_rounding_of_an_instrument_may_be_is_said(tool, bench):
    b = bench(OWON)
    code, results = run(tool, b, "settings")
    assert code == 0, bad(results["settings"])
    assert "0.011 V" in json.dumps(results["settings"]["checks"]) or "0.033 V" in json.dumps(results["settings"]["checks"])
