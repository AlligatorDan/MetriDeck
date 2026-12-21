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
