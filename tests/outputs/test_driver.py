"""`SupplyDriver` and `LoadDriver` on a simulated instrument (an engine of their own, virtual time)."""
from __future__ import annotations

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.protocols import ElectronicLoad, PowerStimulus
from metrideck.errors import ControlEnded, DsoError, SafeStateLatched
from metrideck.outputs.driver import LoadDriver, SupplyDriver, open_output_driver


def _open(model: str = "siglent-spd3303x", **kw):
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
        assert not psu.can_report("CH3")


def test_a_simulated_load_is_an_electronic_load():
    with _open("siglent-sdl1020x") as load:
        assert isinstance(load, LoadDriver) and isinstance(load, ElectronicLoad)
        load.apply_input(mode="CC", level=0.5, on=True)
        reading = load.read_input()
        assert reading.input_on is True and reading.mode == "CC" and reading.level_set == pytest.approx(0.5)


def test_limits_are_value_errors():
    with _open() as psu, pytest.raises(ValueError, match="exceeds the profile limit"):
        psu.set_voltage("CH1", 99.0)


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


def test_preserved_restores_settings_and_keeps_an_explicit_off():
    with _open() as psu:
        psu.apply_output("CH1", volts=5.0, amps=1.0, on=True)
        psu.apply_output("CH2", volts=3.0, on=True)
        with psu.preserved():
            psu.set_voltage("CH1", 2.0)
            psu.set_output("CH2", False)
        assert psu.sim.setting("CH1")[0] == pytest.approx(5.0) and psu.sim.is_on("CH1")
        assert not psu.sim.is_on("CH2")


def test_preserved_never_masks_the_block_exception():
    with _open() as psu:
        psu.set_output("CH1", True)
        with pytest.raises(KeyError), psu.preserved():
            psu.set_voltage("CH1", 2.0)
            raise KeyError("x")
        assert not psu.sim.is_on("CH1")         # an abnormal end: restored, but not switched on again
        assert psu.sim.setting("CH1")[0] == pytest.approx(5.0)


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
            psu.query("OUTPut CH1,ON")


def test_a_real_supply_needs_a_registered_name():
    with pytest.raises(DsoError, match="register it first"):
        open_output_driver(REGISTRY.get("siglent-spd3303x").profile, "tcp://10.0.0.5:5025")
    with pytest.raises(DsoError, match="never directly"):
        open_output_driver(REGISTRY.get("siglent-spd3303x").profile, "tcp://10.0.0.5:5025",
                           instrument_id="psu1", options={"direct": True})


def test_readings_for_a_log_and_the_snapshot():
    with _open() as psu:
        psu.apply_output("CH1", volts=5.0, amps=0.5, on=True)
        readings = psu.read_measurements(["CH1.voltage", "CH1.current", "CH9.voltage"])
        assert set(readings) == {"CH1.voltage", "CH1.current"} and readings["CH1.voltage"].unit == "V"
        snap = psu.snapshot()
        assert snap["CH1 V set"] == "5 V" and snap["CH1 output"] == "on"
    with _open("siglent-sdl1020x") as load:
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

    drv = open_output_driver(REGISTRY.get("siglent-spd3303x").profile, fake=True, name="python")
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
        psu.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("cable"))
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
        psu.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("cable"))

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
            if cmd == "OUTPut CH1,ON":
                seen.append(psu.output_state("CH1"))
        psu.sim.hook = hook
        psu.set_output("CH1", True)
        psu.sim.hook = None
        assert seen and seen[0].on is None and seen[0].may_be_on
        assert psu.output_state("CH1").on is True               # looked at again once it was done
    finally:
        psu.close(clean=False)
