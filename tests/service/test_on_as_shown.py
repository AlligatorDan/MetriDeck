"""Seventh review, batch 2 (service): the settings an ON was decided on travel with it."""
from __future__ import annotations

import pytest

from metrideck.errors import DsoError, StaleDecision

from .test_protected_outputs import Rig, _caught


@pytest.fixture
def rig(make_service, tmp_path):
    return Rig(make_service, tmp_path)


def test_an_on_through_the_service_is_refused_at_settings_other_than_shown(rig):
    a, b = rig.client("A"), rig.client("B")
    try:
        b.apply("CH1", volts=30)
        b.release()
        a.view()                    # A decides on a fresh look, which (as far as A shows it) says 5 V
        out = _caught(lambda: a.apply("CH1", on=True, expect_volts=5.0, expect_amps=1.0))
        assert isinstance(out, (StaleDecision, DsoError)) and "30" in str(out), out
        assert not rig.sim.is_on("CH1")
        a.apply("CH1", on=True, expect_volts=30.0, expect_amps=1.0)
        assert rig.sim.is_on("CH1")
    finally:
        a.close()
        b.close()


def test_a_load_on_through_the_service_checks_its_level(make_service, tmp_path):
    rig = Rig(make_service, tmp_path, model="siglent-sdl1020x")
    a = rig.client("A")
    try:
        a.apply_load(level=2.0)
        out = _caught(lambda: a.apply_load(on=True, expected_mode="CC", expect_level=0.5))
        assert isinstance(out, DsoError), out
        assert not rig.sim.is_on("input")
    finally:
        a.close()
