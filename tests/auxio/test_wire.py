"""What the service says about a board arrives as it was sent."""
from __future__ import annotations

import json

from metrideck.auxio.types import ErrorEntry, IoStop, IoView, Lock, OutputView, Reading, SetResult
from metrideck.auxio.wire import errors_from, readings_from, set_from, stop_from, view_from
from metrideck.drivers.protocols import SafeStateResult
from metrideck.outputs.wire import to_wire

ERROR = ErrorEntry(1.5, "fan", "fan = 40", "FAN 40", "~O", "no reply", 3, 2.5)
OUTPUTS = (OutputView("dut_power", "away", "on", "on", "off", responsible="script", responsible_pid=7),
           OutputView("fan", "unknown", None, 40.0, 100.0, unit="%", when="now"))
VIEW = IoView(instrument="fixture", model="bench-fixture", incarnation="ab", seq=3, latched=True, stop_revision=2,
              controller="ab-1", controller_name="script", controller_pid=7, contact="lost", lost_since=12.25,
              goes_safe_by_itself=True, timeout_s=2.0, outputs=OUTPUTS,
              inputs=(Reading("t_board", 23.5, "°C", at=9.0), Reading("lid", None, fault="stale")),
              actions=("move",), last_error=ERROR, error_count=3, note="No contact since 12:00:00.",
              lock=Lock("Pat", 11.5))
EMPTY = IoView(instrument="fixture", model="bench-fixture", incarnation="ab", seq=1, latched=False, stop_revision=0,
               controller=None, controller_name=None, controller_pid=0, contact="closed", lost_since=None,
               goes_safe_by_itself=False, timeout_s=2.0, outputs=(), inputs=(), actions=(), last_error=None,
               error_count=0, note="")


def over(obj):
    return json.loads(json.dumps(to_wire(obj)))


def test_everything_arrives_as_it_was_sent():
    assert view_from(over(VIEW)) == VIEW
    assert view_from(over(EMPTY)) == EMPTY
    result = SetResult(4, OUTPUTS[0], VIEW)
    assert set_from(over(result)) == result
    assert errors_from(over([ERROR])) == [ERROR]
    readings = {"t_board": Reading("t_board", None, "°C", "open", 9.0), "lid": Reading("lid", "closed")}
    assert readings_from({name: over(r) for name, r in readings.items()}) == readings


def test_a_newer_service_may_say_more():
    assert view_from({**over(VIEW), "colour": "red"}) == VIEW


def test_a_safe_state_arrives_as_it_was_sent():
    stop = IoStop(2, (SafeStateResult("dut_power", "confirmed", "reads off"),
                      SafeStateResult("fan", "failed", "no contact")), "script", 12.5, "disk full")
    assert stop_from(over(stop), ["dut_power", "fan"]) == stop


def test_an_unusable_answer_to_a_safe_state_confirms_nothing():
    good = over(IoStop(2, (SafeStateResult("dut_power", "confirmed", ""), SafeStateResult("fan", "confirmed", "")), "s", 1.0))
    for bad in (None, [], {}, {**good, "results": None}, {**good, "results": good["results"][:1]},
                {**good, "revision": "2"}, {**good, "results": [{"channel": "fan", "outcome": "fine"}] * 2}):
        stop = stop_from(bad, ["dut_power", "fan"])
        assert [(r.channel, r.outcome) for r in stop.results] == [("dut_power", "failed"), ("fan", "failed")], bad
