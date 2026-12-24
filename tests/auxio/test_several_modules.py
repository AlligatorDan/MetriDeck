"""Several Modbus modules on one cable are one board to a program. One that is dead takes no other with it."""
from __future__ import annotations

import itertools

import pytest
import yaml

from metrideck.auxio.sim import FAULTS
from metrideck.errors import ControlEnded, DsoError, SafeStateError

from .rig import MODULE, Rig

CABLE = """\
format: 1
id: cable
display_name: Three modules on one cable
archetype: io
connection: modbus-rtu
baudrate: 115200
device_id: 1
outputs:
  k1: { coil: 0, safe: off }
  k2: { coil: 8, safe: off }
  k3: { coil: 16, safe: off }
  k4: { coil: 24, safe: off }
  k5: { register: 0, min: 0, max: 100, safe: 0 }
  heater: { coil: 0, device_id: 2, safe: off }
inputs:
  t1: { register: 20, device_id: 3 }
  t2: { register: 30, device_id: 3 }
  t3: { register: 40, device_id: 3 }
"""
IDENTITY = {"register": 100, "value": 7}
WAYS = pytest.mark.parametrize("changes", [
    {}, {"identify": IDENTITY}, {"keepalive": "any"}, {"identify": IDENTITY, "keepalive": "any"},
    {"connection": "modbus-tcp"}, {"connection": "modbus-tcp", "keepalive": "any"},
], ids=lambda changes: ", ".join(changes) or "plain")


def cable(**changes) -> Rig:
    return Rig(CABLE, **changes)


def outputs(**changes: dict) -> dict:
    """Those of the file, each with something else about it."""
    data = yaml.safe_load(CABLE)["outputs"]
    for name, more in changes.items():
        data[name].update(more)
    return data


def went_off(rig: Rig, name: str) -> float:
    """When it did so last."""
    return next(at for at, output, value in reversed(rig.board.history) if output == name and value == "off")


class Quiet:
    """The longest time that each module has heard nothing while it was there."""

    def __init__(self, rig: Rig) -> None:
        self.rig, self.last, self.longest = rig, {}, {}
        rig.board.before = self

    def __call__(self, _n: int, line: str) -> None:
        module, now = int(line[:2], 16), self.rig.clock.now
        self.longest[module] = max(self.longest.get(module, 0.0), now - self.last.get(module, now))
        self.last[module] = now


# ---- off is off --------------------------------------------------------------------------------------------------
@WAYS
def test_a_dead_module_does_not_keep_another_one_on(changes):
    rig = cable(**changes)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(1)
    before = rig.clock.now
    results = {r.channel: r for r in rig.io.safe_state("bench").results}
    assert went_off(rig, "heater") - before < 0.6 and rig.clock.now - before < 1.2
    assert rig.board.outputs["heater"] == "off" and results["heater"].outcome == "confirmed"
    assert {results[name].outcome for name in ("k1", "k2", "k5")} == {"failed"} and "no reply" in results["k1"].detail
    rig.pass_time(20)
    view = rig.io.view()
    assert view.contact == "open" and view.output("heater").state == "safe"
    assert "k1 was not set to off" in view.note and "does not stay" not in view.note
    rig.board.silent_modules.clear()
    rig.pass_time(5)
    assert not rig.io.away() and {o.state for o in rig.io.view().outputs} == {"safe"}


@WAYS
def test_a_module_that_died_long_ago_does_not_either(changes):
    rig = cable(**changes)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(1)
    rig.pass_time(30)
    assert rig.board.outputs["heater"] == "on" and rig.io.view().controller == s     # nothing was on there
    before = rig.clock.now
    rig.io.end_session(s, clean=False)
    assert rig.board.outputs["heater"] == "off"
    assert went_off(rig, "heater") - before < 0.6 and rig.clock.now - before < 1.2      # (it may just be asked)


