"""`SupplyDriver` and `LoadDriver` on a simulated instrument (an engine of their own, virtual time)."""
from __future__ import annotations

import logging

import numpy as np
import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.protocols import ElectronicLoad, PowerStimulus
from metrideck.errors import ControlEnded, DsoError, SafeStateLatched
from metrideck.outputs.driver import LoadDriver, LocalBackend, SupplyDriver, open_output_driver

from .rig import LOAD, ON1, SUPPLY, Bench, caught


def _open(model: str = SUPPLY, **kw):
    return open_output_driver(REGISTRY.get(model).profile, fake=True, **kw)


def test_a_simulated_supply_is_a_power_stimulus():
    with _open() as psu:
        assert isinstance(psu, SupplyDriver) and isinstance(psu, PowerStimulus)
        psu.set_voltage("CH1", 5.0)
        psu.set_current("ch1", 0.4)
        psu.set_output("CH1", True)
        reading = psu.read_output("CH1")
        assert reading.output_on is True and reading.voltage_set_v == pytest.approx(5.0)
        assert psu.sim.is_on("CH1")
        assert psu.output_state("CH1").on is True and psu.last_command("CH1") is True


def test_a_simulated_load_is_an_electronic_load():
    with _open(LOAD) as load:
        assert isinstance(load, LoadDriver) and isinstance(load, ElectronicLoad)
        load.apply_input(mode="CC", level=0.5, on=True)
        reading = load.read_input()
        assert reading.input_on is True and reading.mode == "CC" and reading.level_set == pytest.approx(0.5)


def test_limits_are_value_errors():
    with _open() as psu, pytest.raises(ValueError, match="exceeds the profile limit"):
        psu.set_voltage("CH1", 99.0)


@pytest.mark.parametrize("model", [SUPPLY, LOAD])
@pytest.mark.parametrize("was_on", [True, False])
@pytest.mark.parametrize("on", [0, 1, np.False_, "off", "on", ""])
def test_a_change_takes_only_true_false_or_none_for_on(model, was_on, on):
    """0 left the output on without a word, and "off" switched it on."""
    with _open(model) as drv:
        ch, change = ("CH1", lambda **kw: drv.apply_output("CH1", **kw)) if model == SUPPLY else ("input", drv.apply_input)
        change(on=was_on)
        before = len(drv.sim.trace)
        for ask in (lambda: change(on=on), lambda: drv._backend.engine.apply(drv.session, drv.auth, ch, on=on)
                    if model == SUPPLY else drv._backend.engine.apply_load(drv.session, drv.auth, on=on)):
            with pytest.raises(ValueError, match="on must be True, False or None"):
                ask()
        assert len(drv.sim.trace) == before and drv.sim.is_on(ch) is was_on


@pytest.mark.parametrize("model", [SUPPLY, LOAD])
@pytest.mark.parametrize("on, then", [(0, False), (np.False_, False), (None, False), (1, True), (np.True_, True), ("off", None),
                                      ("0", None), (2, None)])
def test_set_output_and_set_input_never_switch_on_for_what_is_not_true(model, on, then):
    with _open(model) as drv:
        ch, switch = ("CH1", lambda x: drv.set_output("CH1", x)) if model == SUPPLY else ("input", drv.set_input)
        for was_on in (False, True):
            switch(was_on)
            out = caught(lambda: switch(on))
            assert isinstance(out, ValueError) is (then is None), out
            assert drv.sim.is_on(ch) is (was_on if then is None else then)


def test_safe_state_latches_until_rearmed():
    with _open() as psu:
        psu.set_output("CH1", True)
        results = psu.safe_state()
        assert {r.channel: r.outcome for r in results}["CH1"] == "confirmed" and not psu.sim.is_on("CH1")
        with pytest.raises(SafeStateLatched):
            psu.set_output("CH1", True)
        psu.rearm()                             # the deliberate decision to go on
        psu.acknowledge_off("CH3")              # and a person's word for the output that cannot report
        psu.set_output("CH1", True)
        assert psu.sim.is_on("CH1")


def test_somebody_elses_off_ends_this_programs_control_until_it_decides_anew():
    with _open() as psu:
        psu.set_output("CH1", True)
        other = psu._backend.engine.open_session("other", pid=2)
        psu._backend.engine.apply(other, None, "CH1", on=False)
        with pytest.raises(ControlEnded):
            psu.set_output("CH1", True)
        psu.regain_control()
        psu.set_output("CH1", True)
        assert psu.sim.is_on("CH1")


def test_an_exception_in_the_block_switches_off_what_was_switched_on():
    psu = _open()
    sim = psu.sim
    with pytest.raises(RuntimeError), psu:
        psu.set_output("CH1", True)
        raise RuntimeError("the script failed")
    assert not sim.is_on("CH1")


def test_keep_outputs_on_survives_an_exception():
    psu = _open(options={"keep_outputs_on": True})
    with pytest.raises(RuntimeError), psu:
        psu.set_output("CH1", True)
        raise RuntimeError("the script failed")
    assert psu.sim.is_on("CH1")


def test_a_clean_close_leaves_outputs_as_they_are():
    psu = _open()
    psu.set_output("CH1", True)
    psu.close()
    assert psu.sim.is_on("CH1")


def test_unreportable_output_needs_acknowledgement():
    with _open() as psu:
        psu.set_output("CH3", True)
        psu.set_output("CH3", False)
        assert psu.view().output("CH3").needs_off
        psu.acknowledge_off("CH3")
        assert not psu.view().output("CH3").needs_off


