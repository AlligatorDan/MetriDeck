"""What a program asked for last is what counts, also after an OFF that did not take (found by the fault model,
`test_fault_model.py`): its OFF is not undone by a change that switches the output off and on again, or by the end of a
block; its own later ON takes the OFF back; and a restoration names what it leaves off."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled

from .test_acknowledged import ENDS, Raw
from .test_control_and_ends import _catch
from .test_engine import Bench

OFF, LOAD_OFF = "OUTPut CH1,OFF", ":SOURce:INPut:STATe 0"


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


@pytest.fixture
def raw():
    b = Raw()
    yield b
    b.engine.close()


@pytest.fixture
def raw_load():
    b = Raw("siglent-sdl1020x")
    yield b
    b.engine.close()


def _ignored(b, cmd) -> None:
    b.sim.ignore(cmd, 2)


def _lost(b, cmd) -> None:
    b.sim.fail(cmd, when="before", exc=DsoError("the cable"))


HOWS = {"ignored": _ignored, "lost": _lost}


def _off_fails(b, a, how) -> None:
    HOWS[how](b, LOAD_OFF if b.profile.archetype == "electronic_load" else OFF)
    out = _catch(lambda: b.engine.apply_load(a, None, on=False) if b.profile.archetype == "electronic_load"
                 else b.engine.apply(a, None, "CH1", on=False))
    assert isinstance(out, DsoError)


# ---- its OFF is not undone ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", HOWS)
def test_a_change_of_mode_after_an_off_that_failed_leaves_the_input_off(load, how):
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    _off_fails(load, a, how)
    assert load.sim.is_on(LOAD_INPUT)
    got = e.apply_load(a, load.auth(a), mode="CR", level=10)
    assert got.output.state == "off" and not got.on and not got.output.needs_off
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CR"
    assert load.sim.on_history(LOAD_INPUT) == [True, False]


def test_a_change_of_mode_of_a_live_load_still_switches_it_on_again(load):
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    assert e.apply_load(a, load.auth(a), mode="CR", level=10).output.state == "on"
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True]


@pytest.mark.parametrize("how", HOWS)
def test_a_change_of_mode_that_asks_for_on_switches_it_on(load, how):
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    _off_fails(load, a, how)
    assert e.apply_load(a, load.auth(a), on=True, mode="CR", level=10).output.state == "on"
    e.end_session(a, clean=True)
    assert load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("how", HOWS)
def test_a_block_does_not_bring_back_what_was_to_be_off_before_it(bench, how):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, how)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=9)
    report = e.finish_preserve(a, h, normal=True)
    assert not report.errors and not report.on
    assert bench.sim.on_history("CH1") == [True, False] and bench.sim.setting("CH1")[0] == 5
    assert not e.view().output("CH1").needs_off


# ---- its own later ON takes it back -------------------------------------------------------------------------------
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("kw", [{}, {"volts": 9}], ids=["on", "on-with-settings"])
def test_an_on_that_its_program_was_told_takes_back_its_own_off(bench, how, kw):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, how)
    got = bench.on(a, **kw)
    assert got.output.state == "on" and not got.output.needs_off
    e.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") and e.view().output("CH1").responsible is None


def test_that_is_on_record_when_the_program_gets_its_answer():
    records = []
    b = Bench()
    b.engine.close()
    e = b.engine = OutputEngine(compiled(b.profile), b.sim.connect, instrument_id="bench", clock=b.clock,
                                sleep=b.clock.sleep, on_state=lambda rs, _latch: records.append(rs))
    try:
        a = b.session("A")
        b.on(a)
        _off_fails(b, a, "lost")
        assert [r["needs_off"] for r in records[-1]] == [True]
        b.on(a)
        assert [r["needs_off"] for r in records[-1]] == [False]
    finally:
        e.close()


def test_a_setting_does_not_take_it_back(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, "ignored")
    e.apply(a, bench.auth(a), "CH1", volts=3)
    assert e.view().output("CH1").needs_off
    e.end_session(a, clean=True)
    assert not bench.sim.is_on("CH1")


def test_nor_an_on_that_its_program_was_not_told(raw):
    """Whoever asked for the ON stopped waiting: the OFF is still its last word."""
    a = raw.session("A")
    raw.told(a, raw.apply(a, on=True))
    _off_fails(raw, a, "ignored")
    raw.times_out(a, on=True)
    assert raw.engine.view().output("CH1").needs_off


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("keep, clean", ENDS)
def test_nor_one_whose_answer_was_lost(raw, how, keep, clean):
    """It finds the output on, as the OFF before had not worked. That is an ON of its own all the same: that its program
    acknowledged the one before does not say that it knows of this one."""
    a = raw.session("A", keep_outputs_on=keep)
    first = raw.apply(a, on=True)
    raw.told(a, first)
    _off_fails(raw, a, how)
    assert raw.apply(a, on=True).output.state == "on"           # (this answer never gets there)
    raw.told(a, first)                                          # (an old one that is acknowledged again)
    assert [r.channel for r in raw.engine.end_session(a, clean=clean)] == ["CH1"]
    assert not raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_nor_one_of_a_load(raw_load, keep, clean):
    e, a = raw_load.engine, raw_load.session("A", keep_outputs_on=keep)
    raw_load.told(a, e.apply_load(a, e.auth(a), on=True, mode="CC", level=0.5))
    _off_fails(raw_load, a, "ignored")
    assert e.apply_load(a, e.auth(a), on=True).output.state == "on"
    e.end_session(a, clean=clean)
    assert not raw_load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("keep, clean", ENDS)
def test_one_that_its_program_acknowledged_is_left_on(raw, keep, clean):
    a = raw.session("A", keep_outputs_on=keep)
    raw.told(a, raw.apply(a, on=True))
    _off_fails(raw, a, "ignored")
    raw.told(a, raw.apply(a, on=True))
    assert raw.engine.end_session(a, clean=clean) == [] and raw.sim.is_on("CH1")


def test_nor_an_off_that_somebody_else_asked_for_too(bench):
    e, a, b = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    _off_fails(bench, a, "ignored")
    bench.sim.ignore(OFF, 2)
    assert isinstance(_catch(lambda: e.apply(b, None, "CH1", on=False)), DsoError)
    assert isinstance(_catch(lambda: bench.on(a, renew=True)), DsoError)
    assert e.view().output("CH1").needs_off


# ---- a restoration names what it leaves off -----------------------------------------------------------------------
def _block(b, a) -> str:
    b.on(a)
    h = b.engine.begin_preserve(a, b.auth(a))
    b.engine.apply(a, b.auth(a), "CH1", volts=9)
    return h


def test_what_a_block_that_failed_leaves_off_is_named(bench):
    a = bench.session("A")
    report = bench.engine.finish_preserve(a, _block(bench, a), normal=False)
    assert not bench.sim.is_on("CH1") and not report.errors
    assert [n for n in report.notes if n.startswith("CH1 was on before the block")], report


def test_what_is_left_off_because_another_output_failed_is_named(bench):
    a = bench.session("A")
    h = _block(bench, a)
    bench.engine.apply(a, bench.auth(a), "CH2", volts=9)
    bench.sim.ignore("CH2:VOLTage 5.0000", 9)
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert not bench.sim.is_on("CH1") and report.errors
    assert [n for n in report.notes if n.startswith("CH1 was on before the block")], report


def test_what_is_left_off_because_the_restoration_was_cut_short_is_named(bench):
    a, b = bench.session("A"), bench.session("B")
    h = _block(bench, a)
    bench.at("CH1:VOLTage 5.0000", lambda: bench.engine.submit_apply(b, None, "CH2", on=False))
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert not bench.sim.is_on("CH1") and any("cut short" in line for line in report.errors), report
    assert [n for n in report.notes if n.startswith("CH1 was on before the block")], report


def test_what_is_on_again_by_then_and_about_to_go_off_is_named(bench):
    """CH1 comes on again after its OFF, which is seen, and CH2 cannot be restored: the OFF of CH1 goes out again."""
    a = bench.session("A")
    h = _block(bench, a)
    bench.engine.apply(a, bench.auth(a), "CH2", volts=9)
    bench.sim.ignore("CH2:VOLTage 5.0000", 9)
    bench.at("CH1:VOLTage 5.0000", lambda: bench.sim.press("CH1", True))
    report = bench.engine.finish_preserve(a, h, normal=True)
    bench.engine.status(a, measure=False)
    assert bench.sim.on_history("CH1") == [True, False, True, False] and report.errors
    assert [n for n in report.notes if n.startswith("CH1 was on before the block")], report


def test_nothing_of_that_is_said_when_all_is_as_it_was(bench):
    a = bench.session("A")
    report = bench.engine.finish_preserve(a, _block(bench, a), normal=True)
    assert bench.sim.is_on("CH1") and not report.errors and not report.notes


def test_nor_of_what_the_program_switched_off_itself(bench):
    a = bench.session("A")
    h = _block(bench, a)
    bench.engine.apply(a, None, "CH1", on=False)
    report = bench.engine.finish_preserve(a, h, normal=False)
    assert not [n for n in report.notes if "was on before the block" in n]


def test_nor_of_what_is_still_on(bench):
    a = bench.session("A")
    h = _block(bench, a)
    bench.sim.ignore(OFF, 9)
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert bench.sim.is_on("CH1") and [e for e in report.errors if "CH1" in e], report
    assert not [n for n in report.notes if "was on before the block" in n], report


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("finish", [True, False], ids=["finished", "ended-in-it"])
def test_an_on_in_a_block_of_what_was_to_be_off_before_it_is_the_blocks(bench, how, finish):
    """Found on, because its OFF before the block had not worked: it goes off after the block, as what was off does."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, how)
    h = e.begin_preserve(a, bench.auth(a))
    assert bench.on(a).output.state == "on"
    if finish:
        assert not e.finish_preserve(a, h, normal=True).errors
        assert not bench.sim.is_on("CH1")
    e.end_session(a, clean=True)
    assert not bench.sim.is_on("CH1")


