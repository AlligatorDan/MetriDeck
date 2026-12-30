"""Registers by number, on their way through the service. (What they mean for the module: `auxio.test_raw_registers`.)"""
from __future__ import annotations

import logging
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.errors import DsoError, ExchangeFailed, SafeStateLatched

from auxio.rig import MODULE

from .conftest import wait_until
from .test_io_typed import in_thread, state


@pytest.fixture
def io(make_io):
    return make_io(MODULE)


@pytest.fixture
def window(io):
    return io.client("MetriDeck", kind="gui")


def test_a_register_is_written_and_read(io, window):
    window.write_register(1, "register", 4, [400])
    assert state(window, "fan") == ("away", 40.0, "MetriDeck") and window.registers(1, "register", 4, 1) == [400]
    window.write_register(1, "coil", 0, [1])
    assert io.board.outputs == {"dut_power": "on", "fan": 40.0}
    window.close()                                              # it knows of both, so they stay
    assert io.board.outputs == {"dut_power": "on", "fan": 40.0}


def test_two_thousand_coils(io, window):
    io.board.places[1, "coil"] = {n: n % 2 for n in range(1, 2000)}
    assert window.registers(1, "coil", 0, 2000) == [n % 2 for n in range(2000)]


def test_a_script_may_look_and_not_write(io, window):
    script = io.client("ripple_test.py")
    window.write_register(1, "register", 4, [400])
    assert script.registers(1, "register", 4, 1) == [400]
    with pytest.raises(DsoError, match="^registers are written by hand in the MetriDeck window only$"):
        script.write_register(1, "register", 4, [500])
    assert io.board.outputs["fan"] == 40.0


def test_what_the_window_does_not_know_of_goes_off(io, window):
    window._ask("io_write_register", device=1, table="coil", address=0, words=[1], decided_at=window._when_decided())
    window.close()
    assert io.board.outputs["dut_power"] == "off"


def test_the_window_crashes(io, window):
    window.write_register(1, "coil", 0, [1])
    window.abort()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)


def test_errors_are_what_they_were(io, window):
    with pytest.raises(ValueError, match="at most 125 registers"):
        window.registers(1, "register", 0, 126)
    with pytest.raises(ValueError, match="a discrete input can only be read"):
        window.write_register(1, "discrete_input", 0, [1])
    with pytest.raises(ExchangeFailed, match="no reply within"):
        window.registers(7, "register", 0, 1)
    with pytest.raises(DsoError, match="count must be a whole number, not 1.5"):
        window._ask("io_registers", device=1, table="register", address=0, count=1.5)
    for words in (None, "1", [1.5], [True]):
        with pytest.raises(DsoError, match="a list of whole numbers"):
            window._ask("io_write_register", device=1, table="coil", address=0, words=words, decided_at=window._when_decided())
    window.safe_state()
    with pytest.raises(SafeStateLatched):
        window.write_register(1, "coil", 0, [1])


def test_one_decided_before_a_safe_state_is_not_written(io, window):
    decided = steady()
    window.safe_state()
    window.rearm(window.view().stop_revision)
    with window.decided(decided), pytest.raises(DsoError, match="decided before a Safe State"):
        window.write_register(1, "coil", 0, [1])
    assert io.board.outputs["dut_power"] == "off"


def test_a_safe_state_does_not_wait_for_ten_questions(make_io):
    """Each has half a second, and nobody answers: the eight left take 4 s. The Safe State starts after the one that is
    under way."""
    io = make_io(MODULE)
    window, other = io.client("MetriDeck", kind="gui"), io.client("somebody")
    window.write_register(1, "coil", 0, [1])
    asked = []

    def ten_questions() -> None:
        for _ in range(10):
            with pytest.raises(DsoError):
                window.registers(7, "register", 0, 1)
            asked.append(time.perf_counter())
    asking, _said = in_thread(ten_questions)
    wait_until(lambda: len(asked) == 2, timeout=5)
    pressed = time.perf_counter()
    other.safe_state()
    took = time.perf_counter() - pressed
    assert io.board.outputs["dut_power"] == "off" and took < 2.5
    asking.join(10)
    assert len(asked) == 10


def test_it_is_in_the_log_of_the_service(io, window, caplog):
    with caplog.at_level(logging.INFO):
        window.write_register(1, "register", 4, [400])
        window.registers(1, "register", 4, 1)
    assert [m for m in caplog.messages if " typed " in m] == ["fixture: MetriDeck typed register 4 = [400], device 1"]


def test_a_board_that_speaks_text(make_io):
    io = make_io()
    with pytest.raises(ValueError, match="it has lines, and no registers"):
        io.client("MetriDeck", kind="gui").registers(1, "register", 0, 1)
