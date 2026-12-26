"""An output that is on, and that nobody is sure of any more, ends at its safe value: from here, or by the timer of its
firmware. And a board that works keeps what a program has switched on, however it answers.

(`test_any_board` looks for cases like these by itself; these are the ones that have been found.)"""
from __future__ import annotations

import contextlib
import random
from collections import Counter
from dataclasses import replace
from itertools import cycle

import pytest
import yaml

from metrideck.auxio.output import OutputState
from metrideck.auxio.profile import parse_io_profile
from metrideck.auxio.types import Module, Reading
from metrideck.errors import DsoError, ExchangeFailed, UncertainExecution, VerificationFailed

from .rig import KEEPALIVE, MODULE, TEXT, Rig, described, profile


def rig_of(data: dict) -> Rig:
    rig = Rig.__new__(Rig)
    rig.start(parse_io_profile(data, source="test"))
    return rig


def went_off(rig: Rig, name: str = "dut_power") -> float:
    return next(at for at, which, value in reversed(rig.board.history) if (which, value) == (name, "off"))


# ---- it ends -------------------------------------------------------------------------------------------------------
def test_a_module_that_was_busy_for_a_moment():
    """It refuses everything while it is made safe, and is well again: that is no reason to wait half a minute."""
    rig, busy = Rig(MODULE), True

    def before(_n: int, line: str) -> None:
        rig.board.refuses = {line: "6"} if busy else {}
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.before = before
    rig.pass_time(3.5)
    assert rig.board.outputs["dut_power"] == "on"
    busy, healthy_at = False, rig.clock.now
    rig.pass_time(2)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - healthy_at < 1.5
    assert rig.io.view().output("dut_power").state == "safe"


def test_an_output_that_nobody_looks_at(monkeypatch):
    """Whatever the reason: a reading that is too old for the view is too old for this rule, too. The board still gets its
    signs of life."""
    rig = Rig(TEXT)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    monkeypatch.setattr(rig.io, "_look_at_everything", lambda: True)
    begun = rig.clock.now
    rig.pass_time(15)
    assert rig.io.view().controller is None and rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 10


@pytest.mark.parametrize("value", [40, 100])                    # (100: its safe value)
@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
def test_the_others_are_looked_at_while_one_takes_its_time(text, value):
    """A slow valve is no reason not to know for half a minute how everything else is."""
    data = yaml.safe_load(text)
    data["outputs"]["fan"]["settle_ms"] = 30_000
    rig = rig_of(data)
    s, seen = rig.session(), []
    rig.io.set(s, "dut_power", "on")
    begun = rig.clock.now

    def before(_n: int, _line: str) -> None:
        if rig.clock.now > begun + 1:
            seen.append((rig.io.view().output("dut_power").state, rig.io.view().inputs[0].fault))
    rig.board.before = before
    rig.io.set(s, "fan", value)
    assert rig.clock.now - begun >= 30 and len(seen) > 30 and set(seen) == {("away", None)}
    rig.board.before = lambda _n, _line: rig.clock.now > begun + 32 and rig.board.change("dut_power", "off")
    with pytest.raises(UncertainExecution, match="control has ended"):
        rig.io.set(s, "fan", 60)
    assert "dut_power" in rig.io.view().note and rig.io.view().controller is None


def test_an_output_that_was_read_long_ago_and_is_set_now():
    """Nobody has needed the board meanwhile. The old reading says nothing against the new value."""
    rig = Rig(MODULE)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "dut_power", "off")
    rig.pass_time(100)
    out = rig.io._outs["dut_power"]
    out.reading = replace(out.reading, at=rig.clock.now - 1000)
    assert rig.io.set(s, "dut_power", "on").output.value == "on"
    rig.pass_time(1)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on"


@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
def test_an_output_that_could_not_be_read_before_it_was_set(text):
    """That is no doubt about its new value. It takes its time to get there, longer than `timeout_s`."""
    data = yaml.safe_load(text)
    data["outputs"]["dut_power"]["settle_ms"] = 7000
    rig = rig_of({**data, "poll_s": 30})
    s = rig.session()
    rig.pass_time(25)
    rig.io._outs["dut_power"].unread_since = rig.clock.now - 5
    assert rig.io.set(s, "dut_power", "on").output.value == "on" and rig.io.view().controller == s


def test_a_command_that_never_went_out_puts_nothing_off():
    """The board prints, but answers nothing: each command ends at the question whether it is still there. However often a program
    tries, that is no reason to go on not knowing how the output is."""
    rig = rig_of(described(TEXT, keepalive="any", timeout_s=6, stale_s=1, reads=[
        {"send": "K1?", "reply": "K1={dut_power}"}, {"reply": "FAN={fan} T={t_board} LID={lid}"}]))
    rig.board.prints_every = 0.25
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1)
    begun, rig.board.mute = rig.clock.now, True
    while rig.clock.now < begun + 30:
        with contextlib.suppress(DsoError):
            rig.io.set(s, "dut_power", "on")
        rig.pass_time(1)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 20


def test_a_command_that_nobody_confirms_puts_nothing_off_either():
    """The module takes each command, but cannot be read: whoever sends one again and again does not know more about it."""
    rig = Rig(MODULE)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1)
    begun = rig.clock.now

    def before(_n: int, line: str) -> None:
        rig.board.refuses = {line: "6"} if line.startswith("01 01") else {}
    rig.board.before = before
    while rig.clock.now < begun + 12:
        with contextlib.suppress(DsoError):
            rig.io.set(s, "dut_power", "on")
        rig.pass_time(0.5)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 6


def test_after_a_command_that_never_went_out_its_readings_still_count():
    """It takes 8 s to get anywhere, but it was told nothing."""
    data = described(TEXT, keepalive="any", timeout_s=10)
    data["outputs"]["fan"]["settle_ms"] = 8000
    rig = rig_of(data)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.pass_time(1)
    rig.board.silent = True
    while not rig.io.errors():                                  # (a question was not answered: is it still there?)
        rig.pass_time(0.05)
    with pytest.raises(ExchangeFailed, match="no longer answers"):
        rig.io.set(s, "fan", 60)
    assert "FAN 60" not in rig.board.received
    rig.board.silent = False
    rig.board.change("fan", 0.0)
    rig.pass_time(3)
    assert rig.io.view().controller is None and "fan" in rig.io.view().note


