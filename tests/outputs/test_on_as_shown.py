"""Seventh review, batch 2 (engine): an ON can carry the settings it was decided on, and goes out only if the
instrument has those settings right before it is switched on."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import StaleDecision

from .test_control_and_ends import _catch
from .test_engine import Bench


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


def test_an_on_decided_on_the_settings_it_has_goes_out(bench):
    a = bench.session()
    bench.engine.apply(a, bench.auth(a), "CH1", on=True, expect_volts=5.0, expect_amps=1.0)
    assert bench.sim.is_on("CH1")


def test_an_on_decided_on_other_settings_is_refused_and_nothing_is_sent(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.apply(b, bench.auth(b), "CH1", volts=30)
    bench.engine.release_control(b)
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=True, expect_volts=5.0, expect_amps=1.0))
    assert isinstance(out, StaleDecision), out
    assert "30" in str(out)
    assert bench.writes("OUTPut CH1,ON") == 0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


def test_only_the_settings_given_are_checked(bench):
    a = bench.session()
    bench.engine.apply(a, bench.auth(a), "CH1", amps=0.5)
    bench.engine.apply(a, bench.auth(a), "CH1", on=True, expect_volts=5.0)
    assert bench.sim.is_on("CH1")


def test_a_load_whose_level_is_not_the_one_shown_is_not_switched_on(load):
    a, b = load.session("A"), load.session("B")
    load.engine.apply_load(b, load.auth(b), level=2.0)
    load.engine.release_control(b)
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True, expected_mode="CC", expect_level=0.5))
    assert isinstance(out, StaleDecision), out
    assert not load.sim.is_on(LOAD_INPUT)


def test_a_load_in_the_mode_and_level_shown_is_switched_on(load):
    a = load.session()
    load.engine.apply_load(a, load.auth(a), level=2.0)
    load.engine.apply_load(a, load.auth(a), on=True, expected_mode="CC", expect_level=2.0)
    assert load.sim.is_on(LOAD_INPUT)


def test_an_expectation_that_is_not_a_finite_number_is_refused_before_anything(bench):
    a = bench.session()
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=True, expect_volts=float("nan")))
    assert isinstance(out, ValueError), out
    assert bench.writes("OUTPut CH1,ON") == 0


# ---- eighth review, batch 2: an ON is checked at what can be seen, not at the profile's tolerance -------------
def test_an_on_is_refused_for_a_difference_the_panel_would_show(bench):
    """T3: 0.006 A is not the 0.001 A shown, though within the profile's tolerance of it."""
    a = bench.session()
    bench.engine.apply(a, bench.auth(a), "CH1", amps=0.006)
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=True, expect_volts=5.0, expect_amps=0.001))
    assert isinstance(out, StaleDecision), out
    assert not bench.sim.is_on("CH1")


def test_a_load_level_a_panel_would_show_differently_is_refused(load):
    """T3 on the load: 0.505 A is not 0.500 A."""
    a = load.session()
    load.engine.apply_load(a, load.auth(a), mode="CC", level=0.505)
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True, expected_mode="CC", expect_level=0.5))
    assert isinstance(out, StaleDecision), out
    assert not load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("model, ch", [("siglent-spd3303x", "CH1"), ("siglent-sdl1020x", LOAD_INPUT)])
def test_a_view_says_whether_an_on_can_be_checked(model, ch):
    """T13: an output whose settings cannot be read back says so, for the panel not to keep asking for a read."""
    from dataclasses import replace

    from metrideck.outputs.profile import compiled

    b = Bench(model)
    try:
        assert b.engine.view().output(ch).on_checkable
        name = "set_level_cc" if ch == LOAD_INPUT else "set_voltage"
        prof = b.profile
        cmds = prof.commands.copy()
        cmds[name] = replace(cmds[name], query=None, readback_verify=False)
        b.engine.profile = compiled(replace(prof, commands=cmds))
        if ch == LOAD_INPUT:
            b.engine.status(b.session())         # its mode, read: the one whose level cannot be read back
        assert not b.engine.view().output(ch).on_checkable
    finally:
        b.engine.close()


# ---- round 10, step 1: an ON at exactly the setting read; a refused load ON shows what the load has -----------
@pytest.mark.parametrize("seen, now", [(0.0004, 0.0006), (0.0006, 0.0004)])
def test_an_on_is_refused_for_any_change_of_the_setting_read(bench, seen, now):
    """U1: 0.0004 A and 0.0006 A show as 0.000 A and 0.001 A. Any change of the setting read is refused, on
    either side of a rounding boundary, and the view says what it is now."""
    a = bench.session()
    bench.sim.outputs["CH1"].i_set = seen
    v = bench.engine.status(a).output("CH1")
    bench.sim.outputs["CH1"].i_set = now
    out = _catch(lambda: bench.on(a, expect_volts=v.v_set, expect_amps=v.i_set))
    assert isinstance(out, StaleDecision), out
    assert not bench.sim.is_on("CH1")
    assert bench.engine.view().output("CH1").i_set == now


def test_an_on_at_exactly_the_setting_read_goes_out(bench):
    a = bench.session()
    bench.sim.outputs["CH1"].i_set = 0.0004
    v = bench.engine.status(a).output("CH1")
    bench.on(a, expect_volts=v.v_set, expect_amps=v.i_set)
    assert bench.sim.is_on("CH1")


@pytest.mark.parametrize("seen, now", [(0.0004, 0.0006), (0.0006, 0.0004)])
def test_a_load_on_is_refused_for_any_change_of_the_level_read(load, seen, now):
    """U1 on the load."""
    a = load.session()
    load.sim.levels["CC"] = seen
    v = load.engine.status(a).output(LOAD_INPUT)
    load.sim.levels["CC"] = now
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True, expected_mode=v.mode,
                                                expect_level=v.level))
    assert isinstance(out, StaleDecision), out
    assert not load.sim.is_on(LOAD_INPUT)
    assert load.engine.view().output(LOAD_INPUT).level == now


def test_a_refused_load_on_shows_the_mode_and_level_the_load_has(load):
    """U2: the load was read in CC and is in CR now: the view shows CR and its level, not CC at the old level."""
    a = load.session()
    v = load.engine.status(a).output(LOAD_INPUT)
    assert v.mode == "CC"
    load.sim.load_mode = "CR"
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True, expected_mode=v.mode,
                                                expect_level=v.level))
    assert isinstance(out, StaleDecision), out
    assert not load.sim.is_on(LOAD_INPUT)
    now = load.engine.view().output(LOAD_INPUT)
    assert (now.mode, now.level) == ("CR", load.sim.level("CR"))


def test_a_refused_level_for_another_mode_shows_what_the_load_has(load):
    """U2, for a level alone meant for the mode it was read in."""
    a = load.session()
    load.engine.status(a)
    load.sim.load_mode = "CR"
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), level=0.7, expected_mode="CC"))
    assert isinstance(out, StaleDecision), out
    now = load.engine.view().output(LOAD_INPUT)
    assert (now.mode, now.level) == ("CR", load.sim.level("CR"))
    assert load.sim.level("CC") != 0.7
