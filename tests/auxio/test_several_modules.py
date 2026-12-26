"""Several Modbus modules on one cable are one board to a program. One that is dead takes no other with it."""
from __future__ import annotations

import collections
import itertools

import pytest
import yaml

from metrideck.auxio.sim import FAULTS
from metrideck.errors import ControlEnded, DsoError, ExchangeFailed, SafeStateError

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
    assert went_off(rig, "heater") - before < 0.6 and rig.clock.now - before < 1.4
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
    assert rig.clock.now - before < 1.4


def test_a_dead_module_with_one_output():
    """No more than the two questions that it takes to know that it is dead."""
    rig = cable(outputs={name: out for name, out in outputs().items() if name in ("k1", "heater")})
    rig.io.set(rig.session(), "heater", "on")
    rig.board.silent_modules.add(1)
    before = rig.clock.now
    rig.io.safe_state("bench")
    assert rig.clock.now - before < 1.4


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
    assert len(times) == 5 and max(times) - min(times) < 0.35         # (four of them on one module, 0.1 s apart)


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
    Its timer has run out, and it cannot say so. (Nor could it after a shorter time: it may have restarted.)"""
    for phase, dead, out in itertools.product(range(10), (0.1, 0.4, 0.7), (0.2, 0.8, 1.0, 1.2, 1.4)):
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
        assert rig.io.view().controller is None, (phase, dead, out)
        assert rig.board.outputs["heater"] == rig.board.outputs["horn"] == "off", (phase, dead, out)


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
    {"outputs": outputs(k1={"settle_ms": 3000})}, {"outputs": {**outputs(), **HORN}}, {"min_poll_ms": 500},
    {"min_poll_ms": 400, "poll_s": 0.05},
], ids=["plain", "poll_s 5", "timeout_s 1", "both", "tcp", "settle_ms", "blind", "slow", "slow, much to read"])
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


# ---- not more often than a module can take ------------------------------------------------------------------------
class Pace(Quiet):
    """The shortest time between two messages to each module, too, and how many there were."""

    def __init__(self, rig: Rig) -> None:
        super().__init__(rig)
        self.shortest, self.count = {}, {}

    def __call__(self, n: int, line: str) -> None:
        module = int(line[:2], 16)
        gap = self.rig.clock.now - self.last.get(module, float("-inf"))
        self.shortest[module] = min(self.shortest.get(module, gap), gap)
        self.count[module] = self.count.get(module, 0) + 1
        super().__call__(n, line)

    def again(self) -> None:
        self.last, self.longest, self.shortest, self.count = {}, {}, {}, {}


def use_it(rig: Rig) -> None:
    """Whatever may be asked of a board, one thing right after the other, and some of it goes wrong."""
    s = rig.session()
    rig.io.set(s, "heater", "on")
    for value in (10, 20):
        rig.io.set(s, "k5", value)
        rig.io.read(s, "t1")
    rig.board.faults[len(rig.board.received) + 1] = "lost_reply"
    rig.board.faults[len(rig.board.received) + 6] = "garbled_reply"
    rig.io.refresh(s)
    rig.pass_time(3)
    rig.board.unplug(0.1)
    rig.pass_time(3)
    rig.io.safe_state("bench")
    rig.io.rearm(s, rig.io.view().stop_revision)
    rig.io.set(s, "k1", "on")
    rig.board.silent_modules.add(3)
    rig.pass_time(5)
    rig.io.end_session(s, clean=False)
    assert set(rig.board.outputs.values()) == {"off", 0.0}


@pytest.mark.parametrize("changes, least", [
    ({}, 0.1), ({"min_poll_ms": 400}, 0.4), ({"min_poll_ms": 400, "keepalive": "any"}, 0.4),
    ({"min_poll_ms": 400, "connection": "modbus-tcp"}, 0.4), ({"min_poll_ms": 500, "keepalive": "any"}, 0.5),
    ({"min_poll_ms": 400, "identify": IDENTITY}, 0.4),
], ids=str)
def test_no_module_is_asked_more_often_than_it_can_take(changes, least):
    """Not by a command, a second attempt, a new connection or a Safe State either."""
    rig = cable(poll_s=0.05, **changes)
    pace = Pace(rig)
    use_it(rig)
    assert set(pace.shortest) == {1, 2, 3} and min(pace.shortest.values()) >= least - 1e-6, pace.shortest


def test_without_a_pause():
    rig = cable(poll_s=0.05, min_poll_ms=0)
    pace = Pace(rig)
    use_it(rig)
    assert max(pace.shortest.values()) < 0.05


def test_a_single_module_is_not_asked_more_often_either():
    """Here the link itself asks a second time."""
    rig = Rig(MODULE, poll_s=0.05, min_poll_ms=400)
    pace = Pace(rig)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for n in range(3, 30, 4):
        rig.board.faults[len(rig.board.received) + n] = "garbled_reply"
    rig.pass_time(15)
    rig.io.safe_state("bench")
    assert rig.board.outputs["dut_power"] == "off" and min(pace.shortest.values()) >= 0.4 - 1e-6
    assert pace.count[1] >= 0.8 * rig.clock.now / 0.4                   # and as often as that allows


def test_while_one_module_waits_the_others_are_asked():
    """The pause is one for each module: together they are read as fast as the slowest of them."""
    rig = cable(poll_s=0.05, min_poll_ms=400)
    rig.session()
    rig.pass_time(3)
    pace = Pace(rig)
    rig.pass_time(20)
    # (module 1 has five things to read, module 2 one, module 3 three)
    assert pace.count[1] >= 45 and pace.count[3] >= 0.9 * pace.count[1] * 3 / 5, pace.count


@pytest.mark.parametrize("min_poll_ms", [400, 500])
@pytest.mark.parametrize("lost", [None, "lost_reply", "lost_command"])
def test_its_timer_goes_on_with_such_a_module(min_poll_ms, lost):
    rig = cable(keepalive="any", min_poll_ms=min_poll_ms)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    for n in range(5, 100, 9) if lost else ():
        rig.board.faults[len(rig.board.received) + n] = lost
    rig.pass_time(40)
    assert rig.board.outputs["k1"] == rig.board.outputs["heater"] == "on" and rig.io.view().controller == s


def test_what_is_on_goes_off_first():
    """With such a pause it takes a while until the last output of a module has had its turn."""
    rig = cable(min_poll_ms=400)
    s = rig.session()
    rig.io.set(s, "k4", "on")
    before = rig.clock.now
    rig.io.safe_state("bench")
    assert rig.board.outputs["k4"] == "off" and went_off(rig, "k4") - before <= 0.4 + 0.01
    assert {o.state for o in rig.io.view().outputs} == {"safe"}


def test_many_values_of_such_a_module_do_not_look_old():
    many = {f"t{n}": {"register": 10 * n, "device_id": 3} for n in range(1, 26)}
    rig = cable(min_poll_ms=400, inputs=many)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.pass_time(25)
    for _ in range(40):
        rig.pass_time(0.5)
        assert {r.fault for r in rig.io.view().inputs} == {None}


def test_what_is_on_its_way_when_a_module_is_to_be_left_alone():
    """Somebody looks at the board, and it is time for that, just while a message goes out. That starts its timer once more:
    only from then on does the module have to be left alone."""
    rig = cable(keepalive="any")
    rig.io.set(rig.session(), "k1", "on")
    module, on_its_way = rig.io._board.module("k1"), []

    def before(_n: int, line: str) -> None:
        if line.startswith("01") and not on_its_way:
            on_its_way.append(rig.clock.now)
            module.leave_alone(5.0)
    rig.board.before = before
    rig.pass_time(3)
    assert on_its_way and module.left_alone(rig.clock.now) and module.quiet_until == pytest.approx(on_its_way[0] + 5.0)
    assert rig.board.outputs["k1"] == "off"                     # (nothing else was sent to it)


@pytest.mark.parametrize("fault", ["lost_reply", "lost_command", "late_reply"])
@pytest.mark.parametrize("n", range(24))
@pytest.mark.parametrize("connection", ["modbus-rtu", "modbus-tcp"])
def test_one_bad_reply_with_the_longest_reply_time(connection, n, fault):
    """Another module may have its turn in between, and need as long."""
    rig = cable(timeout_s=0.5, reply_timeout_ms=125, connection=connection)
    rig.board.delay = 0.026
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.pass_time(3)
    rig.board.faults[len(rig.board.received) + n] = fault
    rig.pass_time(3)
    assert rig.board.outputs["k1"] == "on" and rig.io.view().controller == s, rig.io.view().note


@pytest.mark.parametrize("addresses", [1, 3, 4])
@pytest.mark.parametrize("module", [1, 3, 6])
@pytest.mark.parametrize("nth", range(3))
def test_signs_of_life_do_not_take_the_turn_of_an_output(nth, module, addresses):
    """The longest pause that is allowed: each of its messages is a sign of life. If the output could not be read once, the
    next one asks for the output, and not for the first address the module has."""
    rig = Rig(MODULE, connection="modbus-tcp", identify=None, actions=None, timeout_s=20, min_poll_ms=5000,
              outputs={f"k{d}": {"register": 100, "safe": 0, "min": 0, "max": 9, "device_id": d} for d in range(1, 7)},
              inputs={f"t{d}{n}": {"coil": 10 * n, "device_id": d} for d in range(1, 7)
                      for n in range(1 if d == module else addresses)})
    s = rig.session()
    for name in rig.profile.outputs:
        rig.io.set(s, name, 5)
    rig.pass_time(60)
    left = nth

    def before(n: int, line: str) -> None:
        nonlocal left
        if line.startswith(f"0{module} 03"):
            if left == 0:
                rig.board.faults[n] = "garbled_reply"
            left -= 1
    rig.board.before = before
    rig.pass_time(120)
    assert left < 0 and rig.io.view().controller == s and set(rig.board.outputs.values()) == {5}, rig.io.view().note


@pytest.mark.parametrize("modules", [1, 2])
@pytest.mark.parametrize("nth", [None, *range(9)])
def test_right_after_the_first_command_a_long_round_is_not_too_long(nth, modules):
    """Seven addresses with 2 s between them: nobody can have read them all within `stale_s`, and how long it takes is not
    known before that has been done once. No reading is too old because of that, and one lost message is nothing."""
    outs = {f"k{d}{n}": {"coil": 10 * n, "safe": "off", "device_id": d} for d in range(1, modules + 1) for n in range(7)}
    rig = Rig(MODULE, identify=None, actions=None, inputs=None, timeout_s=8, min_poll_ms=2000, outputs=outs)
    s = rig.session()
    for name in outs:
        rig.io.set(s, name, "on")
    if nth is not None:
        rig.board.faults[len(rig.board.received) + nth] = "lost_reply"
    begun, old = rig.clock.now, []
    while rig.clock.now < begun + 60:
        rig.pass_time(1)
        old += [out.spec.name for out in rig.io._outs.values() if out.away_since is not None]
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}, rig.io.view().note
    assert nth is not None or not old, old


@pytest.mark.parametrize("connection", ["modbus-rtu", "modbus-tcp"])
@pytest.mark.parametrize("nth", range(12))
def test_a_module_that_missed_two_questions_is_asked_again_before_its_time_is_over(nth, connection):
    """The others can be asked all the time, and a round of that is long. That is no reason to forget it."""
    outs = {f"k{d}": {"coil": 0, "safe": "off", "device_id": d} for d in (1, 2, 3)}
    rig = Rig(MODULE, connection=connection, keepalive=None, identify=None, actions=None, min_poll_ms=0, reply_timeout_ms=250, outputs=outs,
              inputs={f"t{d}{n}": {"register": 10 * n, "device_id": d} for d in (1, 2, 3) for n in range(4)})
    rig.board.delay, s, asked = 0.08, rig.session(), 0
    for name in outs:
        rig.io.set(s, name, "on")
    rig.pass_time(5)

    def before(n: int, line: str) -> None:
        nonlocal asked
        if line.startswith("02"):
            asked += 1
            if asked in (nth, nth + 1):
                rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    rig.pass_time(12)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}, rig.io.view().note


@pytest.mark.parametrize("lost", ["lost_reply", "lost_command"])
@pytest.mark.parametrize("n", range(24))
def test_a_round_that_is_cut_short_does_not_make_the_next_one_too_long(n, lost):
    """A round takes 6 s here. If a module does not answer once, it is not asked for the rest of it, and it is over soon: that
    says nothing about how old a reading may be."""
    many = {f"t{n}": {"register": 20 * n, "device_id": 1} for n in range(5, 12)}
    rig = cable(min_poll_ms=500, stale_s=0.5, inputs=many)
    s = rig.session()
    rig.io.set(s, "k5", 60)                                     # (read after four others of its module)
    rig.pass_time(20)
    rig.board.faults[len(rig.board.received) + n] = lost
    rig.pass_time(20)
    assert rig.board.outputs["k5"] == 60 and rig.io.view().controller == s, rig.io.view().note


@pytest.mark.parametrize("device", [1, 9])
def test_a_block_that_a_sign_of_life_splits_in_the_middle_of_a_round(device):
    """The round goes on with what is left to read, wherever that stands now: before the block, or behind it."""
    rig = cable(inputs={"t1": {"register": 30, "device_id": 3}, "t2": {"register": 31, "device_id": 3},
                        "t9": {"register": 0, "device_id": 9}})
    rig.board.highest_register = 30                             # t2 is not there
    rig.io._connected()
    between, polls = rig.io._between, rig.io._board.polls

    def and_the_sensors_are_asked(module, **how):
        if module.device == device:
            rig.io._between = between
            rig.io._poll(polls.index(("t1", "t2")))
        between(module, **how)
    rig.io._between = and_the_sensors_are_asked
    rig.io._board.module("t1").next_at = rig.clock.now + 0.05   # (so they are not the next ones by themselves)
    rig.io._poll_all(lambda _n: True)
    assert len(rig.io._board.polls) == len(polls) + 1
    assert {name for name, r in rig.io._inputs.items() if r.value is not None} == {"t1", "t9"}
    assert [out.name for out in rig.io._outs.values() if out.silent] == []


def test_a_safe_state_while_it_waits_to_connect_again(monkeypatch):
    """That is no failed attempt, and nothing to report."""
    from metrideck.auxio.worker import Worker

    rig = cable(min_poll_ms=400, identify=IDENTITY)             # (module 1 has to say who it is)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.board.unplug(0.1)
    with pytest.raises(DsoError):
        rig.io.read(s, "heater")                                # (another module, so that does not wait)
    errors, connected = len(rig.io.errors()), rig.board.connect
    with monkeypatch.context() as m:
        def connect():
            m.setattr(Worker, "urgent", True)
            return connected()
        m.setattr(rig.board, "connect", connect)
        rig.pass_time(0.25)
        assert Worker.urgent is True
    assert len(rig.io.errors()) == errors
    rig.io.safe_state("bench")
    assert rig.board.outputs["k1"] == "off" and not rig.io.away()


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


# ---- a module that hears, but cannot be heard ------------------------------------------------------------------------
RELAYS = {f"r{n}": {"coil": n, "device_id": 4, "safe": "off"} for n in range(16)}


@pytest.mark.parametrize("blocks", [1, 16])
@pytest.mark.parametrize("timeout_s", [2, 5])
def test_its_own_timer_gets_its_chance(timeout_s, blocks):
    """While others on the cable answer, there is contact. But whatever is sent to this one starts its timer again."""
    relays = {name: {**out, "coil": out["coil"] * (1 if blocks == 1 else 3)} for name, out in RELAYS.items()}
    rig = cable(outputs={**outputs(), **relays}, keepalive="any", timeout_s=timeout_s)
    s = rig.session()
    for name in ("heater", *relays):
        rig.io.set(s, name, "on")
    rig.pass_time(1)
    rig.board.mute_modules.add(4)
    begun = rig.clock.now
    rig.pass_time(2 * timeout_s + 0.6)
    assert {rig.board.outputs[name] for name in ("heater", *relays)} == {"off"}
    assert went_off(rig, "heater") - begun < timeout_s + 0.6                # the others do not wait for it
    rig.board.mute_modules.clear()
    rig.pass_time(9)                                                        # (each of them twice, 0.1 s apart)
    assert {o.state for o in rig.io.view().outputs} == {"safe"}


def test_a_safe_state_meanwhile_does_not_wait_either():
    rig = cable(outputs={**outputs(), **RELAYS}, keepalive="any", min_poll_ms=0)
    s = rig.session()
    rig.io.set(s, "r3", "on")
    rig.board.mute_modules.add(4)
    rig.pass_time(2.3)
    heard, before = [line for line in rig.board.received if line.startswith("04")], rig.clock.now
    note = rig.io.view().note
    assert "device id 4 does not answer" in note and "Nothing is sent to it until" in note
    results = {r.channel: r for r in rig.io.safe_state("somebody").results}
    assert rig.clock.now - before < 1 and results["k1"].outcome == results["heater"].outcome == "confirmed"
    assert results["r3"].outcome == "failed" and "goes safe by itself" in results["r3"].detail
    with pytest.raises(DsoError, match="goes safe by itself"):
        rig.io.read(rig.session("other"), "r3")
    rig.io.refresh(s)
    assert rig.clock.now - before < 2 and [line for line in rig.board.received if line.startswith("04")] == heard
    rig.pass_time(2)
    assert rig.board.outputs["r3"] == "off"
    assert len([line for line in rig.board.received if line.startswith("04")]) > len(heard)     # then it is asked again


def test_a_connection_that_breaks_does_not_wake_it():
    """The next one knows that it is to be left alone."""
    rig = cable(outputs={**outputs(), **RELAYS}, keepalive="any", timeout_s=5)
    rig.io.set(rig.session(), "r3", "on")
    rig.board.mute_modules.add(4)
    while "Nothing is sent to it" not in rig.io.view().note:
        rig.pass_time(0.1)
    heard = len([line for line in rig.board.received if line.startswith("04")])
    rig.board.unplug(0.1)
    rig.pass_time(1.0)
    assert rig.io.view().contact == "open" and "Nothing is sent to it" in rig.io.view().note
    assert len([line for line in rig.board.received if line.startswith("04")]) == heard


def test_one_without_anything_on_is_asked_on():
    rig = cable(outputs={**outputs(), **RELAYS}, keepalive="any")
    rig.io.set(rig.session(), "heater", "on")
    rig.board.mute_modules.add(4)
    asked = Quiet(rig)
    rig.pass_time(6)
    assert asked.longest[4] < 1.6                                           # (0.5 s for its answer, and 1 s)
    assert rig.board.outputs["heater"] == "on" and "Nothing is sent" not in rig.io.view().note


def test_once_its_timer_has_run_out_it_is_asked_every_second():
    """Whether it is back. Nothing on it can be on any more."""
    rig = cable(outputs={**outputs(), **RELAYS}, keepalive="any")
    rig.io.set(rig.session(), "r3", "on")
    rig.board.mute_modules.add(4)
    rig.pass_time(5.5)
    assert rig.board.outputs["r3"] == "off"
    asked = Quiet(rig)
    rig.pass_time(5)
    assert asked.longest[4] < 1.6


def test_a_module_that_was_repaired_while_nobody_used_the_board():
    rig = cable(min_poll_ms=0)
    rig.board.silent_modules.add(3)
    s = rig.session()
    rig.io.refresh(s)
    rig.pass_time(2.5)
    assert "device id 3 does not answer" in rig.io.view().note
    rig.io.end_session(s, clean=True)
    rig.pass_time(35)
    assert rig.io.view().contact == "closed"
    rig.board.silent_modules.clear()
    view = rig.io.refresh(rig.session("the next one"))
    assert not view.note and all(reading.fault is None for reading in view.inputs), view


# ---- channels that cannot be read together ---------------------------------------------------------------------------
SENSORS = {"inputs": {f"t{n}": {"register": n, "device_id": 3} for n in range(16)},
           "outputs": {"k1": {"coil": 0, "safe": "off"}, "heater": {"coil": 0, "device_id": 2, "safe": "off"}}}


@pytest.mark.parametrize("min_poll_ms", [100, 400, 500])
@pytest.mark.parametrize("keepalive", [None, "any"])
def test_a_long_block_with_one_address_too_many(keepalive, min_poll_ms):
    """Smaller and smaller parts, with the pause between two messages. That is no reason to lose contact with it, nor to
    forget the others."""
    rig = cable(**SENSORS, keepalive=keepalive, min_poll_ms=min_poll_ms)
    rig.board.highest_register = 14                             # (t15 is not there)
    s, quiet = rig.session(), Quiet(rig)
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    rig.pass_time(60)
    view = rig.io.view()
    assert view.controller == s and view.contact == "open" and not view.note
    assert rig.board.outputs["k1"] == rig.board.outputs["heater"] == "on"
    assert {r.channel for r in view.inputs if r.value is None} == {"t15"}
    assert max(quiet.longest.values()) < 1.1


def test_the_first_look_at_such_a_block_finds_all_the_others():
    rig = cable(**SENSORS)
    rig.board.highest_register = 14
    view = rig.io.refresh(rig.session())
    assert {r.channel for r in view.inputs if r.value is None} == {"t15"}


@pytest.mark.parametrize("bad", [2, 9, 14])
def test_a_sign_of_life_splits_another_block_while_a_question_waits(bad, monkeypatch):
    """Its number is not the same any more then: each block is read once in a round, all the same."""
    more = {f"u{n}": {"input_register": 2 * n, "device_id": 2} for n in range(2)}
    rig = cable(**{**SENSORS, "inputs": {**more, **SENSORS["inputs"]}}, keepalive="any", min_poll_ms=500, poll_s=60)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.pass_time(12)
    rig.board.highest_register = bad
    rig.pass_time(3)                                            # (a sign of life has found that out)
    heard, signs, sign_of_life = len(rig.board.received), collections.Counter(), rig.io._sign_of_life

    def sign(**besides) -> None:
        before = len(rig.board.received)
        sign_of_life(**besides)
        signs.update(rig.board.received[before:])
    monkeypatch.setattr(rig.io, "_sign_of_life", sign)
    view = rig.io.refresh(rig.session("other"))
    questions = collections.Counter(line for line in rig.board.received[heard:] if line.startswith("02 04"))
    in_rounds = {count - signs[line] for line, count in questions.items()}
    assert signs and len(questions) == 2 and len(in_rounds) == 1 and in_rounds != {0}, (questions, signs)
    assert {r.channel for r in view.inputs if r.value is None} == {f"t{n}" for n in range(bad + 1, 16)}


def test_after_a_break_it_still_knows_what_can_be_read_together():
    rig = cable(**SENSORS, min_poll_ms=400)
    rig.board.highest_register = 14
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.pass_time(20)
    polls = rig.io._board.polls
    rig.board.unplug(0.2)
    rig.pass_time(5)
    assert rig.io._board.polls == polls and rig.io.view().controller == s


def test_after_a_rest_nothing_is_known_any_more():
    """Nobody has needed the board for a while: somebody may have changed it."""
    rig = cable(**SENSORS)
    rig.board.highest_register, rig.board.silent_modules = 14, {2}
    s = rig.session()
    whole = rig.io._connect().polls
    rig.pass_time(10)
    assert rig.io._board.polls != whole and rig.io._board.module("heater").silent
    rig.io.end_session(s, clean=True)
    rig.pass_time(40)
    assert rig.io.view().contact == "closed"
    rig.board.highest_register, rig.board.silent_modules = None, set()
    assert rig.io.read(rig.session("other"), "k1").value == "off"
    assert not rig.io._board.module("heater").silent and not rig.io.view().note
    rig.pass_time(3)
    assert rig.io._board.polls == whole


# ---- a round that takes long -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("keepalive", [None, "any"])
def test_what_has_to_go_off_does_not_wait_for_the_end_of_a_round(keepalive):
    """Forty values, 0.4 s apart: reading them all takes 16 s. Meanwhile the module of an output dies."""
    many = {f"t{n}": {"register": 10 * n, "device_id": 3} for n in range(40)}
    rig = cable(inputs=many, min_poll_ms=400, keepalive=keepalive)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    rig.pass_time(25)
    rig.board.silent_modules.add(1)
    died = rig.clock.now
    rig.pass_time(4)
    assert rig.board.outputs["heater"] == "off" and went_off(rig, "heater") - died < rig.profile.settings.timeout_s + 0.9


@pytest.mark.parametrize("keepalive", [None, "any"])
def test_nor_does_what_has_changed_by_itself(keepalive):
    many = {f"t{n}": {"register": 10 * n, "device_id": 3} for n in range(40)}
    rig = cable(inputs=many, min_poll_ms=400, keepalive=keepalive)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "heater", "on")
    rig.pass_time(25)
    rig.board.stuck["k1"] = "off"
    rig.board.change("k1", "off")
    begun = rig.clock.now
    rig.pass_time(45)
    assert rig.board.outputs["heater"] == "off" and "k1 reads off although it was set to on" in rig.io.view().note
    assert went_off(rig, "heater") - begun < 34                     # (it is read twice, once in each round)


def test_the_check_of_the_timer_only_looks():
    """One module has switched off by itself, the other has no timer. That is what it says, however often the first one is
    read until everything else has been."""
    many = {f"t{n}": {"register": 10 * n, "device_id": 1} for n in range(12)}
    coils = {f"k{n}": {"coil": 100 + 8 * n, "safe": "off"} for n in range(1, 4)}
    rig = cable(outputs={**coils, "heater": {"coil": 0, "device_id": 2, "safe": "off"}}, inputs=many, min_poll_ms=400,
                keepalive="any")
    starts = rig.board.sign_of_life
    rig.board.sign_of_life = lambda seconds=None, module=0: starts(seconds, module=module) if module == 2 else None
    s = rig.session()
    for name in (*coils, "heater"):
        rig.io.set(s, name, "on")
    readings = rig.io.check_timer(s, 3)
    assert {name: readings[name].value for name in (*coils, "heater")} == {**dict.fromkeys(coils, "on"), "heater": "off"}
    assert set(rig.board.outputs.values()) == {"off"}           # in the end


def test_a_module_that_comes_back_is_read_before_the_round_is_over():
    """It has missed a few questions while others are read for a long time. Its outputs were on all along."""
    many = {f"t{n}": {"register": 10 * n, "device_id": 3} for n in range(40)}
    rig = cable(inputs=many, min_poll_ms=400, timeout_s=5)
    s = rig.session()
    rig.io.set(s, "k1", "on")
    rig.io.set(s, "k3", "on")
    rig.pass_time(25)
    begun = rig.clock.now

    def before(_n: int, _line: str) -> None:
        rig.board.silent_modules = {1} if rig.clock.now < begun + 1.5 else set()
    rig.board.before = before
    rig.pass_time(20)
    assert not rig.board.silent_modules and rig.io._board.module("k1").misses == 0
    assert rig.board.outputs["k1"] == rig.board.outputs["k3"] == "on" and rig.io.view().controller == s


# ---- a module that cannot be heard, and a connection that breaks -----------------------------------------------------
@pytest.mark.parametrize("after", [0.0, 2.8])
def test_who_are_you_is_a_message_too(after):
    """The module that says who the board is cannot be heard, or could not until a moment ago, and the connection breaks
    again and again. Each new one begins with that question, and would start its timer anew."""
    rig = cable(identify=IDENTITY, keepalive="any", timeout_s=5)
    rig.io.set(rig.session(), "k1", "on")
    rig.pass_time(3)
    rig.board.mute_modules.add(1)
    begun = rig.clock.now
    rig.pass_time(after or 5.5)
    if after:
        rig.board.mute_modules.clear()
        begun = rig.clock.now                   # (it is heard once more)

    def before(_n: int, line: str) -> None:
        if not line.startswith("01 03 00 64"):
            for stream in rig.board._streams:
                stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")
    rig.board.before = before
    rig.pass_time(15)
    assert rig.board.outputs["k1"] == "off" and went_off(rig, "k1") - begun < 10.6
    rig.board.before = None
    rig.board.mute_modules.clear()
    rig.pass_time(8)
    assert {o.state for o in rig.io.view().outputs} == {"safe"}


def test_nothing_is_asked_a_second_time_while_something_more_urgent_waits(monkeypatch):
    """The answer would be waited for once more, and a Safe State with it."""
    from metrideck.auxio.worker import Worker

    rig = Rig(MODULE)
    rig.io.refresh(rig.session())
    assert rig.io._board.may_repeat()
    monkeypatch.setattr(Worker, "urgent", True)
    assert not rig.io._board.may_repeat()