def rig_with_switches(count: int, **changes) -> tuple[Rig, list[str]]:
    """Each of them is set and read by itself."""
    names = [f"k{n}" for n in range(1, count + 1)]
    return Rig(TEXT, keepalive="any", inputs=None, actions=None, outputs={
        name: {"send": f"{name.upper()} {{value}}", "reply": "OK", "values": {"off": 0, "on": 1}, "safe": "off"} for name in names},
        reads=[{"send": f"{name.upper()}?", "reply": f"{name.upper()}={{{name}}}"} for name in names], **changes), names


def test_many_commands_one_after_the_other():
    """Nobody has time to look at the first output meanwhile, and what is known of it grows old: that is no reason to switch
    everything off."""
    rig, names = rig_with_switches(12, timeout_s=0.5, stale_s=0.1, poll_s=0.05, reply_timeout_ms=100, pacing_ms=60)
    s = rig.session()
    for name in names:
        rig.io.set(s, name, "on")
    rig.pass_time(3)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}


@pytest.mark.parametrize("keepalive", [KEEPALIVE, "any"])
def test_what_was_printed_before_the_silence_of_check_timer(keepalive, monkeypatch):
    """It is old afterwards, and that is no reason to end control, even if somebody looks at the board just then."""
    rig = Rig(TEXT, keepalive=keepalive, stale_s=1, reads=[
        {"reply": "K1={dut_power} FAN={fan}"}, {"send": "T?", "reply": "T={t_board} LID={lid}"}])
    rig.board.prints_every = 0.3
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(2)
    real = rig.io._listen
    monkeypatch.setattr(rig.io, "_listen", lambda seconds: (rig.io.view(), real(seconds))[1])
    assert rig.io.check_timer(s, 30)["dut_power"].value == "off"
    assert rig.io.view().controller == s and not rig.io.view().note


def test_answers_that_were_garbled_for_a_moment():
    rig = Rig(TEXT, timeout_s=5)
    s, noise = rig.session(), True

    def before(n: int, line: str) -> None:
        if noise and line == "K1 0":
            rig.board.faults[n] = "garbled_reply"
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.before, rig.board.stuck = before, {"dut_power": "on"}
    rig.board.change("fan", 50.0)
    rig.pass_time(3.5)
    noise, rig.board.stuck, healthy_at = False, {}, rig.clock.now
    rig.pass_time(2)
    assert went_off(rig) - healthy_at < 1.5


@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
def test_a_safe_state_does_not_start_the_time_anew(text):
    """It comes while the cable is out. Then the board says who it is, and takes no safe value."""
    rig = Rig(text, keepalive="any")
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(0.2)
    begun, who = rig.clock.now, ("ID?", "01 03 00 28 00 01")

    def before(n: int, line: str) -> None:
        rig.board.mute = not line.startswith(who)
        if line.startswith(("K1 0", "01 05 00 00 00 00")):
            rig.board.faults[n] = "ignored"
    rig.board.before = before
    rig.board.unplug(1.6)
    rig.io.safe_state("somebody")
    rig.pass_time(6)
    assert went_off(rig) - begun < 5                    # twice `timeout_s`, and one round


@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
@pytest.mark.parametrize("after", [1.0, 3.0, 6.0, 9.0])
def test_a_restart_of_the_service_does_not_start_it_anew_either(text, after):
    """The board hears everything, but is not heard. It has been left alone, or is just about to be. The next service asks
    for a moment whether it is well again, and no longer."""
    rig = Rig(text, keepalive="any", timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(0.2)
    rig.board.mute = True
    rig.pass_time(after)
    rig, restarted = rig.restart_of_the_service(), rig.clock.now
    rig.session("status")
    rig.pass_time(15)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - restarted < 5 + 1.5


def test_a_restarted_service_that_cannot_make_it_safe():
    """All commands are answered, and none is carried out. How long that has been so, the next service cannot know: it tries
    for `timeout_s`, however long a round takes, and then the timer of the firmware does it."""
    many = {f"k{n}": {"coil": 2 * n, "safe": "off"} for n in range(8)}
    rig = Rig(MODULE, outputs=many, inputs=None, actions=None, min_poll_ms=250)
    s = rig.session()
    for name in many:
        rig.io.set(s, name, "on")
    rig.board.before = lambda n, line: rig.board.faults.update({n: "ignored"} if line.startswith("01 05") else {})
    rig = rig.restart_of_the_service()
    begun = rig.clock.now
    rig.pass_time(6)
    assert set(rig.board.outputs.values()) == {"off"} and went_off(rig, "k0") - begun < 2 + 2 + 1


def test_a_line_that_fits_an_answer_nobody_has_asked_for():
    """What a board says while it is asked who it is, is no late answer to a question that has not even been sent. (The
    answer to T? may be anything, so whatever comes would be a sign that the board is there.)"""
    data = described(TEXT, keepalive="any", actions=None, inputs={"t_board": {}},
                     reads=[{"send": "K?", "reply": "K1={dut_power} FAN={fan}"}, {"send": "T?", "reply": "{t_board}"}])
    rig = rig_of(data)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(0.3)
    rig.board.before = lambda n, line: rig.board.faults.update({n: "garbled_reply"} if line != "T?" else {})
    rig.pass_time(2.8)
    assert "T?" not in rig.board.received[-3:] and rig.io.view().contact == "lost"


# ---- and what works, stays on ---------------------------------------------------------------------------------------
PRINTS_OUTPUTS = {"reads": [{"send": "INP?", "reply": "T={t_board} LID={lid}"}, {"reply": "K1={dut_power} FAN={fan}"}]}


@pytest.mark.parametrize("prints_every, changes", [
    (0.7, {"stale_s": 1.0, "poll_s": 0.5, **PRINTS_OUTPUTS}),                               # taken in during other questions
    (0.1, {"stale_s": 0.4, "poll_s": 5, "reply_timeout_ms": 200, **PRINTS_OUTPUTS}),        # hardly any time
    (0.4, {"stale_s": 5, "timeout_s": 5, "poll_s": 0.5, "pacing_ms": 1250, "reads": [
        {"send": "INP?", "reply": "FAN={fan} T={t_board} LID={lid}"}, {"reply": "K1={dut_power}"}]}),
])
@pytest.mark.parametrize("keepalive", [KEEPALIVE, "any"])
def test_a_board_that_prints_how_its_outputs_are(prints_every, changes, keepalive):
    if "pacing_ms" in changes and keepalive is KEEPALIVE:
        changes = {**changes, "pacing_ms": 625}                 # (the longest that leaves time for two lines)
    rig = rig_of(described(TEXT, keepalive=keepalive, **changes))
    rig.board.prints_every = prints_every
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.pass_time(15)
    view = rig.io.view()
    assert view.controller == s and rig.board.outputs == {"dut_power": "on", "fan": 40.0} and not view.note


def test_one_line_for_each_output():
    """They come one after the other: nobody waits for one that says it all."""
    names = [f"k{n}" for n in range(1, 6)]
    rig = rig_of(described(
        TEXT, inputs=None, actions=None, error=None, stale_s=5, reads=[{"reply": f"{n.upper()}={{{n}}}"} for n in names],
        outputs={n: {"send": f"{n.upper()} {{value}}", "reply": "OK", "values": {"off": 0, "on": 1}, "safe": "off"} for n in names}))
    lines, prints = cycle(rig.board.prints), rig.board._print

    def one_at_a_time(until: float) -> None:
        for stream in rig.board._streams:
            while stream.prints_at <= until:
                rig.board.prints = [next(lines)]
                prints(stream.prints_at)
    rig.board._print, rig.board.prints_every = one_at_a_time, 0.1
    s = rig.session()
    for name in names:
        rig.io.set(s, name, "on")
    rig.pass_time(10)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}
    assert {each.outcome for each in rig.io.safe_state("somebody").results} == {"confirmed"}