@WAYS
def test_all_others_go_off_when_the_module_of_an_output_dies(changes):
    """The program does not know any more what that output does, so it is over."""
    rig = cable(**changes)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    rig.pass_time(3)
    rig.board.silent_modules.add(1)
    died = rig.clock.now
    rig.pass_time(4)
    assert rig.board.outputs["heater"] == "off" and went_off(rig, "heater") - died < rig.profile.settings.timeout_s + 0.6
    with pytest.raises(ControlEnded, match="k1"):
        rig.io.set(s, "heater", "on")
    assert rig.io.view().contact == "open" and rig.io.away()
    rig.board.silent_modules.clear()
    rig.pass_time(5)
    assert rig.board.outputs["k1"] == "off" and not rig.io.away()


@pytest.mark.parametrize("keepalive", [None, "any"])
def test_the_module_of_an_output_that_cannot_report_itself_dies(keepalive):
    blind = {**outputs(), "horn": {"coil": 0, "device_id": 4, "safe": "off", "readback": "none"}}
    rig = cable(outputs=blind, keepalive=keepalive)
    s = rig.session()
    rig.io.set(s, "horn", "on")
    rig.io.set(s, "heater", "on")
    rig.pass_time(20)
    assert rig.board.outputs["horn"] == rig.board.outputs["heater"] == "on"
    rig.board.silent_modules.add(4)
    rig.pass_time(5)
    assert rig.board.outputs["heater"] == "off"
    with pytest.raises(ControlEnded, match="horn"):
        rig.io.set(s, "heater", "on")


def test_a_module_that_hears_but_is_not_heard_goes_off_too():
    """Its outputs get their turn one after the other."""
    rig = cable()
    s = rig.session()
    for name in ("k1", "k2", "k3", "k4", "heater"):
        rig.io.set(s, name, "on")

    def before(n: int, line: str) -> None:
        if line.startswith("01"):
            rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    rig.pass_time(15)
    assert set(rig.board.outputs.values()) == {"off", 0.0}
    assert {o.channel for o in rig.io.view().outputs if o.state == "safe"} == {"heater"} and rig.io.away()


def test_a_settling_time_on_a_dead_module_holds_up_nobody():
    rig = cable(outputs=outputs(k1={"settle_ms": 5000}))
    rig.io.set(rig.session(), "heater", "on")
    rig.board.silent_modules.add(1)
    before = rig.clock.now
    rig.io.safe_state("bench")
    assert rig.clock.now - before < 1.2


def test_a_dead_module_with_one_output():
    """No more than the two questions that it takes to know that it is dead."""
    rig = cable(outputs={name: out for name, out in outputs().items() if name in ("k1", "heater")})
    rig.io.set(rig.session(), "heater", "on")
    rig.board.silent_modules.add(1)
    before = rig.clock.now
    rig.io.safe_state("bench")
    assert rig.clock.now - before < 1.2


def test_after_all_of_them_were_silent_each_is_made_safe_at_once():
    rig = cable()
    s = rig.session()
    for name in ("k1", "k2", "k3", "k4", "heater"):
        rig.io.set(s, name, "on")
    rig.board.silent = True
    rig.pass_time(10)
    assert rig.io.view().contact == "lost"
    rig.board.silent = False
    rig.pass_time(3.5)
    assert set(rig.board.outputs.values()) == {"off", 0.0} and not rig.io.away()
    times = [at for at, _name, value in rig.board.history if value == "off"]
    assert len(times) == 5 and max(times) - min(times) < 0.3


def test_an_output_that_is_set_while_another_module_dies():
    """Everything is made safe because of that, so the program must not hear that this one is on."""
    rig = cable(outputs=outputs(k1={"settle_ms": 3000}))
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(2)
    with pytest.raises(DsoError, match="k1 = on.*control has ended"):
        rig.io.set(s, "k1", "on")
    rig.pass_time(1)
    assert rig.board.outputs["k1"] == "off"


