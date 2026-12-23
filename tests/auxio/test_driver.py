"""An I/O board in a script: `open_instrument`."""
from __future__ import annotations

import pytest

import metrideck
from metrideck import DsoError, ExchangeFailed, IoDriver, Reading, SafeStateError, SafeStateLatched, open_instrument
from metrideck.instruments.registry import add_instrument


def test_the_example_of_the_design(board_files):
    with open_instrument("bench-fixture", fake=True) as io:
        assert io.set("dut_power", "on") == "on"
        assert io.set("fan", 40) == 40.0
        io.run("move", steps=200)
        io.sim.set_input("t_board", 24.6)
        assert str(io.read("t_board")) == "24.6 degC"
        io.sim.set_input("t_board", "open")
        assert io.read("t_board").fault == "open" and io.read("t_board").value is None
    assert isinstance(io, IoDriver)
    assert io.sim.outputs["dut_power"] == "on"                  # it ended well, so that is on purpose
    assert "MOVE 200" in io.sim.received


def test_an_exception_in_the_block_makes_the_board_safe(board_files):
    with pytest.raises(ZeroDivisionError):
        with open_instrument("bench-fixture", fake=True) as io:
            io.set("dut_power", "on")
            1 / 0
    assert io.sim.outputs["dut_power"] == "off"


def test_an_exception_in_the_block_is_what_the_script_gets(board_files, caplog):
    with pytest.raises(ZeroDivisionError), open_instrument("bench-fixture", fake=True) as io:
        io.set("dut_power", "on")
        io.sim.stuck["dut_power"] = "on"
        1 / 0
    assert "dut_power" in caplog.text                           # and that it may still be on is said


def test_outputs_may_be_kept_on_purpose(board_files):
    with pytest.raises(ZeroDivisionError):
        with open_instrument("bench-fixture", fake=True, options={"keep_outputs_on": True}) as io:
            io.set("dut_power", "on")
            1 / 0
    assert io.sim.outputs["dut_power"] == "on"


def test_an_output_that_may_still_be_on_is_an_error(board_files):
    io = open_instrument("bench-fixture", fake=True)
    io.set("dut_power", "on")
    io.sim.stuck["dut_power"] = "on"
    for make_safe in (io.safe_state, io.all_safe):
        with pytest.raises(SafeStateError, match="dut_power") as e:
            make_safe()
        assert {r.channel: r.outcome for r in e.value.results} == {"dut_power": "failed", "fan": "confirmed"}


def test_safe_state_and_going_on(board_files):
    io = open_instrument("bench-fixture", fake=True)
    io.set("dut_power", "on")
    assert [r.outcome for r in io.safe_state()] == ["confirmed", "confirmed"]
    with pytest.raises(SafeStateLatched):
        io.set("dut_power", "on")
    io.rearm()
    assert io.set("dut_power", "on") == "on"
    revision = io.status().stop_revision
    io.safe_state()
    with pytest.raises(DsoError, match="another Safe State"):
        io.rearm(revision)


def test_what_else_a_script_can_ask(board_files):
    with open_instrument("bench-fixture", fake=True) as io:
        assert io.status().output("fan").state == "safe"
        assert io.status(refresh=False).contact == "open"
        assert set(io.check_timer(3.0)) == {"dut_power", "fan", "t_board", "lid"}
        assert io.sim.history == []
        io.sim.refuses["K1 1"] = "interlock"
        with pytest.raises(ExchangeFailed, match="interlock"):
            io.set("dut_power", "on")
        assert "interlock" in io.errors()[-1].why
        assert isinstance(io.read("lid"), Reading)


def test_settings_for_the_simulated_board(board_files):
    with open_instrument("bench-fixture", fake=True, options={"timeout_s": 5}) as io:
        assert io.status().timeout_s == 5.0
    with pytest.raises(ValueError, match="timeout"):
        open_instrument("bench-fixture", fake=True, options={"timeot_s": 5})


@pytest.mark.parametrize("address, how", [("COM7", "bench-fixture COM7"), (None, "bench-fixture COM7")])
def test_a_real_board_only_by_its_registered_name(board_files, address, how):
    with pytest.raises(DsoError, match=f"metrideck instruments add {how}"):
        open_instrument("bench-fixture", address=address)


def test_settings_of_a_real_board_are_given_when_it_is_added(board_files):
    add_instrument("bench-fixture", "COM7", id="fixture", options={"timeout_s": 1})
    with pytest.raises(ValueError, match="timeout_s.*when it is added"):
        open_instrument("fixture", options={"timeout_s": 5})
    with pytest.raises(DsoError, match="service"):
        open_instrument("fixture", options={"direct": True})


def test_the_names_are_exported():
    assert {"IoDriver", "Reading", "ExchangeFailed"} <= set(metrideck.__all__)
