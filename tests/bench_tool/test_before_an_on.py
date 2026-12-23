"""What has to be so before the bench test switches anything on, and only looking."""
from __future__ import annotations

import sys
import time

import pytest

from .helpers import after_each_step, bad, run, switched_on, writes

SDL = "siglent-sdl1020x"


# ---- only looking (Z11) -----------------------------------------------------------------------------------------------
def test_looking_sends_nothing_but_questions(tool, bench):
    b = bench()
    b.sim.press("CH1", True)
    code, results = run(tool, b, "look")
    assert code == 0 and list(results) == ["look"]
    assert not writes(b) and b.sim.is_on("CH1")


def test_nor_when_something_goes_wrong(tool, bench, monkeypatch):
    b = bench()
    b.sim.press("CH1", True)

    def unreadable(*_args, **_kw):
        raise PermissionError("the log is busy")
    monkeypatch.setattr(b, "wire", unreadable)
    code, results = run(tool, b, "look")
    assert code == 1 and "the step ran to its end" in bad(results["look"])
    assert not writes(b) and b.sim.is_on("CH1")


@pytest.mark.parametrize("name", ["", "a file"])
def test_a_folder_with_what_an_earlier_run_left_is_not_used_again(tool, monkeypatch, tmp_path, name):
    """Its service would start with the OFFs that one still owed, and send them."""
    (tmp_path / "service").mkdir()
    (tmp_path / "a file").touch()
    monkeypatch.setattr(sys, "argv", ["bench_outputs.py", "rehearse", "--only", "look", "--folder", str(tmp_path / name)])
    with pytest.raises(SystemExit) as exc:
        tool.main()
    assert exc.value.code == 2


# ---- nothing goes on before all of it is off (Z2) -----------------------------------------------------------------------
def test_what_was_on_before_is_not_switched_on_by_a_step(tool, bench):
    """A block puts back what was on before it, at its own settings: 5 V / 1 A here."""
    b = bench()
    b.sim.press("CH2", True)
    code, _results = run(tool, b, "preserved")
    assert code == 0 and switched_on(b) == {"CH1"} and not b.sim.is_on("CH2")


@pytest.mark.parametrize("does", [True, False])
def test_nor_does_it_after_a_step_that_switches(tool, bench, does):
    """And what that step sent is not held against it (S8)."""
    b = bench()
    found = b.found

    def stray(what, value):
        if does and b.now["step"] == "look" and what == "identity":
            with b.client("stray") as c:
                c.apply("CH1", on=False)
        found(what, value)
    b.found = stray
    code, results = run(tool, b, "off_first", "look")
    assert code == int(does) and bad(results["look"]) == ["nothing but questions went out"] * does


@pytest.mark.parametrize("model,step", [(SDL, "tracking"), ("owon-spe6103", "silent_output")])
def test_nothing_to_do_is_not_a_success(tool, bench, model, step):
    b = bench(model)
    assert tool.run(b, [step]) == 2 and not b.sim.trace


def test_a_load_is_not_run_through_its_modes_while_it_is_on(tool, bench):
    b = bench(SDL)
    b.sim.press("input", True)
    code, results = run(tool, b, "settings")
    assert code == 0 and b.sim.on_history("input") == [True, False] and "first_on" not in results


def test_it_stops_if_one_cannot_be_switched_off(tool, bench):
    b = bench()
    b.sim.press("CH2", True)
    b.sim.ignore("OUTPut CH2,OFF", 100)
    code, results = run(tool, b, "on_off")
    assert code == 1 and "stopped" in results["off_first"] and not switched_on(b)
    assert "in the end the person sees CH2 OFF" in bad(results["the_end"])


@pytest.mark.parametrize("answer", [False, None])
def test_it_stops_if_the_outputs_may_be_coupled(tool, bench, answer):
    """In series the output has twice the voltage."""
    b = bench(says={"INDEPENDENT": answer})
    code, results = run(tool, b, "on_off")
    assert code == 1 and "stopped" in results["off_first"] and not switched_on(b)


def test_an_output_somebody_switches_on_between_two_steps_stops_it(tool, bench):
    b = bench()

    def note():
        if b.now["step"] == "first_on":
            time.sleep(tool.HOLD_S + 0.5)       # (sooner, it is switched off again by itself)
            b.sim.press("CH2", True)
    after_each_step(b, note)
    code, results = run(tool, b, "left_on")
    assert code == 1 and "CH2" in results["left_on"]["stopped"] and b.sim.on_history("CH1") == [True, False]