def test_a_gateway_that_answers_for_a_dead_module():
    class DeadBehindIt(dict):
        def __contains__(self, line):
            return line.startswith("04")

        def __getitem__(self, line):
            return "11"
    rig = cable(connection="modbus-tcp", outputs={**outputs(), **HORN})
    s = rig.session()
    rig.io.set(s, "horn", "on")
    rig.io.set(s, "heater", "on")
    rig.board.refuses = DeadBehindIt()
    rig.pass_time(4)
    assert rig.board.outputs["heater"] == "off" and "horn" in rig.io.view().note


def test_a_short_interruption_with_a_dead_module():
    """Nothing was on there, so the program goes on."""
    rig = cable()
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(1)
    rig.pass_time(5)
    rig.board.unplug(0.5)
    rig.pass_time(5)
    assert rig.io.view().controller == s and rig.board.outputs["heater"] == "on"


def test_a_module_that_was_out_of_reach_too_long_because_of_an_interruption():
    """First it does not answer, then the cable is out: together that is too long for this one, and not for the others.
    Its timer has run out, and it cannot say so."""
    ended = []
    for phase, dead, out in itertools.product(range(10), (0.1, 0.4, 0.7), (0.8, 1.0, 1.2, 1.4)):
        rig = cable(outputs={**outputs(), **HORN}, keepalive="any")
        s = rig.session()
        rig.io.set(s, "heater", "on")
        rig.io.set(s, "horn", "on")
        rig.pass_time(3 + phase / 20)
        rig.board.silent_modules.add(4)
        rig.pass_time(dead)
        rig.board.silent_modules.clear()
        rig.board.unplug(out)
        rig.pass_time(4)
        horn_went_off = ("horn", "off") in [(name, value) for _at, name, value in rig.board.history]
        ended.append(rig.io.view().controller is None)
        assert ended[-1] or not horn_went_off, (phase, dead, out)
        assert not ended[-1] or rig.board.outputs["heater"] == "off"
    assert any(ended) and not all(ended)


def test_the_service_stops_with_a_dead_module():
    rig = cable()
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(1)
    results = {r.channel: r.outcome for r in rig.io.make_safe_and_close("the service stops")}
    assert rig.board.outputs["heater"] == "off" and results["heater"] == "confirmed" and results["k1"] == "failed"


# ---- a module that only has sensors ------------------------------------------------------------------------------
@WAYS
def test_a_dead_module_with_sensors_is_a_fault_and_nothing_else(changes):
    rig = cable(**changes)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.pass_time(2)
    rig.board.silent_modules.add(3)
    rig.pass_time(30)
    view = rig.io.view()
    assert view.controller == s and rig.board.outputs["heater"] == "on"
    assert {r.fault for r in view.inputs} == {"stale"}
    assert "The module with device id 3 does not answer since" in view.note and view.contact == "open"
    before = rig.clock.now
    rig.io.set(s, "k1", "on")
    assert rig.clock.now - before < 1.2
    rig.board.silent_modules.clear()
    rig.pass_time(3)
    view = rig.io.view()
    assert {r.fault for r in view.inputs} == {None} and not view.note


@pytest.mark.parametrize("poll_s", [1, 0.1])
def test_a_dead_module_does_not_take_up_the_whole_line(poll_s):
    rig = cable(poll_s=poll_s)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.silent_modules.add(3)
    rig.pass_time(5)
    asked = len(rig.board.received)
    rig.pass_time(20)
    assert sum(line.startswith("03") for line in rig.board.received[asked:]) <= 25          # about once a second


def test_a_module_that_is_back_is_read_at_once():
    rig = cable(poll_s=60)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.pass_time(2)
    rig.board.silent_modules.add(3)
    rig.pass_time(5)
    for name in ("t1", "t2", "t3"):
        rig.board.set_input(name, 33)
    rig.board.silent_modules.clear()
    rig.pass_time(1.6)
    assert [r.value for r in rig.io.view().inputs] == [33, 33, 33]


