"""Without `-i`, the arguments of `metrideck fluke ...` are checked against the only configured ScopeMeter.
Argument checks only: no meter and no service is opened."""
from __future__ import annotations

import click
import pytest

from metrideck import cli_fluke
from metrideck.instruments import registry


def _context(**obj) -> click.Context:
    base = {"instrument_name": None, "instrument": None, "fake": False, "fluke_fake": False,
            "fluke_direct": False, "fluke_port": None}
    return click.Context(click.Command("x"), obj={**base, **obj})


def _only(model: str) -> None:
    registry.add_instrument(model, "COM77", id="only")


def test_a_199c_takes_its_own_settings_and_trend_names():
    _only("fluke199c")
    ctx = _context()
    cli_fluke._check_set(ctx, {"pairs": ("Acquisition", "smooth")})
    assert cli_fluke._check_trend_names(ctx, None, "r1", single=True) == "R1"


def test_a_190_takes_its_own_settings_and_letters():
    _only("fluke190-2ch")
    ctx = _context()
    cli_fluke._check_set(ctx, {"pairs": ("Cursors", "off")})
    assert cli_fluke._named_fluke_model(ctx).id == "fluke190-2ch"


def test_the_configured_meter_on_the_port_is_taken():
    _only("fluke199c")
    assert cli_fluke._settings_model_id(_context(fluke_port="com77")) == "fluke199c"


@pytest.mark.parametrize("obj", [{"fake": True}, {"fluke_fake": True}, {"fluke_direct": True},
                                 {"fluke_port": "COM78"}])
def test_what_does_not_reach_the_configured_meter_is_a_123(obj):
    _only("fluke199c")
    assert cli_fluke._settings_model_id(_context(**obj)) == "fluke123"


def test_with_several_meters_the_arguments_are_a_123s():
    _only("fluke199c")
    registry.add_instrument("fluke123", "COM78", id="second")
    assert cli_fluke._settings_model_id(_context()) == "fluke123"
