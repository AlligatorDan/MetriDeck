"""More than 5 V or 0.5 A is never switched on, whatever the instrument made of what it was asked for; and what is asked
for on the command line is what is done (fourteenth review, R10)."""
from __future__ import annotations

import sys

import pytest

from .helpers import run, switched_on, writes

SPD, SDL = "siglent-spd3303x", "siglent-sdl1020x"


@pytest.mark.parametrize("what,becomes", [("v_set", 5.005), ("i_set", 0.501)])
def test_a_setting_that_became_more_than_the_limit_is_not_switched_on(tool, bench, what, becomes):
    """Close enough for the check of the setting (the instrument rounds), and still over the limit."""
    b = bench(volts=5.0, amps=0.5)
    b.sim.outputs["CH1"].v_set = 4.0
    real = b.sim._interpret

    def interpret(cmd):
        got = real(cmd)
        if cmd.startswith("CH1:VOLTage " if what == "v_set" else "CH1:CURRent "):
            setattr(b.sim.outputs["CH1"], what, becomes)
        return got
    b.sim._interpret = interpret
    code, results = run(tool, b, "first_on")
    assert code == 1 and str(becomes) in results["first_on"]["stopped"] and not switched_on(b)


def test_at_the_limit_itself_it_is(tool, bench):
    b = bench(volts=5.0, amps=0.5)
    code, _results = run(tool, b, "first_on")
    assert code == 0 and switched_on(b) == {"CH1"}


@pytest.mark.parametrize("args,ok", [(["--amps", "0.02"], True), ([], True), (["--volts", "3"], False), (["--amps", "0.6"], False)])
def test_a_load_takes_its_current_from_the_command_line_and_no_voltage(tool, monkeypatch, tmp_path, args, ok):
    made = []
    monkeypatch.setattr(tool, "run", lambda b, only: made.append(b) or 0)
    monkeypatch.setattr(sys, "argv", ["bench_outputs.py", "rehearse", "--model", SDL, "--folder", str(tmp_path / "new"), *args])
    if not ok:
        with pytest.raises(SystemExit) as exc:
            tool.main()
        assert exc.value.code == 2 and not made
        return
    assert tool.main() == 0
    [b] = made
    b.person.sim.plug(False)
    assert b.hi == (0.02 if args else 0.05) and b.lo < b.hi


def test_nor_is_more_than_the_chosen_value_tried_while_it_is_off(tool, bench):
    b = bench(volts=1.0)
    code, _results = run(tool, b, "settings")
    sent = [float(w.split()[1]) for w in writes(b) if w.startswith("CH1:VOLTage")]
    assert code == 0 and sent and max(sent) <= 1.0


@pytest.mark.parametrize("model", ["hantek-dso2d15", "nothing-like-that"])
def test_it_is_for_supplies_and_loads(tool, monkeypatch, tmp_path, model):
    monkeypatch.setattr(sys, "argv", ["bench_outputs.py", "rehearse", "--model", model, "--folder", str(tmp_path / "new")])
    with pytest.raises(SystemExit) as exc:
        tool.main()
    assert exc.value.code == 2