def test_what_reads_a_fault_after_it_was_set_is_not_taken_as_it_is():
    """The first believable value after that is not what the program wanted, but nobody has said so."""
    rig = Rig(TEXT)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    texts, says = rig.board.texts, "999"
    rig.board.texts = lambda: {**texts(), "fan": says}
    with pytest.raises(VerificationFailed):
        rig.io.set(s, "fan", 50)
    says = "0"
    rig.pass_time(3)
    assert rig.io.view().controller is None and "fan" in rig.io.view().note and rig.board.outputs["dut_power"] == "off"


@pytest.mark.parametrize("missing", ["01 01 00 00", "01 01 00 00 00 08"])       # a coil, or as many at once
@pytest.mark.parametrize("since", ["the beginning", "it is on"])
def test_values_that_cannot_be_read_together(missing, since):
    rig = Rig(MODULE, timeout_s=1, min_poll_ms=250, actions=None, inputs={f"c{n}": {"coil": n} for n in range(7)},
              outputs={"dut_power": {"coil": 7, "safe": "off"}})
    split = since == "the beginning"

    def before(_n: int, line: str) -> None:
        rig.board.refuses = {line: "2"} if split and line.startswith(missing) else {}
    rig.board.before = before
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    split = True
    rig.pass_time(8)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on" and not rig.io.view().note


@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
def test_a_slow_output_is_given_its_time(text):
    """What it says before `settle_ms` is over is not taken as a sign that it does not go there."""
    slow = described(text)["outputs"]
    slow["dut_power"]["settle_ms"] = 2000
    rig = Rig(text, keepalive="any", outputs=slow)
    rig.io.set(rig.session(), "dut_power", "on")
    texts, reads_on_until = rig.board.texts, 0.0
    rig.board.texts = lambda: {**texts(), **({"dut_power": "1"} if rig.clock.now < reads_on_until else {})}
    begun = rig.clock.now
    reads_on_until = begun + 1.8
    results = rig.io.safe_state("somebody").results
    assert {each.outcome for each in results} == {"confirmed"} and rig.clock.now - begun < 3 and not rig.io.errors()


def test_a_slow_output_of_a_board_that_prints_disturbs_no_other():
    slow = described(TEXT)["outputs"]
    slow["fan"]["settle_ms"] = 2000
    rig = Rig(TEXT, stale_s=1.5, outputs=slow, reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}])
    rig.board.prints_every = 0.3
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.pass_time(1)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on"


@pytest.mark.parametrize("prints_every", [0.02, 0.09])
def test_the_lines_are_read_while_another_output_takes_its_time(prints_every):
    """Nobody has to ask for them, but somebody has to listen."""
    slow = described(TEXT)["outputs"]
    slow["fan"]["settle_ms"] = 2000
    rig = Rig(TEXT, stale_s=0.1, timeout_s=0.5, poll_s=2, reply_timeout_ms=50, outputs=slow, reads=[
        {"send": "FAN?", "reply": "FAN={fan}"}, {"send": "INP?", "reply": "T={t_board} LID={lid}"}, {"reply": "K1={dut_power}"}])
    rig.board.prints_every = prints_every
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for value in (40, 50, 60):
        assert rig.io.set(s, "fan", value).output.value == value and rig.io.view().controller == s
    rig.pass_time(3)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on" and not rig.io.errors()


