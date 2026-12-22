"""Eleventh review, the driver's and the command line's side (X3, X6, X9): an OFF with settings is one request, so the
settings never undo it; a driver opened again after it was closed is ended by its `with` block; and what only a person
can confirm off is said wherever the answer would be dropped."""
from __future__ import annotations

import json
import logging

import pytest
from click.testing import CliRunner

from metrideck.cli import main
from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError
from metrideck.outputs.driver import LoadDriver, LocalBackend, SupplyDriver, open_output_driver

from .test_engine import Bench

SUPPLY, LOAD = "siglent-spd3303x", "siglent-sdl1020x"


# ---- X6: --off with settings ------------------------------------------------------------------------------------
class _Cli:
    """The command line on one simulated instrument: each command is a session of its own."""

    def __init__(self, monkeypatch, model: str) -> None:
        self.b = Bench(model)
        self.sim, self.engine = self.b.sim, self.b.engine
        self.ch = LOAD_INPUT if model == LOAD else "CH1"
        self.off = self.engine.profile.switch_command(self.ch, False)
        cls = LoadDriver if model == LOAD else SupplyDriver
        monkeypatch.setattr(REGISTRY, "open_driver", lambda *_a, **_k: cls(
            self.b.profile, LocalBackend(self.engine, name="cli", owns_engine=False), sim=self.sim))
        self.model = model

    def lies(self, times: int, *, ignored: int) -> None:
        self.sim.ignore(self.off, ignored)
        self.sim.reply(self.engine.profile.state_query(self.ch), "0" if self.model == LOAD else "0x00", count=times)

    def run(self, *args: str):
        res = CliRunner().invoke(main, ["--json", *args])
        self.engine.status(self.b.session("observer"), measure=False)      # whatever it still had to do is done
        return res


@pytest.fixture
def psu(monkeypatch):
    c = _Cli(monkeypatch, SUPPLY)
    yield c
    c.engine.close()


@pytest.fixture
def load(monkeypatch):
    c = _Cli(monkeypatch, LOAD)
    yield c
    c.engine.close()


@pytest.mark.parametrize("times", [1, 2])
def test_off_with_a_voltage_never_raises_a_live_supply(psu, times):
    """Seemingly off, then on again when the setting is about to go out: nothing is set."""
    psu.sim.press("CH1", True)
    psu.lies(times, ignored=50)
    res = psu.run("psu", "set", SUPPLY, "--off", "--voltage", "30")
    assert res.exit_code == 2, res.output
    assert psu.sim.is_on("CH1") and psu.sim.setting("CH1")[0] == 5
    assert psu.engine.view().output("CH1").needs_off


@pytest.mark.parametrize("times", [1, 2])
def test_off_with_a_mode_never_switches_a_load_back_on(load, times):
    load.sim.press(LOAD_INPUT, True)
    load.lies(times, ignored=1)
    load.run("load", "set", LOAD, "--off", "--mode", "CR", "--level", "10")
    assert load.sim.on_history(LOAD_INPUT) == [True, False]


def test_a_supply_off_with_settings_does_both(psu):
    psu.sim.press("CH1", True)
    res = psu.run("psu", "set", SUPPLY, "--off", "--voltage", "30", "--current", "0.5")
    assert res.exit_code == 0, res.output
    assert not psu.sim.is_on("CH1") and psu.sim.setting("CH1") == (30, 0.5)


def test_a_load_off_with_settings_does_both(load):
    load.sim.press(LOAD_INPUT, True)
    res = load.run("load", "set", LOAD, "--off", "--mode", "CR", "--level", "10")
    assert res.exit_code == 0, res.output
    assert not load.sim.is_on(LOAD_INPUT) and (load.sim.load_mode, load.sim.level("CR")) == ("CR", 10)


@pytest.mark.parametrize("bad", [("--level", "1e9"), ("--mode", "XX")])
def test_a_load_goes_off_whatever_is_wrong_with_the_settings(load, bad):
    load.sim.press(LOAD_INPUT, True)
    assert load.run("load", "set", LOAD, "--off", *bad).exit_code != 0
    assert not load.sim.is_on(LOAD_INPUT)


def test_a_plugin_with_only_the_plain_methods_still_gets_its_off_first(monkeypatch):
    calls = []

    class Plugin:
        channels = ("CH1",)

        def set_output(self, ch, on):
            calls.append(("output", on))

        def set_voltage(self, ch, v):
            calls.append(("voltage", v))

        def read_output(self, _ch):
            raise DsoError("not read here")

        def close(self):
            pass
    monkeypatch.setattr(REGISTRY, "open_driver", lambda *_a, **_k: Plugin())
    CliRunner().invoke(main, ["psu", "set", SUPPLY, "--off", "--voltage", "3"])
    assert calls == [("output", False), ("voltage", 3.0)]


