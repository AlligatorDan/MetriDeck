"""What a person types in the window, on its way through the service. (What it means for the board: `auxio.test_typed_lines`.)"""
from __future__ import annotations

import contextlib
import logging
import threading

import pytest

from metrideck.errors import DsoError, SafeStateLatched

from auxio.rig import MODBUS
from outputs.rig import Pause, in_thread

from .conftest import wait_until


@pytest.fixture
def window(io):
    return io.client("MetriDeck", kind="gui")


def state(client, name: str = "dut_power") -> tuple:
    out = client.view().output(name)
    return out.state, out.value, out.responsible


def test_it_is_sent_and_the_window_answers_for_what_it_does(io, window):
    assert window.type_line("K1 1") == ["OK"]
    assert state(window) == ("away", "on", "MetriDeck")
    assert [(m.way, m.text) for m in window.watch(0).messages if m.cause == "typed"] == [(">", "K1 1"), ("<", "OK")]


def test_only_from_the_window(io):
    script = io.client("ripple_test.py")
    with pytest.raises(DsoError, match="^lines are typed in the MetriDeck window only$"):
        script.type_line("K1 1")
    assert "K1 1" not in io.board.received


def test_what_the_window_knows_of_stays_on_after_a_proper_end(io, window):
    window.type_line("K1 1")
    window.close()
    assert io.board.outputs["dut_power"] == "on"


def test_what_it_does_not_know_of_goes_off(io, window):
    """The answer never got there."""
    window._ask("io_line", text="K1 1", decided_at=window._when_decided())
    window.close()
    assert io.board.outputs["dut_power"] == "off"


def test_the_window_crashes(io, window):
    window.type_line("K1 1")
    window.abort()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)


def test_the_window_crashes_while_the_board_is_still_to_answer(io, window):
    pause = Pause()
    io.board.before = lambda _n, line: line == "K1 1" and pause()

    def types() -> None:
        with contextlib.suppress(DsoError):
            window.type_line("K1 1")
    typing = threading.Thread(target=types)
    typing.start()
    assert pause.inside.wait(5)
    window.abort()
    pause.go.set()
    wait_until(lambda: io.io.view().controller is None and io.board.outputs["dut_power"] == "off", timeout=10)
    typing.join(5)
    assert io.board.received.count("K1 1") == 1


def test_what_cannot_be_sent_is_a_value_error_here_too(io, window):
    with pytest.raises(ValueError, match="one line at a time"):
        window.type_line("K1 1\nFAN 40")
    with pytest.raises(ValueError, match="there is nothing to send"):
        window.type_line(" ")
    with pytest.raises(DsoError, match="which text"):
        window._ask("io_line", decided_at=window._when_decided())


def test_a_character_that_cannot_be_sent(io, window):
    with pytest.raises(ValueError, match="cannot be sent"):
        window.type_line("caf\ud800")
    assert window.type_line("K1 1") == ["OK"], "and the connection is fine"


def test_other_characters_arrive_as_they_were_typed(io, window):
    window.type_line("NAME Prüfplatz 3 °C ✓")
    assert "NAME Prüfplatz 3 °C ✓" in io.board.received


def test_one_decided_before_a_safe_state_is_not_sent(io, window):
    from metrideck.auxio.contact import steady

    decided = steady()
    window.safe_state()
    window.rearm(window.view().stop_revision)
    with window.decided(decided), pytest.raises(DsoError, match="decided before a Safe State"):
        window.type_line("K1 1")
    assert "K1 1" not in io.board.received
    window.safe_state()
    with pytest.raises(SafeStateLatched):
        window.type_line("K1 1")


def test_a_modbus_module_has_no_lines(make_io):
    io = make_io(MODBUS)
    with pytest.raises(ValueError, match="speaks Modbus: it has registers, and no lines"):
        io.client("MetriDeck", kind="gui").type_line("K1 1")


def test_a_board_that_answers_with_a_flood(io, window):
    """More than one answer of the service can hold: the terminal has it from the messages anyway."""
    window.refresh()

    def flood(_n: int, line: str) -> None:
        if line == "DUMP":
            for _ in range(900):
                io.board._streams[-1].says("é".encode() * 990 + b"\r\n", io.board.clock())
    io.board.before = flood
    said = window.type_line("DUMP")
    assert 20 < len(said) <= 901 and state(window)[0] == "safe"


def test_it_is_in_the_log_of_the_service(io, window, caplog):
    with caplog.at_level(logging.INFO):
        window.type_line("K1 1")
    assert "fixture: MetriDeck typed 'K1 1'" in caplog.messages


def test_others_go_on_meanwhile(io, window):
    """A question of another program waits until the board has answered, and no longer."""
    other = io.client("reader")
    typing, said = in_thread(lambda: window.type_line("HELLO"))
    wait_until(lambda: "HELLO" in io.board.received, timeout=5)
    assert other.view().controller_name == "MetriDeck"
    assert other.read("t_board").value == 55.0
    typing.join(5)
    assert said == [["ERR what is HELLO"]]