def test_the_others_are_asked_for_while_it_waits_for_a_line():
    """Each command waits for the next line that says how its output is. Together that takes longer than the reading of the one
    that has to be asked for counts."""
    names = [f"k{n}" for n in range(1, 8)]
    rig = rig_of(described(
        TEXT, inputs=None, actions=None, stale_s=1, timeout_s=0.5, poll_s=0.2, reply_timeout_ms=50,
        reads=[{"send": "K1?", "reply": "K1={k1}"}, {"reply": " ".join(f"{n.upper()}={{{n}}}" for n in names[1:])}],
        outputs={n: {"send": f"{n.upper()} {{value}}", "reply": "OK", "values": {"off": 0, "on": 1}, "safe": "off"} for n in names}))
    rig.board.prints_every = 0.9
    s = rig.session()
    for name in names:
        rig.io.set(s, name, "on")
    rig.pass_time(3)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"} and not rig.io.errors()


def test_a_board_that_only_prints_is_there_when_its_signs_of_life_begin():
    """Before that nobody could ask it anything, and its next line may be longer away than `timeout_s`."""
    for n in range(25):
        rig = rig_of(described(TEXT, outputs=None, actions=None, identify=None, error=None, timeout_s=0.5, reply_timeout_ms=100,
                               stale_s=5, reads=[{"reply": "T={t_board} LID={lid}"}]))
        rig.board.prints_every, rig.board.delay = 0.9, 0.04
        rig.io.refresh(rig.session())
        rig.pass_time(3 + 0.02 * n)
        link = rig.io._link
        rig.io.safe_state("somebody")
        rig.pass_time(3)
        assert rig.io._link is link and not rig.io.errors() and rig.io.view().contact == "open", n


# ---- nor does a slow start, or a late answer, keep anybody from it ----------------------------------------------------
@pytest.mark.parametrize("text", [TEXT, MODULE], ids=["text", "module"])
def test_a_board_that_starts_anew_whenever_it_is_connected(text):
    """As an Arduino does, and its file does not say so (`boot_delay_ms`). It was asked several times who it is meanwhile."""
    rig = Rig(text, keepalive="any")
    rig.board.restarts_on_connect = 1.7
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    connected = Counter(line for line in rig.board.received)
    rig.pass_time(20)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on"
    assert rig.board.received.count("ID?") <= connected["ID?"] + 1


@pytest.mark.parametrize("late", [0.1, 0.3])
def test_every_answer_comes_a_little_too_late(late):
    """It hears everything, and answers after `reply_timeout_ms`. Nobody can say how its outputs are, but it is there: what is
    on goes off from here."""
    rig = Rig(TEXT, reply_timeout_ms=200)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    begun, rig.board.late_by = rig.clock.now, late
    rig.board.before = lambda n, _line: rig.board.faults.update({n: "late_reply"})
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 4.5


def test_one_late_answer_of_a_board_with_long_pauses():
    """The question after it finds out about it, and only the third one can be answered. That fits into `timeout_s`."""
    rig = Rig(TEXT, keepalive="any", timeout_s=0.5, reply_timeout_ms=100, pacing_ms=100, poll_s=0.05, reads=[
        {"send": "K1?", "reply": "K1={dut_power}"}, {"send": "FAN?", "reply": "FAN={fan}"},
        {"send": "T?", "reply": "T={t_board}"}, {"send": "LID?", "reply": "LID={lid}"}])
    rig.board.delay = 0.04
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.board.faults["K1?"] = "late_reply"
    rig.pass_time(5)
    assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on"


def test_one_lost_message_of_a_board_with_long_pauses_and_no_timer():
    """It is asked at least that often that two more questions fit in before `timeout_s` is over."""
    reads = [{"send": f"{name}?", "reply": f"{name}={{{channel}}}"}
             for name, channel in (("K1", "dut_power"), ("FAN", "fan"), ("T", "t_board"), ("LID", "lid"))]
    for nth in range(12):
        rig = Rig(TEXT, keepalive=None, timeout_s=0.5, reply_timeout_ms=100, pacing_ms=125, poll_s=0.6, reads=reads)
        rig.board.before = lambda _n, line, board=rig.board: setattr(board, "delay", 0.09 if line == "K1?" else 0.01)
        s = rig.session()
        rig.io.set(s, "dut_power", "on")
        rig.pass_time(2)
        rig.board.faults[len(rig.board.received) + nth] = "lost_command"
        rig.pass_time(5)
        assert rig.io.view().controller == s and rig.board.outputs["dut_power"] == "on", nth


@pytest.mark.parametrize("nth", range(20))
def test_what_a_sign_of_life_could_not_read_is_asked_again_in_the_same_round(nth):
    """The question after a late answer is a sign of life, and fails, too. What it was about has been read in this round, and
    the next one is longer away than `timeout_s`."""
    rig, names = rig_with_switches(8, timeout_s=0.5, reply_timeout_ms=125, pacing_ms=125)
    rig.board.delay, rig.board.late_by = 0.05, 0.05
    s = rig.session()
    for name in names:
        rig.io.set(s, name, "on")
    rig.pass_time(3)
    rig.board.faults[len(rig.board.received) + nth] = "late_reply"
    rig.pass_time(5)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}


# ---- several modules that are not to be asked often --------------------------------------------------------------------
ON = [f"k{device}{n}" for device in (1, 2) for n in range(1, 7)]


def two_slow_modules() -> Rig:
    """Everything of one of them takes longer to read than `timeout_s`. The first coil of each stays off."""
    outputs = {f"k{device}{n}": {"coil": 10 * n, "device_id": device, "safe": "off"} for device in (1, 2) for n in range(7)}
    rig = rig_of({"format": 1, "id": "two", "archetype": "io", "connection": "modbus-rtu", "min_poll_ms": 500,
                  "reply_timeout_ms": 100, "keepalive": "any", "outputs": outputs})
    s = rig.session()
    for name in ON:
        rig.io.set(s, name, "on")
    rig.pass_time(10)
    return rig


def is_away_for_a_second(rig: Rig) -> None:
    """The first of them hears nothing."""
    until, lost = rig.clock.now + 1.1, []

    def before(n: int, line: str) -> None:
        if line.startswith("01") and rig.clock.now < until:
            rig.board.faults[n] = "lost_command"
            lost.append(line)
    rig.board.before = before
    rig.pass_time(1.1)
    assert len(lost) >= 2


