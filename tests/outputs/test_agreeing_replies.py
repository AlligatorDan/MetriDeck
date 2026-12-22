"""Twelfth review (Y2, Y3), and the user's decision on it: one reply may be wrong and look right. Whatever an ON or a
finished OFF depends on (a state, a setting, a load's mode, which instrument it is) is asked until two replies in a row
say the same. A look that finds everything as it was goes on asking once.

What the instrument really does is judged from the simulator, never from the engine."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, StaleDecision, UncertainExecution, VerificationFailed
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.link import ASKED_AT_MOST
from metrideck.outputs.profile import compiled

from .test_control_and_ends import _catch
from .test_engine import Bench

ON, OFF, STATE = "OUTPut CH1,ON", "OUTPut CH1,OFF", "SYSTem:STATus?"
VOLTS, AMPS = "CH1:VOLTage?", "CH1:CURRent?"
LOAD_ON, LOAD_STATE = ":SOURce:INPut:STATe 1", ":SOURce:INPut:STATe?"


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


@pytest.fixture
def load():
    b = Bench("siglent-sdl1020x")
    yield b
    b.engine.close()


def _when(b, cmd: str, action) -> None:
    """Once, just before `cmd` is carried out."""
    b.at(cmd, action)


def _wrong(b, query: str, reply: str, after: int = 0) -> None:
    """One reply to `query` is wrong: the next one, or the one `after` that many."""
    left = [after]
    before = b.sim.hook

    def hook(cmd: str, conn) -> None:
        if before is not None:
            before(cmd, conn)
        if cmd == query and left:
            if left[0] == 0:
                left.clear()
                b.sim.reply(query, reply)
            else:
                left[0] -= 1
    b.sim.hook = hook


def _settings_sent(b) -> list[str]:
    return [e.detail.split()[0] for e in b.sim.trace
            if e.kind == "recv" and e.detail.startswith(("CH1:VOLTage ", "CH1:CURRent "))]


def _asked(b, query: str, ask) -> int:
    before = b.writes(query)
    ask()
    return b.writes(query) - before


# ---- a state ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("after", range(5))
def test_an_on_that_did_not_go_on_is_not_told_on_whichever_reply_is_wrong(bench, after):
    a = bench.session()
    bench.sim.ignore(ON, 9)
    _wrong(bench, STATE, "0x10", after)
    out = _catch(lambda: bench.on(a))
    assert isinstance(out, VerificationFailed), out
    assert not bench.sim.is_on("CH1") and bench.engine.view().output("CH1").uncertain


@pytest.mark.parametrize("after", range(4))
def test_an_on_that_went_on_is_told_on_whichever_reply_is_wrong(bench, after):
    a = bench.session()
    _wrong(bench, STATE, "0x00", after)
    assert bench.on(a).output.state == "on"
    assert bench.writes(ON) == 1


def test_a_late_on_that_one_reply_called_done_still_counts_as_on_its_way(bench):
    """Y2. The ON is late, and one reply says that the output is on. The OFF after it is not finished before that ON can
    no longer land."""
    e, a = bench.engine, bench.session()
    bench.sim.delay(ON)
    _wrong(bench, STATE, "0x10", 2)                     # (after the look before the ON)
    assert isinstance(_catch(lambda: bench.on(a)), VerificationFailed)
    landed = []
    real = bench.clock.sleep

    def sleep(s: float) -> None:
        real(s)
        if s > 1 and not landed:                        # it waits for it: now it lands
            landed.append(True)
            bench.sim.run_delayed()
    e._sleep = e.link._sleep = sleep
    _catch(lambda: e.apply(a, None, "CH1", on=False))
    e.end_session(a, clean=True)
    assert landed and bench.sim.on_history("CH1") == [True, False]


def test_nor_does_a_setting_reach_it_then(bench):
    """The same, and the OFF comes with 30 V."""
    e, a = bench.engine, bench.session()
    bench.sim.delay(ON)
    _wrong(bench, STATE, "0x10", 2)
    _catch(lambda: bench.on(a))
    live = []
    before = bench.sim.hook

    def hook(cmd: str, conn) -> None:
        before(cmd, conn)
        if cmd.startswith("CH1:VOLTage 30"):
            bench.sim.run_delayed()
            live.append(bench.sim.outputs["CH1"].on)
    bench.sim.hook = hook
    assert isinstance(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False, volts=30)), UncertainExecution)
    assert not live


@pytest.mark.parametrize("after", range(2))
def test_an_output_that_was_off_before_a_block_stays_off_after_it(bench, after):
    e, a = bench.engine, bench.session()
    e.status(a)
    _wrong(bench, STATE, "0x10", after)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=9)
    assert not e.finish_preserve(a, h, normal=True).errors
    assert bench.sim.on_history("CH1") == []


def test_and_one_that_was_on_goes_on_again(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    _wrong(bench, STATE, "0x00")
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=9)
    assert not e.finish_preserve(a, h, normal=True).errors
    assert bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_a_block_whose_end_is_told_that_nothing_changed_looks_again(bench):
    """CH1 has come on (at the front panel), and one reply says that it is off, as it was before the block."""
    e, a = bench.engine, bench.session()
    e.status(a)
    h = e.begin_preserve(a, bench.auth(a))
    bench.sim.press("CH1", True)
    _wrong(bench, STATE, "0x00")
    e.finish_preserve(a, h, normal=True)
    assert not bench.sim.is_on("CH1")


@pytest.mark.parametrize("known, really, wrong", [(True, False, "0x10"), (False, True, "0x00")])
def test_what_was_known_before_a_block_does_not_help_a_wrong_reply(bench, known, really, wrong):
    """Somebody has switched CH1 at the front panel since the last look, and one reply says that it is as it was."""
    e, a = bench.engine, bench.session()
    if known:
        bench.on(a)
    e.status(a)
    bench.sim.press("CH1", really)
    _wrong(bench, STATE, wrong)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=9)
    assert not e.finish_preserve(a, h, normal=True).errors
    assert bench.sim.is_on("CH1") is really


def test_nor_before_settings_whose_order_matters_on_a_live_output(bench):
    a = bench.session()
    bench.engine.status(a)
    bench.sim.press("CH1", True)
    _wrong(bench, STATE, "0x00")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=20, amps=0.5)
    assert _settings_sent(bench) == ["CH1:CURRent", "CH1:VOLTage"]


@pytest.mark.parametrize("after", range(6))
def test_an_off_that_was_ignored_once_is_told_off_whichever_reply_is_wrong(bench, after):
    """And it is off."""
    a = bench.session()
    bench.on(a)
    bench.sim.ignore(OFF)
    _wrong(bench, STATE, "0x10", after)
    assert bench.engine.apply(a, None, "CH1", on=False).output.state == "off"
    assert not bench.sim.is_on("CH1")


@pytest.mark.parametrize("after", range(2))
def test_a_change_of_mode_does_not_switch_on_a_load_that_is_off(load, after):
    e, a = load.engine, load.session()
    e.status(a)
    _wrong(load, LOAD_STATE, "1", after)
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    assert load.sim.load_mode == "CR" and load.sim.on_history(LOAD_INPUT) == []


def test_one_wrong_reply_in_a_look_changes_nothing_of_what_is_known(bench):
    e, a, b = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    for wrong in ("0x00", "0x30", "0x20"):
        _wrong(bench, STATE, wrong)
        view = e.status(b, measure=False)
        assert (view.output("CH1").state, view.output("CH2").state) == ("on", "off"), wrong
    assert not e.view().output("CH1").contradicted and bench.sim.on_history("CH1") == [True]


def test_a_look_that_finds_all_as_it_was_asks_once(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    assert _asked(bench, STATE, lambda: e.status(a)) == 1
    assert _asked(bench, VOLTS, lambda: e.status(a)) == 1


# ---- a setting ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("after", range(2))
@pytest.mark.parametrize("query, wrong, kw", [(VOLTS, "5.0000", {"expect_volts": 5}), (AMPS, "0.1000", {"expect_amps": 0.1})])
def test_an_on_does_not_go_out_at_other_settings_than_it_was_decided_on(bench, query, wrong, kw, after):
    """Y3."""
    a = bench.session()
    bench.engine.apply(a, bench.auth(a), "CH1", volts=30, amps=2)
    _wrong(bench, query, wrong, after)
    with pytest.raises(StaleDecision):
        bench.on(a, **kw)
    assert bench.writes(ON) == 0


def test_nor_is_it_refused_for_one_wrong_reply(bench):
    a = bench.session()
    _wrong(bench, VOLTS, "30.0000")
    assert bench.on(a, expect_volts=5).output.state == "on"


@pytest.mark.parametrize("after", range(2))
def test_nor_does_a_load(load, after):
    e, a = load.engine, load.session()
    e.apply_load(a, load.auth(a), mode="CC", level=5)
    _wrong(load, ":SOURce:CURRent:LEVel:IMMediate?", "0.5000", after)
    out = _catch(lambda: e.apply_load(a, load.auth(a), on=True, expected_mode="CC", expect_level=0.5))
    assert isinstance(out, StaleDecision), out
    assert load.writes(LOAD_ON) == 0


@pytest.mark.parametrize("wrong", ["5.0000", "7.0000"])
@pytest.mark.parametrize("after", range(6))
def test_a_block_ends_with_the_settings_it_began_with_or_says_so(bench, after, wrong):
    """Y3: its write is ignored, and one reply says that it was not."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=30)
    bench.sim.ignore("CH1:VOLTage 5.0000", 9)
    _wrong(bench, VOLTS, wrong, after)
    report = e.finish_preserve(a, h, normal=True)
    assert bench.sim.setting("CH1")[0] == 30
    assert report.errors and not bench.sim.is_on("CH1")


