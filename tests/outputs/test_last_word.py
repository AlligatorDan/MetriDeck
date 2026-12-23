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


# ---- what is switched on in a block is the block's -----------------------------------------------------------------
def _stopped(b, a) -> None:
    b.engine.rearm(a, b.engine.safe_state(a).revision)
    b.engine.acknowledge_off(a, "CH3")


def _switched_off_by_b(b, _a) -> None:
    b.engine.apply(b.session("B"), None, "CH1", on=False)