@pytest.mark.parametrize("nth", range(16))
def test_one_lost_message_does_not_put_the_whole_module_in_doubt(nth):
    rig = two_slow_modules()
    rig.board.faults[len(rig.board.received) + nth] = "lost_command"
    rig.pass_time(12)
    assert rig.io.view().controller and all(rig.board.outputs[name] == "on" for name in ON)


@pytest.mark.parametrize("nth", range(16))
def test_a_module_that_did_not_answer_once_is_asked_again_in_the_same_round(nth):
    """Also if the question was about something else: whether it is still there matters for what is on. The others take longer
    than `timeout_s`, without a pause for anything else."""
    rig = rig_of({"format": 1, "id": "many", "archetype": "io", "connection": "modbus-tcp", "min_poll_ms": 0, "poll_s": 0.2,
                  "keepalive": "any", "timeout_s": 1, "reply_timeout_ms": 250,
                  "outputs": {"k1": {"coil": 0, "device_id": 1, "safe": "off"}},
                  "inputs": {**{f"t1{n}": {"input_register": 10 * n, "device_id": 1} for n in range(3)},
                             **{f"t{device}{n}": {"input_register": 10 * n, "device_id": device} for device in (2, 3) for n in range(6)}}})
    rig.board.delay = 0.09
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.pass_time(5)
    rig.board.faults[len(rig.board.received) + nth] = "lost_command"
    rig.pass_time(5)
    assert rig.io.view().controller == s and rig.board.outputs["k1"] == "on"


def test_a_module_that_did_not_answer_once_does_not_hold_up_a_safe_value():
    rig = rig_of({"format": 1, "id": "two", "archetype": "io", "connection": "modbus-tcp", "min_poll_ms": 0, "outputs": {
        "k1": {"coil": 0, "device_id": 1, "safe": "off"}, "k2": {"coil": 0, "device_id": 2, "safe": "off", "when": "now"}}})
    s = rig.session()
    for name in ("k1", "k2"):
        rig.io.set(s, name, "on")
    rig.pass_time(3)
    rig.clock.sleep(0.9)                                        # (the first of them is due, and has missed something)
    rig.io._board.modules[0].missed(rig.clock.now)
    begun = len(rig.board.received)
    rig.io.safe_state("somebody")
    assert rig.board.received[begun].startswith("02 05") and set(rig.board.outputs.values()) == {"off"}


@pytest.mark.parametrize("answers_in", [0.6, 1.2, 1.35, 1.5, 1.9])
@pytest.mark.parametrize("identify", [{}, {"identify": {"input_register": 990, "value": 7}}], ids=["", "identify"])
def test_a_module_that_is_behind_with_its_answers(answers_in, identify):
    """It works through all it is asked, slower than `reply_timeout_ms`, and over RTU its answers have no numbers: how it was
    before a command is not how it is after it."""
    rig = rig_of({"format": 1, "id": "slow", "archetype": "io", "connection": "modbus-rtu", "poll_s": 0.2, **identify,
                  "outputs": {"k1": {"register": 100, "type": "float32", "min": 10, "max": 5000, "safe": 10}},
                  "inputs": {"t1": {"register": 102, "type": "uint16"}, "t2": {"coil": 0}, "t3": {"coil": 1}}})
    rig.board.delay = answers_in
    for n in range(8):
        with contextlib.suppress(DsoError):
            rig.io.set(rig.session(), "k1", 5000)
        for _ in range(5 + 7 * n):
            assert rig.io.view().output("k1").state != "safe" or rig.board.outputs["k1"] == 10, rig.clock.now
            rig.pass_time(0.1)


@pytest.mark.parametrize("answers_in, or_in, every", [(0.3, 0.7, 6), (0.335, 0.9, 10), (0.45, 0.7, 9)])
def test_a_module_that_is_behind_and_sometimes_more_than_that(answers_in, or_in, every):
    """Once it has answered late, an older question is not thought to be lost only because the next answer takes longer."""
    rig = rig_of({"format": 1, "id": "slow", "archetype": "io", "connection": "modbus-rtu", "poll_s": 0.2, "reply_timeout_ms": 250,
                  "outputs": {"k2": {"coil": 3, "safe": "off"}}, "inputs": {"t1": {"coil": 0}, "t2": {"coil": 1}}})

    def before(n: int, _line: str) -> None:
        rig.board.delay = or_in if n % every == 0 else answers_in
    rig.board.before = before
    for n in range(40):
        with contextlib.suppress(DsoError):
            rig.io.set(rig.session(), "k2", "on" if n % 2 else "off")
        for _ in range(10 + n % 7):
            assert rig.io.view().output("k2").state != "safe" or rig.board.outputs["k2"] == "off", rig.clock.now
            rig.pass_time(0.1)


@pytest.mark.parametrize("seed", range(100))
def test_a_module_that_takes_as_long_as_it_likes(seed):
    """Up to six times the longest reply time, and each time another one. Nothing can be done with it; but nothing it says is
    taken for later than it is. (It has room for 32 messages: 256 bytes.)"""
    r = random.Random(seed)
    rig = rig_of({"format": 1, "id": "slow", "archetype": "io", "connection": "modbus-rtu", "poll_s": r.choice([0.2, 1]),
                  "reply_timeout_ms": 250, "outputs": {"k2": {"coil": 3, "safe": "off"}},
                  "inputs": {"t1": {"coil": 0}, "t2": {"coil": 1}, "t3": {"input_register": 5}}})
    mostly = r.uniform(0.05, 1.5)

    def before(n: int, _line: str) -> None:
        rig.board.delay = mostly if r.random() < 0.9 else r.uniform(0, 1.5)
        if len(rig.board._streams[-1]._coming) >= 32:
            rig.board.faults[n] = "lost_command"
    rig.board.before = before
    for _ in range(8):
        with contextlib.suppress(DsoError):
            rig.io.set(rig.session(), "k2", r.choice(["on", "off"]))
        for _ in range(r.randint(5, 60)):
            assert rig.io.view().output("k2").state != "safe" or rig.board.outputs["k2"] == "off", rig.clock.now
            rig.pass_time(0.1)