@pytest.mark.parametrize("query, wrong", [(VOLTS, "30.0000"), (AMPS, "3.0000")])
@pytest.mark.parametrize("after", range(2))
def test_what_a_block_restores_is_what_was_there(bench, query, wrong, after):
    e, a = bench.engine, bench.session()
    bench.on(a)
    _wrong(bench, query, wrong, after)
    h = e.begin_preserve(a, bench.auth(a))
    bench.sim.hook = None
    e.apply(a, bench.auth(a), "CH1", volts=9, amps=0.5)
    assert not e.finish_preserve(a, h, normal=True).errors
    assert bench.sim.is_on("CH1") and bench.sim.setting("CH1") == (5, 1)


@pytest.mark.parametrize("after", range(2))
def test_a_setting_that_one_reply_says_it_has_already_is_written(bench, after):
    a = bench.session()
    _wrong(bench, VOLTS, "9.0000", after)
    bench.on(a, volts=9)
    assert bench.sim.setting("CH1")[0] == 9 and bench.sim.is_on("CH1")


@pytest.mark.parametrize("after", range(2))
def test_a_setting_it_has_already_is_not_written_for_one_wrong_reply(bench, after):
    """Its readback would be as asked whether that write has arrived or not. If it is late, it undoes the next change:
    here on an output that is on."""
    a = bench.session()
    bench.on(a, volts=9)
    _wrong(bench, VOLTS, "5.0000", after)
    bench.sim.delay("CH1:VOLTage 9.0000")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=9)
    bench.engine.apply(a, bench.auth(a), "CH1", volts=4)
    bench.sim.run_delayed()
    assert bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 4