# ---- what is switched on in a block is the block's -----------------------------------------------------------------
def _stopped(b, a) -> None:
    b.engine.rearm(a, b.engine.safe_state(a).revision)
    b.engine.acknowledge_off(a, "CH3")


def _switched_off_by_b(b, _a) -> None:
    b.engine.apply(b.session("B"), None, "CH1", on=False)


@pytest.mark.parametrize("cut", [_stopped, _switched_off_by_b])
@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
@pytest.mark.parametrize("on_before", [True, False], ids=["on-before", "off-before"])
def test_also_after_somebody_else_cut_the_block_off(bench, cut, finish, on_before):
    """Then nothing is restored; but what its program switched on inside it still goes off with it, whichever way it
    ends, also what it switched on after that, and also where the output was on before the block: somebody has
    switched it off since."""
    e, a = bench.engine, bench.session("A")
    if on_before:
        bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    if not on_before:
        bench.on(a)
    cut(bench, a)
    bench.on(a, renew=True)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
        assert not bench.sim.is_on("CH1")
    e.end_session(a, clean=True)
    assert bench.sim.on_history("CH1") == [True, False, True, False]


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
def test_what_stayed_on_all_through_a_block_that_was_cut_off_is_left_on(bench, finish):
    """Asked for again in the block, it was found on: it is as it was before."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(bench.session("B"), None, "CH2", on=False)
    bench.on(a, renew=True)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert bench.sim.on_history("CH1") == [True]


def test_a_change_of_mode_in_a_block_does_not_make_a_live_load_the_blocks(load):
    """It switches the input off and on again for that by itself: the load was on before the block, and stays on."""
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    e.begin_preserve(a, load.auth(a))
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    e.end_session(a, clean=True)
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True]


def test_but_one_that_the_block_switched_on_stays_the_blocks(load):
    e, a = load.engine, load.session("A")
    e.begin_preserve(a, load.auth(a))
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    e.end_session(a, clean=True)
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True, False]


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
def test_one_that_took_back_an_off_in_a_block_is_the_blocks(bench, finish):
    """The output was on before it, and its OFF in the block had not worked, so the ON after that found it on. The
    block is cut off after that."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    _off_fails(bench, a, "ignored")
    bench.on(a)
    e.apply(bench.session("B"), None, "CH2", on=False)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert bench.sim.on_history("CH1") == [True, False]


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
def test_a_load_that_goes_on_again_after_a_change_of_mode_stays_the_blocks_after_a_cut(load, finish):
    e, a = load.engine, load.session("A")
    h = e.begin_preserve(a, load.auth(a))
    e.apply_load(load.session("B"), None, on=False)
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5, renew=True)
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True, False]


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
@pytest.mark.parametrize("by_itself", [False, True], ids=["put-back-on", "on-again-by-itself"])
def test_but_not_one_that_another_program_switched_on_since_and_left_on(load, finish, by_itself):
    """The block's program had switched it on; another one switched it off and on, and left it on on purpose. The change
    of mode after that switches it off, and on again, or finds it on: its OFF did not hold."""
    e, a = load.engine, load.session("A")
    h = e.begin_preserve(a, load.auth(a))
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    e.apply_load(load.session("B"), None, on=False)
    b = load.session("B again")
    e.apply_load(b, load.auth(b), on=True, mode="CC", level=0.5, renew=True)
    e.end_session(b, clean=True)
    if by_itself:
        levels = []

        def hook(cmd, _conn):
            if ":RESistance" in cmd and "?" not in cmd:
                levels.append(cmd)
            elif cmd == ":SOURce:INPut:STATe?" and len(levels) == 1:
                levels.append(cmd)
                load.sim.press(LOAD_INPUT, True)
        load.sim.hook = hook
    e.apply_load(a, load.auth(a), mode="CR", level=10, renew=True)
    assert load.writes(":SOURce:INPut:STATe 1") == (2 if by_itself else 3)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
