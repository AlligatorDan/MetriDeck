"""`metrideck.open_instrument` for every model there is, on simulators."""
from __future__ import annotations

import pytest

import metrideck
from metrideck.instruments.models import MODELS
from metrideck.instruments.registry import InstrumentConfig


@pytest.mark.parametrize("model", sorted(MODELS))
def test_every_built_in_model_opens(model):
    with metrideck.open_instrument(model, fake=True) as instrument:
        assert instrument.identity


@pytest.mark.parametrize("model, reading", [("fluke123", "A.main"), ("fluke190", "R4"), ("fluke190-2ch", "R1"), ("fluke199c", "R2")])
def test_a_simulated_fluke_is_the_model_that_was_asked_for(model, reading):
    with metrideck.open_instrument(model, fake=True) as meter:
        assert meter.profile.model_id == model and reading in meter.profile.reading_fields


@pytest.mark.parametrize("model, kind", [("fluke123", "Fluke123"), ("openlcr", "OpenLCR")])
def test_a_meter_is_opened_by_its_own_name(model, kind, monkeypatch):
    """Not by that of its model: there can be two."""
    asked = []
    opened = metrideck if kind == "OpenLCR" else metrideck.instruments.fluke
    monkeypatch.setattr(getattr(opened, kind), "connect", lambda *args, **kw: asked.append((args, kw)))
    metrideck.open_instrument(InstrumentConfig("left-one", model, "COM7"))
    assert asked[0][0] == ("left-one",) and asked[0][1]["expect_port"] == "COM7"


def test_simulated_instruments_can_share_their_time():
    from metrideck.auxio.sim import VirtualClock

    clock = VirtualClock()
    with metrideck.open_instrument("kiprim-dc310s", fake=True, clock=clock) as rail, metrideck.open_instrument("owon-oel3015", fake=True, clock=clock) as sink:
        before = clock()
        rail.apply_output("CH1", volts=5, amps=1, on=True)
        between = clock()
        sink.apply_input(mode="CC", level=0.5, on=True)
        assert before < between < clock()
    with metrideck.open_instrument("owon-xdm1041", fake=True, clock=clock) as meter:          # (one that has no use for it)
        assert meter.read_measurements(["primary"])["primary"].value