@pytest.mark.parametrize("after", range(6))
def test_a_setting_that_was_ignored_is_not_taken_as_made(bench, after):
    a = bench.session()
    bench.sim.ignore("CH1:VOLTage 9.0000", 9)
    _wrong(bench, VOLTS, "9.0000", after)
    assert isinstance(_catch(lambda: bench.on(a, volts=9)), DsoError)
    assert not bench.sim.is_on("CH1")


@pytest.mark.parametrize("query, wrong", [(VOLTS, "30.0000"), (AMPS, "0.0010")])
def test_a_live_change_is_made_in_the_order_its_real_settings_ask_for(bench, query, wrong):
    """From 5 V and 1 A to 20 V and 0.5 A: the current goes down first."""
    a = bench.session()
    bench.on(a)
    _wrong(bench, query, wrong)
    bench.engine.apply(a, bench.auth(a), "CH1", volts=20, amps=0.5)
    assert _settings_sent(bench) == ["CH1:CURRent", "CH1:VOLTage"]


@pytest.mark.parametrize("after", range(2))
def test_what_a_block_restores_on_a_load_is_what_was_there(load, after):
    e, a = load.engine, load.session()
    e.apply_load(a, load.auth(a), mode="CC", level=0.5)
    _wrong(load, ":SOURce:CURRent:LEVel:IMMediate?", "5.0000", after)
    h = e.begin_preserve(a, load.auth(a))
    e.apply_load(a, load.auth(a), level=2)
    assert not e.finish_preserve(a, h, normal=True).errors and load.sim.level("CC") == 0.5


# ---- a mode -------------------------------------------------------------------------------------------------------
MODE = ":SOURce:FUNCtion?"


@pytest.mark.parametrize("after", range(2))
def test_a_level_does_not_go_to_another_mode_than_it_is_meant_for(load, after):
    e, a = load.engine, load.session()
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    _wrong(load, MODE, "CURRent", after)
    before = dict(load.sim.levels)
    with pytest.raises(StaleDecision):
        e.apply_load(a, load.auth(a), level=2, expected_mode="CC")
    assert load.sim.levels == before


@pytest.mark.parametrize("after", range(4))
def test_a_mode_that_did_not_change_is_not_taken_as_changed(load, after):
    e, a = load.engine, load.session()
    writes = [cmd for cmd in [compiled(load.profile).mode_write("CR")]]
    load.sim.ignore(writes[0], 9)
    _wrong(load, MODE, "RESistance", after)
    assert isinstance(_catch(lambda: e.apply_load(a, load.auth(a), on=True, mode="CR", level=10)), DsoError)
    assert load.sim.load_mode == "CC" and not load.sim.is_on(LOAD_INPUT)


