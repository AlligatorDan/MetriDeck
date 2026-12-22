"""Thirteenth review (Z3, Z4, Z6): the seconds after an OFF, and which unit answers.

* For `_OFF_HOLDS_S` after a confirmed OFF one reply is never enough, also not one that says what was known already: an
  output that came on again would be hidden by a single wrong "OFF". And nothing is set on it before it was looked at.
* What counts is when an output was first heard to be on again, not when a second reply agreed: a slow or lost one in
  between must not run out the time. It is owed, on record, from that first reply.
* Which unit answers is asked until two replies agree, every time a connection is opened: one reply that says what was
  expected is no better than any other."""
from __future__ import annotations

import pytest

from metrideck.errors import DsoError, InstrumentMismatch, ScopeTimeout
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import OutputEngine

from .test_acknowledged import Raw
from .test_control_and_ends import _catch
from .test_engine import Bench

ON1, OFF1, OFF2, STATE = "OUTPut CH1,ON", "OUTPut CH1,OFF", "OUTPut CH2,OFF", "SYSTem:STATus?"
HOLDS = engine_module._OFF_HOLDS_S


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _off_and_on_again(b, after: float) -> str:
    """CH1 is switched off, confirmed, and comes on again `after` seconds later."""
    a = b.session("A")
    b.engine.apply(a, b.engine.auth(a), "CH1", on=True)
    b.engine.apply(a, None, "CH1", on=False)
    b.clock.sleep(after)
    b.sim.press("CH1", True)
    return a


def _asked(b, cmd: str, what) -> int:
    before = b.writes(cmd)
    what()
    return b.writes(cmd) - before


# ---- Z6 --------------------------------------------------------------------------------------------------------------
def test_one_false_off_does_not_hide_an_output_that_came_on_again(bench):
    a = _off_and_on_again(bench, 1.0)
    bench.sim.reply(STATE, "0x0000")
    bench.engine.status(a, measure=False)               # the only look in that time
    bench.clock.sleep(HOLDS)
    bench.engine.status(a, measure=False)
    assert bench.sim.on_history("CH1") == [True, False, True, False]


def test_no_setting_reaches_an_output_that_came_on_again_unseen(bench):
    """Nobody has looked since its OFF, and only its voltage is asked for."""
    a = _off_and_on_again(bench, 1.0)
    live = []
    bench.sim.hook = lambda cmd, _conn: live.append(cmd) if cmd.startswith("CH1:VOLTage ") and bench.sim.is_on("CH1") \
        else None
    refused = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30))
    bench.engine.status(a, measure=False)
    assert isinstance(refused, DsoError) and not live
    assert bench.sim.setting("CH1")[0] == 5 and bench.sim.on_history("CH1") == [True, False, True, False]


def test_after_that_time_a_look_asks_once_again(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    assert _asked(bench, STATE, lambda: bench.engine.status(a, measure=False)) == 2
    bench.clock.sleep(HOLDS)
    assert _asked(bench, STATE, lambda: bench.engine.status(a, measure=False)) == 1


def test_a_setting_of_an_output_that_stayed_off_is_made(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    assert bench.engine.apply(a, bench.auth(a), "CH1", volts=30).output.v_set == 30


# ---- Z4 --------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("second", ["slow", "lost"])
def test_an_on_heard_in_time_counts_however_long_the_second_reply_takes(bench, second):
    a = _off_and_on_again(bench, HOLDS - 0.2)
    asked = []

    def hook(cmd, _conn):
        if cmd == STATE:
            asked.append(cmd)
            if len(asked) == 2:
                bench.clock.sleep(1)
                if second == "lost":
                    bench.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
    bench.sim.hook = hook
    bench.engine.status(a, measure=False)
    bench.engine.status(a, measure=False)
    assert len(asked) > 2 and bench.sim.on_history("CH1") == [True, False, True, False]


def test_it_is_on_record_before_it_is_asked_again():
    """The service dies at the second question: the one that is started again knows of it."""
    b = Raw()
    try:
        a = _off_and_on_again(b, 1.0)
        assert b.records[-1] == []
        seen = []
        b.sim.hook = lambda cmd, _conn: seen.append(list(b.records[-1])) if cmd == STATE else None
        b.engine.status(a, measure=False)
        assert seen[0] == [] and [(r["channel"], r["needs_off"]) for r in seen[1]] == [("CH1", True)]
    finally:
        b.engine.close()


def test_one_false_on_after_its_off_sends_nothing_and_leaves_nothing_owed(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    for _ in range(engine_module._AGAIN_AT_MOST + 1):       # (nor does it use up how often OFF is sent again)
        bench.sim.reply(STATE, "0x0010")
        assert _asked(bench, OFF1, lambda: bench.engine.status(a, measure=False)) == 0
        assert not bench.engine.view().output("CH1").needs_off
    bench.sim.press("CH1", True)
    bench.engine.status(a, measure=False)
    bench.engine.status(a, measure=False)
    assert not bench.sim.is_on("CH1")


def test_nor_does_it_stop_the_change_it_came_in(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    bench.sim.reply(STATE, "0x0010")
    assert bench.engine.apply(a, bench.auth(a), "CH1", volts=6, amps=0.5).output.v_set == 6


# ---- Z3 --------------------------------------------------------------------------------------------------------------
def test_one_reply_with_the_right_identity_does_not_let_an_on_go_to_another_unit(bench):
    a = bench.session("A")
    bench.engine.status(a)
    right = bench.sim.idn
    bench.engine.link.drop("the cable")
    bench.sim.replace_unit(serial="SIM-009")
    bench.sim.reply("*IDN?", right)
    with pytest.raises(InstrumentMismatch):
        bench.on(a)
    assert not bench.writes(ON1) and not bench.sim.is_on("CH1")


def test_nor_at_the_first_connection_of_a_restarted_service(bench):
    right = bench.sim.idn
    bench.sim.replace_unit(serial="SIM-009")
    e = OutputEngine(bench.engine.profile, bench.sim.connect, instrument_id="again", clock=bench.clock,
                     sleep=bench.clock.sleep, expected_identity=right)
    try:
        a = e.open_session("A")
        bench.sim.reply("*IDN?", right)
        with pytest.raises(InstrumentMismatch):
            e.apply(a, e.auth(a), "CH1", on=True)
        assert not bench.writes(ON1)
    finally:
        e.close()


def test_one_wrong_identity_does_not_refuse_the_right_unit(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.engine.link.drop("the cable")
    bench.sim.reply("*IDN?", bench.sim.idn.replace("SIM-001", "SIM-009"))
    assert bench.on(a).output.state == "on"