def after_a_bad_cable(poll_s: float, kind: str, *, can_be_read: bool = True) -> Rig:
    """One output, of two registers. For a minute four of five messages are lost; then all is well."""
    k1 = {"register": 100, "type": "float32", "min": 0, "max": 100, "safe": 0}
    others = {} if can_be_read else {"identify": {"register": 40, "value": 7}}
    rig, r = rig_of({"format": 1, "id": "bad-cable", "archetype": "io", "connection": "modbus-rtu", "poll_s": poll_s,
                     "min_poll_ms": 100, "reply_timeout_ms": 250, "timeout_s": 4 * poll_s,
                     "outputs": {"k1": k1 if can_be_read else {**k1, "readback": "none"}}, **others}), random.Random(3)

    def before(n: int, _line: str) -> None:
        if r.random() < 0.8:
            rig.board.faults[n] = kind
    rig.board.before = before
    until = rig.clock.now + 60
    while rig.clock.now < until:
        with contextlib.suppress(DsoError):
            rig.io.set(rig.session(), "k1", r.choice([20, 40]))
        rig.pass_time(3)
    rig.board.before = None
    return rig


@pytest.mark.timeout(20)
@pytest.mark.parametrize("can_be_read", [True, False])
@pytest.mark.parametrize("kind", ["lost_command", "lost_reply"])
@pytest.mark.parametrize("poll_s", [1, 5])
def test_soon_after_a_bad_cable_was_mended_no_command_is_in_doubt(poll_s, kind, can_be_read):
    """As far as anybody knows, a module on a serial line may still answer what was lost, and the answer to a command says
    only to which registers it was. So it is asked until all of that is behind it, not only every `poll_s`."""
    rig = after_a_bad_cable(poll_s, kind, can_be_read=can_be_read)
    rig.pass_time(35 + poll_s)                              # (it may be tried every 30 s only)
    s = rig.io.view().controller or rig.session()
    for value in (60, 80, 0, 100):
        rig.io.set(s, "k1", value)
        assert rig.board.outputs["k1"] == value


def test_a_restart_of_the_service_puts_an_end_to_that_at_once():
    rig = after_a_bad_cable(5, "lost_reply").restart_of_the_service()
    rig.pass_time(1)
    s = rig.session()
    for value in (60, 80, 0, 100):
        rig.io.set(s, "k1", value)
        assert rig.board.outputs["k1"] == value


RELAYS_OF_TWO = {"format": 1, "id": "two", "archetype": "io", "connection": "modbus-rtu", "poll_s": 1, "min_poll_ms": 0,
                 "reply_timeout_ms": 250, "timeout_s": 4,
                 "outputs": {"k1": {"coil": 0, "safe": "off"}, "k2": {"coil": 0, "safe": "off", "device_id": 2}}}


def test_lost_questions_are_no_reason_to_ask_more_often():
    """Only a command can be mistaken for another one."""
    rig = rig_of(RELAYS_OF_TWO)
    rig.io.set(rig.session(), "k1", "on")
    for n in range(3):
        rig.board.faults[len(rig.board.received) + 2 * n] = "lost_reply"
    rig.pass_time(5)
    before = len(rig.board.received)
    rig.pass_time(20)
    assert rig.board.outputs["k1"] == "on" and len(rig.board.received) - before <= 2 * 21


def test_a_silent_module_is_no_reason_to_ask_the_others_more_often():
    """It owes the answer to a command. Whoever else is asked, that does not change it."""
    rig = rig_of(RELAYS_OF_TWO)
    rig.io.set(rig.session(), "k2", "on")
    rig.board.silent_modules.add(2)
    rig.pass_time(10)
    before = len(rig.board.received)
    rig.pass_time(20)
    of_the_first = [line for line in rig.board.received[before:] if line.startswith("01")]
    assert rig.io._link._owed[2].sent and len(of_the_first) <= 2 * 21


@pytest.mark.parametrize("phase", range(14))
def test_a_module_that_was_away_for_a_moment_is_looked_at_as_long_as_that_takes(phase):
    rig = two_slow_modules()
    rig.pass_time(phase / 4)
    is_away_for_a_second(rig)
    rig.pass_time(12)
    assert rig.io.view().controller and all(rig.board.outputs[name] == "on" for name in ON)


def test_an_answer_that_was_on_its_way_does_not_end_the_time_a_module_is_left_alone():
    """Whoever looks at the board may notice that it is time while a question is on its way. The timer of the firmware has
    been running since that question, not since its answer."""
    module = Module(device=1, one_of_several=True, sent_at=10.0)
    module.leave_alone(5.0)
    module.answered(10.0)
    assert module.left_alone(14.9) and module.silent and module.reached == 10.0
    assert not module.left_alone(15.0)
    module.answered(15.1)
    assert module.quiet_until is None and not module.silent


def test_a_module_that_comes_back_for_a_moment_has_been_away_since_it_was_silent():
    """What has not been read since then has been in doubt since then, too."""
    rig, seen = two_slow_modules(), []
    begun = rig.clock.now

    def before(n: int, line: str) -> None:
        if line.startswith("01") and rig.clock.now < begun + 1.1:
            rig.board.faults[n] = "lost_command"
        elif line == "01 01 00 1E 00 01":                       # k13: it answers again, and k16 has not been read yet
            seen.append(rig.io._outs["k16"].away_since)
    rig.board.before = before
    rig.pass_time(5)
    assert begun < seen[0] < begun + 1.1


