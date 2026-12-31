"""The instrument simulator the output-safety tests run against: its physical state is its own, never the
engine's, and every fault the design names can be injected deterministically."""
from __future__ import annotations

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, ScopeTimeout
from metrideck.outputs.sim import SimInstrument


def _sim(model: str = "siglent-spd3303x", **kw) -> SimInstrument:
    return SimInstrument(REGISTRY.get(model).profile, **kw)


def test_a_supply_follows_its_own_commands_and_reports_them():
    sim = _sim()
    link = sim.connect()
    link.write("CH1:VOLTage 3.3000")
    link.write("CH1:CURRent 0.5000")
    link.write("OUTPut CH1,ON")
    assert sim.is_on("CH1") and not sim.is_on("CH2")
    assert float(link.query("CH1:VOLTage?")) == pytest.approx(3.3)
    assert int(link.query("SYSTem:STATus?"), 16) & (1 << 4)
    assert float(link.query("MEASure:VOLTage? CH1")) == pytest.approx(3.3)
    link.write("OUTPut CH1,OFF")
    assert not sim.is_on("CH1")
    assert float(link.query("MEASure:VOLTage? CH1")) == 0.0


def test_a_switch_only_output_can_be_switched_but_not_read():
    sim = _sim()
    link = sim.connect()
    link.write("OUTPut CH3,ON")
    assert sim.is_on("CH3")
    assert int(link.query("SYSTem:STATus?"), 16) == 0


def test_a_load_changes_mode_and_level_and_switches_its_input():
    sim = _sim("siglent-sdl1020x")
    link = sim.connect()
    link.write(":SOURce:FUNCtion VOLTage")
    link.write(":SOURce:VOLTage:LEVel:IMMediate 5.0000")
    link.write(":SOURce:INPut:STATe 1")
    assert sim.is_on("input") and sim.load_mode == "CV" and sim.level("CV") == 5.0
    assert link.query(":SOURce:FUNCtion?") == "VOLTage"
    assert link.query(":SOURce:INPut:STATe?") == "1"


def test_an_unknown_query_gets_no_answer():
    link = _sim().connect()
    with pytest.raises(ScopeTimeout):
        link.query("BOGUS?")


def test_the_trace_keeps_physical_truth_apart_from_the_conversation():
    sim = _sim()
    link = sim.connect()
    link.write("OUTPut CH1,ON")
    link.query("SYSTem:STATus?")
    kinds = [e.kind for e in sim.trace]
    assert kinds == ["recv", "exec", "physical", "recv", "exec", "reply"]
    assert sim.on_history("CH1") == [True]


def test_an_ignored_command_is_received_and_never_executed():
    sim = _sim()
    sim.ignore("OUTPut CH1,ON")
    link = sim.connect()
    link.write("OUTPut CH1,ON")
    assert not sim.is_on("CH1")
    link.write("OUTPut CH1,ON")
    assert sim.is_on("CH1")                 # once only


def test_a_delayed_command_runs_later_even_after_its_connection_closed():
    sim = _sim()
    sim.delay("OUTPut CH1,ON")
    old = sim.connect()
    old.write("OUTPut CH1,ON")
    old.close()
    new = sim.connect()
    new.write("OUTPut CH1,OFF")
    assert int(new.query("SYSTem:STATus?"), 16) == 0       # a fresh, true OFF reply
    sim.run_delayed()
    assert sim.is_on("CH1")                 # and still the old ON took effect afterwards


def test_a_failure_before_sending_leaves_the_instrument_untouched():
    sim = _sim()
    sim.fail("OUTPut CH1,ON", when="before", exc=DsoError("cable pulled"))
    link = sim.connect()
    with pytest.raises(DsoError):
        link.write("OUTPut CH1,ON")
    assert not sim.is_on("CH1") and link.lost


def test_a_failure_after_sending_has_still_switched():
    sim = _sim()
    sim.fail("OUTPut CH1,ON", when="after", exc=DsoError("reset by peer"))
    link = sim.connect()
    with pytest.raises(DsoError):
        link.write("OUTPut CH1,ON")
    assert sim.is_on("CH1") and link.lost


def test_an_interrupt_during_a_query_leaves_its_reply_for_the_next_one():
    sim = _sim()
    sim.fail("SYSTem:STATus?", when="reply", exc=KeyboardInterrupt())
    link = sim.connect()
    link.write("OUTPut CH1,ON")
    with pytest.raises(KeyboardInterrupt):
        link.query("SYSTem:STATus?")
    assert link.query("CH2:VOLTage?") == "0x0010"           # the stale answer arrives now


def test_a_reply_can_be_replaced_with_garbage():
    sim = _sim()
    sim.reply("SYSTem:STATus?", "ERR -113")
    assert sim.connect().query("SYSTem:STATus?") == "ERR -113"


def test_a_slow_relay_reports_the_old_state_for_a_while():
    sim = _sim("siglent-sdl1020x")
    sim.lag("input", reads=1)
    link = sim.connect()
    link.write(":SOURce:INPut:STATe 1")
    assert link.query(":SOURce:INPut:STATe?") == "0"
    assert link.query(":SOURce:INPut:STATe?") == "1"


def test_front_panel_and_identity_changes_come_from_outside():
    sim = _sim()
    link = sim.connect()
    sim.press("CH2", True)
    assert int(link.query("SYSTem:STATus?"), 16) & (1 << 5)
    first = link.query("*IDN?")
    sim.replace_unit(serial="SIM-002")
    assert link.query("*IDN?") != first and "SPD3303" in link.query("*IDN?")


def test_a_closed_connection_cannot_be_used():
    link = _sim().connect()
    link.close()
    with pytest.raises(DsoError):
        link.write("OUTPut CH1,OFF")


@pytest.mark.parametrize("model", ["siglent-spd3303x", "siglent-sdl1020x", "owon-spe6103", "kiprim-dc310s",
                                   "owon-oel3015"])
def test_every_query_of_a_bundled_profile_is_answered(model):
    sim = _sim(model)
    link = sim.connect()
    for name, spec in sim.profile.commands.items():
        if spec.query:
            for ch in (sim.profile.channels or ("CH1",)):
                assert link.query(spec.query.format(ch=ch)), name