@pytest.mark.parametrize("left_on", [False, True], ids=["its-own", "left-on-by-another"])
def test_one_that_was_switched_off_in_between_and_is_found_on_is_the_blocks(bench, finish, left_on):
    """It was on before the block, another program switched it off, somebody switched it on at the front panel, and the
    block's own program asks for ON: nothing has to be sent for that. It is on in this block for a reason of its own."""
    e, a, b = bench.engine, bench.session("A"), bench.session("B")
    if left_on:
        before = bench.session("before")
        bench.on(before)
        e.end_session(before, clean=True)
    else:
        bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(b, None, "CH1", on=False)
    bench.sim.press("CH1", True)
    bench.on(a, renew=True)
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert bench.sim.on_history("CH1") == [True, False, True, False]


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
def test_but_not_a_load_that_only_a_change_of_mode_switched(load, finish):
    """On before the block; its mode is changed in it, and then ON is asked for, which finds it on."""
    e, a = load.engine, load.session("A")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    h = e.begin_preserve(a, load.auth(a))
    e.apply_load(a, load.auth(a), mode="CR", level=10)
    e.apply_load(a, load.auth(a), on=True)
    if finish:
        assert not e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "never-finished"])
@pytest.mark.parametrize("changes", ["", "first", "with it"], ids=["", "changes-the-mode-first", "changes-the-mode-with-it"])
def test_nor_does_a_change_of_mode_make_it_as_before_the_block(load, finish, changes):
    """On before the block, switched off by another program, which switches it on again and leaves it on. The block's own
    program then asks for ON, which is one of its block, whether it has changed the mode before that or not."""
    e, a, b = load.engine, load.session("A"), load.session("B")
    e.apply_load(a, load.auth(a), on=True, mode="CC", level=0.5)
    h = e.begin_preserve(a, load.auth(a))
    e.apply_load(b, None, on=False)
    b2 = load.session("B again")
    e.apply_load(b2, load.auth(b2), on=True, mode="CC", level=0.5, renew=True)
    e.end_session(b2, clean=True)
    if changes == "first":
        e.apply_load(a, load.auth(a), mode="CR", level=10, renew=True)
    e.apply_load(a, load.auth(a), on=True, renew=True, **({"mode": "CR", "level": 10} if changes == "with it" else {}))
    if finish:
        assert e.finish_preserve(a, h, normal=True).errors
    e.end_session(a, clean=True)
    assert not load.sim.is_on(LOAD_INPUT)


def test_a_restoration_does_not_say_that_an_output_is_on_which_went_off_again_meanwhile(bench):
    """The OFF of CH1 comes late: it went out twice, and the first one is carried out while CH2 is switched back on."""
    e, sim, a = bench.engine, bench.sim, bench.session()
    bench.on(a)
    bench.on(a, "CH2")
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    sim.delay("OUTPut CH1,OFF")
    bench.at("OUTPut CH2,ON", sim.run_delayed)
    report = e.finish_preserve(a, h, normal=True)
    assert sim.on_history("CH1") == [True, False, True, False]
    assert report.on == () and any(line.startswith("CH1 ") for line in report.errors), report
    assert not sim.is_on("CH2")                         # the restoration is not complete: nothing of it stays on
    assert not [o for o in e.view().outputs if o.needs_off]