@pytest.mark.parametrize("nth", range(24))
def test_one_late_answer_on_a_cable_with_long_pauses(nth):
    """The answer to the question after it is late as well. There is time for a third one, if nobody waits too long."""
    outputs = {"k10": {"register": 100, "device_id": 1}, **{f"k2{n}": {"register": 100 + 10 * n, "device_id": 2} for n in range(3)}}
    rig = rig_of({"format": 1, "id": "two", "archetype": "io", "connection": "modbus-tcp", "min_poll_ms": 100, "timeout_s": 0.5,
                  "reply_timeout_ms": 50, "keepalive": "any",
                  "outputs": {name: {**at, "type": "uint16", "min": 0, "max": 100, "safe": 0} for name, at in outputs.items()},
                  "inputs": {f"t{device}{n}": {"input_register": 10 * n, "device_id": device} for device in (1, 2) for n in range(3)}})
    rig.board.delay, rig.board.late_by = 0.02, 0.05
    s = rig.session()
    rig.io.set(s, "k10", 50)
    rig.pass_time(3)
    rig.board.faults[len(rig.board.received) + nth] = "late_reply"
    rig.pass_time(3)
    assert rig.io.view().controller == s and rig.board.outputs["k10"] == 50


def test_what_is_on_comes_first_when_a_module_is_back():
    rig = two_slow_modules()
    for name in ON[:5]:
        rig.io.set(rig.io.view().controller, name, "off")
    rig.pass_time(10)
    until, asked = rig.clock.now + 1.1, []

    def before(n: int, line: str) -> None:
        if line.startswith("01") and rig.clock.now < until:
            rig.board.faults[n] = "lost_command"
        elif line.startswith("01"):
            asked.append(line)
    rig.board.before = before
    rig.pass_time(4)
    assert asked.index("01 01 00 3C 00 01") <= 1, asked         # k16, after the one that has found out


def test_a_module_that_was_away_and_is_not_as_it_was():
    rig = two_slow_modules()
    is_away_for_a_second(rig)
    rig.board.change("k16", "off")
    rig.pass_time(12)
    assert rig.io.view().controller is None and set(rig.board.outputs.values()) == {"off"}


# ---- an output that says nothing at all ----------------------------------------------------------------------------------
def rig_with_a_silent_output(**changes) -> tuple[Rig, str]:
    """It cannot be read, and the board answers nothing to its command. (Its firmware has no timer, whatever the file says:
    that would do it, too.)"""
    data = described(**changes)
    data["outputs"]["valve"] = {"send": "V {value}", "values": {"off": 0, "on": 1}, "safe": "off", "readback": "none"}
    rig = Rig.__new__(Rig)
    rig.start(parse_io_profile(data, source="test"), timer=False)
    s = rig.session()
    rig.io.set(s, "valve", "on")
    rig.pass_time(1)
    return rig, s


@pytest.mark.parametrize("keepalive", [KEEPALIVE, "any", None])
@pytest.mark.parametrize("fault", ["silent", "unplugged"])
def test_a_safe_value_nobody_has_heard_is_sent_again(fault, keepalive):
    """Whether it has arrived, only the next answer shows: if there is none, it has to be sent again."""
    rig, s = rig_with_a_silent_output(keepalive=keepalive)

    def before(_n: int, line: str) -> None:
        if line == "V 0":
            rig.board.silent = True
    rig.board.before = before
    rig.io.set(s, "valve", "off")
    if fault == "unplugged":
        rig.board.unplug(0.3)
    rig.io.end_session(s, clean=True)
    rig.pass_time(0.5 if fault == "unplugged" else 4)
    assert rig.board.outputs["valve"] == "on"
    rig.board.before, rig.board.silent = None, False
    rig.pass_time(6)
    assert rig.board.outputs["valve"] == "off"


def test_a_safe_value_is_sent_once_if_the_board_has_answered_since():
    rig, s = rig_with_a_silent_output()
    rig.io.set(s, "valve", "off")
    rig.pass_time(1)
    begun = len(rig.board.received)
    rig.board.unplug(0.3)
    rig.pass_time(5)
    assert "V 0" not in rig.board.received[begun:] and rig.io.view().controller == s


# ---- without `identify` ------------------------------------------------------------------------------------------------
ONLY_READS = yaml.safe_dump(described(outputs=None, actions=None, identify=None, keepalive=None,
                                      reads=[{"send": "STATUS?", "reply": "T={t_board} LID={lid}"}]))


def test_a_board_that_starts_anew_and_does_not_say_who_it_is():
    """It is asked for its values until it answers: only then does `timeout_s` count."""
    rig = Rig(ONLY_READS, timeout_s=0.5)
    rig.board.restarts_on_connect = 1.7
    s = rig.session()
    rig.pass_time(5)
    assert not rig.io.errors() and rig.io.read(s, "t_board").value is not None


def test_a_board_without_a_name_that_never_stops_printing():
    """What it prints by itself is no late answer: nobody waits until it is quiet."""
    data = yaml.safe_load(ONLY_READS)
    rig = rig_of({**data, "timeout_s": 0.5, "reads": [{"send": "T?", "reply": "T={t_board}"}, {"reply": "LID={lid}"}]})
    rig.board.restarts_on_connect, rig.board.prints_every = 1.7, 0.1
    s = rig.session()
    rig.pass_time(8)
    assert not rig.io.errors() and rig.io.read(s, "t_board").value is not None


def test_an_answer_that_is_still_to_come_when_it_is_connected():
    """It was asked twice, as it was slow at first: the second answer is none to the next question."""
    data = yaml.safe_load(ONLY_READS)
    rig = rig_of({**data, "reads": [{"send": "T?", "reply": "{t_board}"}, {"send": "LID?", "reply": "{lid}"}]})
    rig.board.before = lambda n, _line: setattr(rig.board, "delay", 1.05 if n == 0 else 0.1)
    s = rig.session()
    assert rig.io.read(s, "lid").value == "closed" and rig.io.read(s, "t_board").value == 55


def test_a_board_that_does_not_answer_and_has_no_name():
    rig = Rig(ONLY_READS)
    rig.board.silent = True
    with pytest.raises(ExchangeFailed, match=r"the board does not answer within 10 s \(asked: STATUS\?\)"):
        rig.io.read(rig.session(), "t_board")