# ---- which instrument ---------------------------------------------------------------------------------------------
def test_one_wrong_identity_does_not_make_it_another_instrument(bench):
    """The first reply it ever gives is wrong; and then one after a lost connection."""
    e, a = bench.engine, bench.session()
    good = bench.sim.idn
    bench.sim.reply("*IDN?", good.replace("SIM-001", "SIM-009"))
    bench.on(a)
    assert e.link.bound_identity == good
    e.link.drop("a test")
    bench.sim.reply("*IDN?", good.replace("SIM-001", "SIM-009"))
    assert e.apply(a, None, "CH1", on=False).output.state == "off" and not bench.sim.is_on("CH1")


def test_an_instrument_is_asked_twice_who_it_is_on_every_connection(bench):
    """Also one that is known: one reply that says so may be the wrong one (`test_hold_and_identity.py`)."""
    e, a = bench.engine, bench.session()
    e.status(a)
    e.link.drop("a test")
    assert _asked(bench, "*IDN?", lambda: e.status(a)) == 2


# ---- what was asked for is there already: the answer says so ---------------------------------------------------------
def test_the_answer_has_the_settings_that_were_there_already(bench):
    """A script passes them on with its ON (`expect_volts`): without them, that ON is not checked against anything."""
    e, a = bench.engine, bench.session()
    o = e.apply(a, e.auth(a), "CH1", volts=5, amps=1).output
    assert (o.v_set, o.i_set) == (5.0, 1.0)
    bench.sim.outputs["CH1"].v_set = 30.0               # somebody turns the knob
    out = _catch(lambda: bench.on(a, expect_volts=o.v_set, expect_amps=o.i_set))
    assert isinstance(out, StaleDecision) and not bench.sim.is_on("CH1")


@pytest.mark.parametrize("first", ["CC", "CR"])
def test_the_answer_has_the_mode_and_the_level_that_were_there_already(load, first):
    e, a, level = load.engine, load.session(), {"CC": 0.5, "CR": 100.0}[first]
    if first == "CR":
        e.status(a)
    o = e.apply_load(a, e.auth(a), mode=first, level=level).output
    assert (o.mode, o.level) == (first, level)
    load.sim.levels[first] = 9.0
    out = _catch(lambda: e.apply_load(a, e.auth(a), on=True, expected_mode=o.mode, expect_level=o.level))
    assert isinstance(out, StaleDecision) and not load.sim.is_on(LOAD_INPUT)


def test_a_setting_that_was_there_already_ends_nothing_and_keeps_what_was_measured(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    before = e.status(a).output("CH1")
    assert before.v_meas is not None
    epoch = e.view().epoch
    o = e.apply(a, e.auth(a), "CH1", volts=5).output
    assert (o.v_set, o.v_meas, e.view().epoch) == (5.0, before.v_meas, epoch)
    bench.sim.outputs["CH1"].v_set = 6.0
    o = e.apply(a, e.auth(a), "CH1", volts=6).output
    assert (o.v_set, o.v_meas) == (6.0, None)           # (it was measured at 5 V)


def test_a_level_is_not_taken_over_from_another_mode(load):
    e, a = load.engine, load.session()
    assert e.apply_load(a, e.auth(a), mode="CC", level=0.5).output.level == 0.5
    load.sim.load_mode = "CR"                           # at the front panel
    o = e.apply_load(a, e.auth(a), mode="CR").output
    assert (o.mode, o.level) == ("CR", None)


# ---- replies that never agree -------------------------------------------------------------------------------------
def test_an_instrument_that_answers_differently_each_time_confirms_nothing(bench):
    a = bench.session()
    bench.on(a)
    replies = iter(["0x00", "0x10"] * 500)
    bench.sim.hook = lambda cmd, _conn: bench.sim.reply(cmd, next(replies)) if cmd == STATE else None
    out = _catch(lambda: bench.engine.apply(a, None, "CH1", on=False))
    assert isinstance(out, Exception)
    bench.sim.hook = None
    assert bench.engine.view().output("CH1").needs_off
    assert bench.writes(STATE) < 60


def test_it_is_not_asked_without_end(bench):
    a = bench.session()
    bench.engine.status(a)
    count = iter(range(10_000))
    bench.sim.hook = lambda cmd, _conn: bench.sim.reply(cmd, f"{next(count) % 30}.0") if cmd == VOLTS else None
    asked = _asked(bench, VOLTS, lambda: _catch(lambda: bench.on(a, expect_volts=5)))
    assert asked == ASKED_AT_MOST and not bench.sim.is_on("CH1")
    assert not bench.engine.view().link_open            # (what it says next may be the answer to something else)


def test_an_engine_that_was_told_which_one_it_is_still_refuses_another(bench):
    e = OutputEngine(compiled(bench.profile), bench.sim.connect, instrument_id="two", clock=bench.clock,
                     sleep=bench.clock.sleep, expected_identity=bench.sim.idn.replace("SIM-001", "SIM-002"))
    try:
        assert "another unit" in str(e.status(e.open_session("A", pid=1)).error)
    finally:
        e.close()