def test_one_lost_answer_is_not_missing_in_the_status():
    rig = cable()
    s = rig.session()
    rig.io.refresh(s)
    asked = len(rig.board.received)
    rig.io.refresh(s)
    for n in range(len(rig.board.received) - asked):
        rig = cable()
        s = rig.session()
        rig.io.refresh(s)
        rig.pass_time(0.1)
        rig.io._inputs.clear()
        rig.board.faults[len(rig.board.received) + n] = "lost_reply"
        assert None not in {r.value for r in rig.io.refresh(s).inputs}, n


def test_what_a_module_refuses_does_not_stop_the_others():
    rig = cable()
    rig.board.refuses["03 03 00 14 00 01"] = "2"                # t1
    s = rig.session()
    rig.io.refresh(s)
    assert [r.value is None for r in rig.io.view().inputs] == [True, False, False]


def test_the_timers_are_tried_on_all_modules():
    rig = cable(keepalive="any")
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    readings = rig.io.check_timer(s, 2.5)
    assert {readings[name].value for name in ("k1", "heater")} == {"off"}
    assert rig.io.view().controller == s and not rig.io.errors()


# ---- connecting ---------------------------------------------------------------------------------------------------
def test_connecting_while_a_module_is_dead():
    rig = cable()
    rig.board.silent_modules.add(3)
    s = rig.session()
    assert rig.io.set(s, "heater", "on").output.value == "on"
    rig = cable()
    rig.board.silent_modules.add(1)
    s = rig.session()
    with pytest.raises(SafeStateError, match="k1 was not set to off: no reply"):        # who knows how it is
        rig.io.set(s, "heater", "on")
    assert rig.io.read(s, "heater").value == "off"


def test_the_module_that_says_who_it_is_has_to_be_there():
    """Nothing but the question who it is goes out before the answer: it may be another cable."""
    rig = cable(identify=IDENTITY)
    rig.board.silent_modules.add(1)
    s = rig.session()
    with pytest.raises(DsoError, match="device id 1"):
        rig.io.set(s, "heater", "on")
    assert set(rig.board.received) == {"01 03 00 64 00 01"}


# ---- each module has a timer of its own ---------------------------------------------------------------------------
HORN = {"horn": {"coil": 0, "device_id": 4, "safe": "off", "readback": "none"}}


@pytest.mark.parametrize("dead", [set(), {3}, {3, 5}])
@pytest.mark.parametrize("changes", [
    {}, {"poll_s": 5}, {"timeout_s": 1}, {"timeout_s": 1, "poll_s": 5}, {"connection": "modbus-tcp"},
    {"outputs": outputs(k1={"settle_ms": 3000})}, {"outputs": {**outputs(), **HORN}},
], ids=["plain", "poll_s 5", "timeout_s 1", "both", "tcp", "settle_ms", "blind"])
def test_every_module_hears_something_in_time(changes, dead):
    changes = {"inputs": {**yaml.safe_load(CABLE)["inputs"], "p": {"register": 0, "device_id": 5}}, **changes}
    rig = cable(keepalive="any", **changes)
    quiet = Quiet(rig)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    if "horn" in rig.profile.outputs:
        rig.io.set(s, "horn", "on")
    rig.board.silent_modules |= dead
    quiet.last.clear()
    quiet.longest.clear()
    rig.pass_time(3)
    rig.io.set(s, "k1", "on")
    for value in range(5):
        rig.io.set(s, "k5", value)
        rig.pass_time(3)
    assert rig.board.outputs["heater"] == rig.board.outputs["k1"] == "on" and rig.io.view().controller == s
    assert rig.board.outputs.get("horn", "on") == "on"
    there = {module: longest for module, longest in quiet.longest.items() if module not in dead}
    timeout, reply = rig.profile.settings.timeout_s, rig.profile.settings.reply_timeout_ms / 1000
    assert set(there) >= {1, 2} and max(there.values()) < timeout / 4 + len(dead) * reply + 0.1 < timeout, there


