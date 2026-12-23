"""What the person is told and asked before anything is connected or switched, not after: what may be connected, how to
switch off by hand once MetriDeck cannot, and that CH3 cannot be limited (fourteenth review, R6 and R11)."""
from __future__ import annotations

import pytest

from .helpers import only_the_first, run, switched_on, writes

SPD, SDL, OWON = "siglent-spd3303x", "siglent-sdl1020x", "owon-spe6103"


def _told(b) -> list[str]:
    """Everything the person is told or asked, with what had been sent to the instrument by then."""
    told = []
    ask, do, number = b.person.ask, b.person.do, b.person.number
    b.person.ask = lambda text, sim=None: (told.append((text, writes(b))), ask(text, sim))[1]
    b.person.do = lambda text, sim=None: (told.append((text, writes(b))), do(text, sim))[1]
    b.person.number = lambda text, sim=None: (told.append((text, writes(b))), number(text, sim))[1]
    return told


# ---- before anything is sent --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("model,part", [(SPD, "set to VOLTS"), (SPD, "OFF key"), (SPD, "no other program"), (SDL, "+ to +"), (SDL, "limit of 0.1 A"), (SDL, "source OFF now"),
                                        (SDL, "OFF key")])
@pytest.mark.parametrize("answer", [False, None])
def test_each_of_these_needs_a_yes_before_anything_is_sent(tool, bench, model, part, answer):
    b = bench(model, says={part: answer})
    assert tool.run(b, ["on_off"]) == 1
    assert b.person.asked and not b.sim.trace


def test_whether_a_source_is_there_has_to_be_known(tool, bench):
    b = bench(SDL, says={"Is a source connected": None})
    assert tool.run(b, ["first_on"]) == 1 and not b.sim.trace


def test_the_source_goes_on_only_when_the_load_is_seen_off_and_off_again_in_the_end(tool, bench):
    b = bench(SDL)
    told = _told(b)
    code, _results = run(tool, b, "first_on")
    [(_, before)] = [t for t in told if "Switch the source ON now" in t[0]]
    assert code == 0 and before and not [w for w in before if w.endswith("STATe 1")]
    texts = [t for t, _ in told]
    assert [k for k, t in enumerate(texts) if "source OFF" in t][-1] > [k for k, t in enumerate(texts) if "is input OFF" in t][-1]


def test_what_a_load_needs_is_said(tool, bench, capsys):
    """Its locked keys, and its source, which is the other way to switch off. It has no multimeter."""
    b = bench(SDL)
    told = _told(b)
    run(tool, b, "service_killed")
    [hand] = [t for t, _ in told if "only you can switch" in t]
    assert "Shift" in hand and "Display" in hand and "source" in hand
    assert not [t for t, _ in told if "multimeter" in t] and "multimeter" not in capsys.readouterr().out


def test_the_person_is_not_asked_the_same_thing_all_the_time(tool, bench):
    """Else the answer comes before the look. After an OFF of its own nobody is asked again: the first ON and OFF have shown
    that such an OFF is reported as it is."""
    b = bench()
    told = _told(b)
    code, _results = run(tool, b, "on_off", "live_change", "preserved", "left_on")
    texts = [t for t, _ in told]
    first = max(k for k, t in enumerate(texts) if "in V?" in t)
    assert code == 0 and [t.split("is ")[-1] for t in texts[first + 1:]] == ["CH1 OFF?", *(f"CH{n} OFF now?" for n in (1, 2, 3))]


# ---- before MetriDeck cannot switch it off --------------------------------------------------------------------------------
@pytest.mark.parametrize("step", ["service_killed", "cable"])
@pytest.mark.parametrize("answer", [False, None])
def test_an_output_is_not_cut_off_without_a_hand_at_the_instrument(tool, bench, step, answer):
    b = bench(says={"only you can switch": answer})
    code, results = run(tool, b, step)
    assert code == 1 and "stopped" in results[step] and b.sim.on_history("CH1") == [True, False], "only the first ON"


@pytest.mark.parametrize("model,at,yes,no", [(SPD, "192.0.2.7", "network cable", "USB"), (OWON, "COM7", "COM7", "network")])
def test_the_right_cable_is_named(tool, bench, model, at, yes, no):
    b = bench(model)
    b.at = at
    told = _told(b)
    code, _results = run(tool, b, "cable")
    texts = [t for t, _ in told if "cable" in t and ("Pull" in t or "Plug" in t)]
    assert code == 0 and len(texts) == 2 and all(yes in t and no not in t for t in texts), texts


def test_nobody_is_told_to_power_it_off_and_on(tool, bench):
    """Some supplies switch their output on by themselves when they start."""
    b = bench()
    told = _told(b)
    b.person.sim.plug_real, b.person.sim.plug = b.person.sim.plug, lambda there: there or b.person.sim.plug_real(False)
    wait = b.wait_for
    b.wait_for = lambda what, timeout, every=0.05: wait(what, 1 if b.now.get("step") == "cable" else timeout, every)
    code, results = run(tool, b, "cable")
    said = " ".join([results["cable"].get("stopped", ""), *(t for t, _ in told)])
    assert code == 1 and "mains" in said and "power" not in said and "off and on" not in said


# ---- CH3 ------------------------------------------------------------------------------------------------------------------
def test_ch3_is_no_part_of_a_whole_run(tool, bench):
    b = bench()
    assert "silent_output" not in tool.planned(b, [])
    assert tool.planned(b, ["silent_output"])[-1] == "silent_output"


@pytest.mark.parametrize("part", ["is nothing connected to CH3 but", "sockets for volts"])
@pytest.mark.parametrize("answer", [False, None])
def test_ch3_needs_a_yes_to_each_question(tool, bench, part, answer):
    """It gives up to 3.2 A, which nothing limits: through a meter in a socket for amperes, too."""
    first = 1 if part == "sockets for volts" else 0         # (that is also asked before everything else)
    b = bench(says={part: only_the_first(first, answer)})
    code, results = run(tool, b, "silent_output")
    assert code == 1 and "stopped" in results["silent_output"] and "CH3" not in switched_on(b)


def test_ch3_is_seen_off_and_nothing_else_is_on(tool, bench):
    b = bench()
    told = _told(b)
    code, _results = run(tool, b, "silent_output")
    assert code == 0 and switched_on(b) == {"CH1", "CH3"} and not b.sim.is_on("CH3")
    texts = [t for t, _ in told]
    [leads], [warned] = ([k for k, t in enumerate(texts) if part in t] for part in ("leads off CH1", "3.2 A"))
    assert leads < warned