@pytest.mark.parametrize("prints_every", [0.13, 0.17, 0.23, 0.29, 0.37])
def test_what_it_has_printed_counts_from_when_it_was_heard(prints_every):
    """Not from when somebody has looked at it: while the board is asked something, its lines are only kept."""
    rig = Rig(TEXT, keepalive=None, timeout_s=8, poll_s=1, reply_timeout_ms=1000, reads=[
        {"send": "K1?", "reply": "K1={dut_power} FAN={fan}"}, {"reply": "T={t_board} LID={lid}"}])
    rig.board.prints_every = prints_every
    s, asked = rig.session(), []
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)

    def before(_n: int, _line: str) -> None:
        asked.append(rig.clock.now)
        rig.board.silent = True                                 # it says nothing more from its next question on
    rig.board.before = before
    while rig.io.view().contact == "open":
        rig.pass_time(0.05)
    assert rig.clock.now - asked[0] < 8.2 and rig.io._printed_at["lid"] <= asked[0]


def test_this_pc_sleeps_while_it_waits_for_the_next_line():
    """Then nobody knows for how long the board has been there without it."""
    rig = Rig(TEXT, keepalive=None, reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}])
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1)
    real = rig.io._board.listen

    def listen(seconds: float):
        rig.clock.sleep(60)
        return real(seconds)
    rig.io._board.listen = listen
    rig.pass_time(2)
    assert rig.io.view().controller is None and "Contact with the board was lost" in rig.io.view().note


@pytest.mark.parametrize("prints", [False, True])
@pytest.mark.parametrize("commands", [1, 2, 3, 4])
def test_a_question_comes_between_two_commands_without_a_reply(prints, commands):
    """Also on a board that prints by itself: that says when it was there last."""
    printed = {"reply": "T={t_board} LID={lid}"}
    rig = Rig(TEXT, timeout_s=0.5, pacing_ms=125, reply_timeout_ms=20, keepalive=None, safe={"send": "SAFE"}, reads=[
        {"send": "K1?", "reply": "K1={dut_power} FAN={fan}"}, printed if prints else {"send": "T?", **printed}],
        actions={"move": {"send": "MOVE {steps:.0f}", "params": {"steps": {"min": -5, "max": 5}}}})
    rig.board.delay, rig.board.prints_every = 0.008, 2.25
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.io.read(s, "dut_power")
    for _ in range(commands):
        rig.io.run(s, "move", {"steps": 5})
    assert {each.outcome for each in rig.io.safe_state("somebody").results} == {"confirmed"}


@pytest.mark.parametrize("keepalive", ["any", None])
def test_commands_without_a_reply_do_not_use_up_the_time(keepalive):
    """Three in a row, with their pauses, are `timeout_s`. A question comes in between."""
    rig = Rig(TEXT, timeout_s=1, pacing_ms=250, reply_timeout_ms=50, keepalive=keepalive, safe={"send": "SAFE"},
              actions={"move": {"send": "MOVE {steps:.0f}", "params": {"steps": {"min": -5, "max": 5}}}})
    s = rig.session()
    for wait in (0.0, 0.1, 0.2, 0.3):
        rig.io.set(s, "dut_power", "on")
        rig.pass_time(3 + wait)
        for _ in range(3):
            rig.io.run(s, "move", {"steps": 5})
        assert {each.outcome for each in rig.io.safe_state("somebody").results} == {"confirmed"}
        rig.io.rearm(s, rig.io.view().stop_revision)
        s = rig.session()


# ---- safe is what has been made safe ---------------------------------------------------------------------------------
@pytest.mark.parametrize("fault", ["ignored", "lost_command"])
def test_an_output_that_was_to_go_on_is_made_safe_even_if_it_says_that_it_is(rig, fault):
    """It says off, twice. On a serial cable that may be the late answer about another channel."""
    s = rig.session()
    rig.board.faults["K1 1"] = fault
    with pytest.raises(VerificationFailed, match="still reads off"):
        rig.io.set(s, "dut_power", "on")
    assert rig.board.received[rig.board.received.index("K1 1"):].count("K1 0") == 1
    assert rig.io.view().output("dut_power").state == "safe" and rig.io.view().controller == s and not rig.io.away()


def test_a_refused_command_has_moved_nothing(rig):
    """What was safe before is safe now, and what was on is made safe if it says that it is off."""
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.refuses["K1 1"] = "not now"
    before = rig.board.received.count("K1 0")
    with pytest.raises(ExchangeFailed, match="not now"):
        rig.io.set(s, "dut_power", "on")
    assert rig.board.received.count("K1 0") == before and rig.io.what_is_away() == ["fan"]
    rig.board.refuses.clear()
    rig.io.set(s, "dut_power", "on")
    rig.board.refuses["K1 1"], rig.board.outputs["dut_power"] = "not now", "off"
    with pytest.raises(ExchangeFailed, match="not now"):
        rig.io.set(s, "dut_power", "on")
    assert rig.board.received.count("K1 0") == before + 1 and rig.io.what_is_away() == ["fan"]


def test_a_safe_value_that_went_into_a_broken_cable_has_not_been_sent(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.faults["K1 0"] = "cable"
    with pytest.raises(DsoError):
        rig.io.set(s, "dut_power", "off")
    assert rig.io.away() and not rig.io._outs["dut_power"].told_safe
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == "off" and not rig.io.away() and rig.io._outs["dut_power"].told_safe


def test_what_was_on_is_only_safe_once_that_has_been_sent():
    out = OutputState(profile(TEXT).outputs["dut_power"], held=True, expected="on")
    out.owed = True
    for _ in range(3):
        out.heard(Reading("dut_power", "off", at=1.0))
    assert out.held and out.owed
    out.told_safe = True
    out.heard(Reading("dut_power", "off", at=1.0))
    assert not out.held and not out.owed and out.expected == "off"