def test_a_module_that_cannot_be_read_at_all_is_no_error():
    """Any answer will do, a refusal too."""
    rig = cable(outputs={**outputs(), **HORN})
    rig.board.refuses["04 01 00 00 00 01"] = "1"
    s = rig.session()
    rig.io.set(s, "horn", "on")
    rig.pass_time(20)
    assert rig.board.outputs["horn"] == "on" and rig.io.view().controller == s and not rig.io.errors()


# ---- how often at least -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("changes, least", [
    ({}, 1), ({"min_poll_hz": 4}, 4), ({"min_poll_hz": 4, "connection": "modbus-tcp"}, 4), ({"min_poll_hz": 20}, 20),
    ({"min_poll_hz": 0.05}, 1), ({"min_poll_hz": 0.05, "timeout_s": 10}, 0.2), ({"timeout_s": 10}, 1),
    ({"min_poll_hz": 0.05, "timeout_s": 10, "keepalive": "any"}, 0.4), ({"min_poll_hz": 4, "keepalive": "any"}, 4),
], ids=str)
def test_the_least_poll_rate_holds_for_every_module(changes, least):
    """Also while an output settles, and if everything is read only once a minute. `timeout_s` may ask for more."""
    rig = cable(poll_s=60, outputs=outputs(k1={"settle_ms": 3000}), **changes)
    quiet = Quiet(rig)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.pass_time(2)
    quiet.last.clear()
    quiet.longest.clear()
    asked, since = len(rig.board.received), rig.clock.now
    rig.pass_time(20)
    seconds = rig.clock.now - since
    for module in (1, 2, 3):
        times = sum(line.startswith(f"{module:02X}") for line in rig.board.received[asked:])
        assert least * seconds * 0.95 <= times <= least * seconds * 1.1 + 4, (module, times)
    rig.io.set(s, "k1", "on")
    assert set(quiet.longest) == {1, 2, 3} and max(quiet.longest.values()) <= 1 / least + 0.06, quiet.longest


def test_a_single_module_is_asked_as_often():
    rig = Rig(MODULE, keepalive=None, poll_s=60, min_poll_hz=5)
    rig.session()
    rig.pass_time(3)
    asked = len(rig.board.received)
    rig.pass_time(10)
    assert 48 <= len(rig.board.received) - asked <= 52


# ---- at every moment ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("at", range(0, 45, 5))
@pytest.mark.parametrize("module", [1, 2, 3])
def test_a_module_that_dies_at_any_moment(module, at):
    """And, soon after it, one other fault, with a program that goes on as if nothing had happened."""
    for n in range(at, at + 5):
        for keepalive in (None, "any"):
            for fault in (None, *(f for f in FAULTS if f != "hang")):
                rig = cable(keepalive=keepalive)

                def before(count: int, _line: str, rig: Rig = rig, n: int = n) -> None:
                    if count == n:
                        rig.board.silent_modules.add(module)
                rig.board.before = before
                if fault is not None:
                    rig.board.faults[n + 2] = fault
                s = rig.session()
                for name in ("k1", "heater", "k2"):
                    try:
                        done = rig.io.set(s, name, "on")
                        assert rig.board.outputs[name] == "on" or fault in ("ignored", "restart", "cable"), (n, fault, name)
                        rig.io.acknowledge(s, done.serial)
                    except DsoError:
                        pass
                rig.pass_time(2)
                rig.io.safe_state("bench")
                rig.pass_time(4)
                there = {name: value for name, value in rig.board.outputs.items()
                         if rig.board.language.module(name) != module}
                assert set(there.values()) <= {"off", 0.0}, (n, keepalive, fault, there)
                still_on = {name for name, value in rig.board.outputs.items() if value not in ("off", 0.0)}
                assert still_on <= {o.channel for o in rig.io.view().outputs if o.state != "safe"}, (n, keepalive, fault)