def test_only_the_profile_own_queries():
    with _open() as psu:
        assert psu.identify().startswith("Siglent")
        with pytest.raises(DsoError, match="not one of"):
            psu.query(ON1)


def test_a_real_supply_needs_a_registered_name():
    with pytest.raises(DsoError, match="register it first"):
        open_output_driver(REGISTRY.get(SUPPLY).profile, "tcp://10.0.0.5:5025")
    with pytest.raises(DsoError, match="never directly"):
        open_output_driver(REGISTRY.get(SUPPLY).profile, "tcp://10.0.0.5:5025",
                           instrument_id="psu1", options={"direct": True})


def test_measure_only_once_per_log_row(monkeypatch):
    with _open() as psu:
        measured, status = [], psu.status

        def count(*, measure=False):
            measured.append(measure)
            return status(measure=measure)
        monkeypatch.setattr(psu, "status", count)
        psu.snapshot()
        psu.read_measurements()
        assert measured == [False, True]


def test_readings_for_a_log_and_the_snapshot():
    with _open() as psu:
        psu.apply_output("CH1", volts=5.0, amps=0.5, on=True)
        readings = psu.read_measurements(["CH1.voltage", "CH1.current", "CH9.voltage"])
        assert set(readings) == {"CH1.voltage", "CH1.current"} and readings["CH1.voltage"].unit == "V"
        snap = psu.snapshot()
        assert snap["CH1 V set"] == "5 V" and snap["CH1 output"] == "on"
    with _open(LOAD) as load:
        load.apply_input(mode="CC", level=0.5)
        assert set(load.read_measurements()) == {"voltage", "current", "power"}
        assert load.snapshot()["Mode"] == "CC"


def test_a_supply_is_a_log_source():
    from metrideck.datalog import ScpiProfileSource

    with _open() as psu:
        psu.apply_output("CH1", volts=5.0, amps=0.5, on=True)
        src = ScpiProfileSource(psu, "psu1")
        assert src.units(["CH1.voltage"]) == {"CH1.voltage": "V"}
        value, error = src.read(["CH1.voltage"])["CH1.voltage"]
        assert error is None and value is not None
        assert src.lost is None and src.identity().startswith("Siglent")
        with src.hold(1.0):
            pass


def test_metrideck_status_says_who_controls_a_supply_and_what_needs_attention():
    """`metrideck status` reads the engine's view that the service publishes for a supply or load."""
    from metrideck.cli import _status_line
    from metrideck.outputs.wire import to_wire

    drv = open_output_driver(REGISTRY.get(SUPPLY).profile, fake=True, name="python")
    try:
        drv.set_output("CH1", True)
        drv.set_output("CH3", True)
        drv.set_output("CH3", False)
        entry = {"port": "tcp://192.0.2.1:5025", "state": "open", "holder": None, "waiting": [],
                 "outputs": to_wire(drv.view())}
        line = _status_line("spd1", entry)
        assert "controlled by python (PID " in line
        assert "CH1 ON by python" in line and "CH3 OFF sent, not confirmed" in line and "CH2" not in line
        drv.safe_state()
        line = _status_line("spd1", {**entry, "outputs": to_wire(drv.view())})
        assert "after a Safe State" in line and "CH1" not in line
    finally:
        drv.close()


def test_output_state_after_a_failed_on_is_not_the_old_off():
    psu = _open()
    try:
        psu.status()
        assert psu.output_state("CH1").on is False
        psu.sim.fail(ON1, when="after", exc=OSError("cable"))
        with pytest.raises(DsoError):
            psu.set_output("CH1", True)
        state = psu.output_state("CH1")
        assert state.on is None and state.may_be_on
    finally:
        psu.close(clean=False)


def test_output_state_is_unknown_when_the_failure_cannot_even_be_looked_at():
    psu = _open()
    try:
        psu.status()
        psu.sim.fail(ON1, when="after", exc=OSError("cable"))

        def gone():
            raise DsoError("the service is gone")
        psu._backend.view = gone
        with pytest.raises(DsoError):
            psu.set_output("CH1", True)
        state = psu.output_state("CH1")
        assert state.on is None and state.may_be_on
    finally:
        del psu._backend.view
        psu.close(clean=False)


def test_output_state_while_an_on_is_on_its_way_is_not_the_old_off():
    psu = _open()
    try:
        psu.status()
        assert psu.output_state("CH1").on is False
        seen = []

        def hook(cmd, _conn):
            if cmd == ON1:
                seen.append(psu.output_state("CH1"))
        psu.sim.hook = hook
        psu.set_output("CH1", True)
        psu.sim.hook = None
        assert seen and seen[0].on is None and seen[0].may_be_on
        assert psu.output_state("CH1").on is True               # looked at again once it was done
    finally:
        psu.close(clean=False)


# ---- opened again after it was closed -------------------------------------------------------------------------------
@pytest.fixture
def drv():
    b = Bench()
    d = SupplyDriver(b.profile, LocalBackend(b.engine, name="script", owns_engine=False), sim=b.sim)
    yield d
    b.engine.close()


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


# ---- what only a person can confirm off is said ---------------------------------------------------------------------
def _said(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records
                     if r.levelno >= logging.WARNING and r.name == "metrideck.outputs.driver")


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