@pytest.mark.parametrize("ignored, outcome", [(0, "confirmed"), (50, "failed")])
def test_psu_off_says_what_the_last_look_says(psu, ignored, outcome):
    """All outputs off, one after the other: CH1 is on again when CH2 is read back."""
    psu.sim.press("CH1", True)

    def hook(cmd, _conn):
        if cmd == "OUTPut CH2,OFF":
            psu.sim.hook = None
            psu.sim.press("CH1", True)
            psu.sim.ignore("OUTPut CH1,OFF", ignored)
    psu.sim.hook = hook
    res = psu.run("psu", "off", SUPPLY)
    assert json.loads(res.output.splitlines()[0])["outputs"]["CH1"] == outcome, res.output
    assert psu.sim.is_on("CH1") is (outcome == "failed") and (res.exit_code == 0) is (outcome == "confirmed")


# ---- X3: opened again after it was closed -------------------------------------------------------------------------
@pytest.mark.parametrize("ended", ["close", "abandon"])
def test_a_driver_opened_again_after_it_was_closed_is_ended_by_its_block(ended):
    d = open_output_driver(REGISTRY.get(SUPPLY).profile, fake=True)
    engines = []
    with pytest.raises(RuntimeError, match="the block's own"), d:
        getattr(d, ended)()
        d.reconnect()
        engines.append(d.transport.engine)
        d.set_output("CH1", True)
        raise RuntimeError("the block's own")
    assert d.sim.on_history("CH1") == [True, False]
    assert d.session not in engines[0]._sessions


def test_a_driver_opened_again_takes_the_keep_option():
    d = open_output_driver(REGISTRY.get(SUPPLY).profile, fake=True)
    d.close()
    d.reconnect()
    try:
        d.keep_outputs_on = True
        assert d.transport.engine._sessions[d.session].keep_outputs_on
    finally:
        d.close()


def test_a_driver_that_could_not_be_opened_again_stays_closed():
    d = open_output_driver(REGISTRY.get(SUPPLY).profile, fake=True)

    def refused():
        raise DsoError("no service")
    with pytest.raises(RuntimeError, match="the block's own"), d:
        d.close()
        d._reopen = refused
        with pytest.raises(DsoError, match="no service"):
            d.reconnect()
        raise RuntimeError("the block's own")


# ---- X9: what only a person can confirm off -----------------------------------------------------------------------
@pytest.fixture
def drv():
    b = Bench()
    d = SupplyDriver(b.profile, LocalBackend(b.engine, name="script", owns_engine=False), sim=b.sim)
    yield d
    b.engine.close()


def _said(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records
                     if r.levelno >= logging.WARNING and r.name == "metrideck.outputs.driver")


@pytest.mark.parametrize("fails", [False, True])
def test_a_block_says_what_it_could_not_confirm_off(drv, caplog, fails):
    drv.sim.ignore("OUTPut CH3,OFF", 50)
    try:
        with drv.preserved():
            drv.set_output("CH3", True)
            if fails:
                raise KeyError("the block's own")
    except KeyError:
        assert fails
    assert "CH3" in _said(caplog) and "look at it" in _said(caplog)
    assert any("CH3" in note for note in drv.last_preserved.notes)
    assert drv.sim.is_on("CH3") and drv.view().output("CH3").needs_off


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("ch, ignored", [("CH3", 50), ("CH1", 50)])
def test_the_end_of_a_with_block_says_what_may_still_be_on(drv, caplog, fails, ch, ignored):
    """Its result has nowhere to go: `close()` returns it, `with` drops it."""
    try:
        with drv:
            drv.set_output(ch, True)
            drv.sim.ignore(f"OUTPut {ch},OFF", ignored)
            with pytest.raises(DsoError) if ch == "CH1" else _nothing():
                drv.set_output(ch, False)               # does not take: owed at any end
            caplog.clear()
            if fails:
                raise KeyError("the block's own")
    except KeyError:
        assert fails
    assert ch in _said(caplog) and "may still be ON" in _said(caplog)


def test_a_with_block_that_leaves_nothing_open_says_nothing(drv, caplog):
    with drv:
        drv.set_output("CH1", True)
        drv.set_output("CH1", False)
    assert not _said(caplog)


class _nothing:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False
