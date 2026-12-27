"""A board's port in other hands: MetriDeck asks nothing meanwhile, and afterwards begins as after a restart of the service."""
from __future__ import annotations

import pytest

from metrideck.errors import ControlDenied, DsoError, StaleDecision

from .rig import MODULE, Rig

WINDOW = "the MetriDeck window"
ON_AND_FAST = {"dut_power": "on", "fan": 0.0}


class Port:
    def __init__(self, rig: Rig) -> None:
        self.rig, self.why = rig, ""
        rig.io.loan.begin(WINDOW, self.close)

    def close(self, why: str) -> None:
        self.why = why

    def types(self, **outputs) -> None:
        self.rig.io.loan.before_typing()
        self.rig.board.outputs.update(outputs)


@pytest.fixture(params=["text", "module"])
def rig(request):
    made = Rig(**{"text": MODULE} if request.param == "module" else {})
    made.io.refresh(window := made.session("MetriDeck", window=True))
    made.window = window
    return made


def test_nothing_is_asked_meanwhile(rig):
    port, asked = Port(rig), len(rig.board.received)
    rig.pass_time(60)
    script = rig.session()
    rig.pass_time(60)
    assert len(rig.board.received) == asked and rig.saved == []
    assert not rig.io.free() and rig.io.view().note == "The MetriDeck window has its port open as a terminal."
    with pytest.raises(DsoError, match="^fixture cannot be used just now: the MetriDeck window has its port open as a terminal$"):
        rig.io.set(script, "dut_power", "on")
    rig.io.loan.end("it was closed")
    rig.pass_time(0.5)
    assert port.why == "it was closed" and rig.io.view().contact == "open" and rig.io.view().note == ""
    rig.io.set(script, "dut_power", "on")


def test_a_window_that_was_in_control_is_not_any_more(rig):
    rig.io.set(rig.window, "dut_power", "on")
    rig.io.set(rig.window, "dut_power", "off")
    script = rig.session()
    with pytest.raises(ControlDenied, match="controlled by the MetriDeck window"):
        rig.io.set(script, "dut_power", "on")
    rig.io.end_session(script, clean=True)
    Port(rig)
    with pytest.raises(DsoError, match="has its port open as a terminal"):
        rig.io.set(rig.session(), "dut_power", "on")
    rig.io.loan.end("it was closed")
    rig.io.set(rig.window, "dut_power", "on")
    assert rig.board.outputs["dut_power"] == "on"


def test_a_loan_invalidates_decisions_even_while_the_terminal_is_open(rig):
    before = rig.clock.now
    rig.pass_time(0.1)
    Port(rig)
    during = rig.clock.now
    rig.pass_time(0.1)
    rig.io.loan.end("done")
    for when in (before, during):
        with pytest.raises(StaleDecision):
            rig.io.set(rig.window, "dut_power", "on", decided_at=when)


def test_only_the_window_in_control_may_borrow(rig):
    other = rig.session("another", window=True, pid=17)
    rig.io.set(other, "dut_power", "on")
    rig.io.set(other, "dut_power", "off")
    with pytest.raises(DsoError, match="another"):
        rig.io.loan.begin(WINDOW, lambda why: None, pid=19)
    rig.io.loan.begin(WINDOW, lambda why: None, pid=17)


def test_what_was_typed_is_undone_first(rig):
    port = Port(rig)
    port.types(**ON_AND_FAST)
    assert {name for record in rig.saved[-1][0] for name in record["outputs"]} == {"dut_power", "fan"}
    rig.pass_time(1)
    assert rig.board.outputs["fan"] == 0.0
    rig.io.loan.end("it was closed")
    rig.pass_time(3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0} and rig.saved[-1][0] == []
    assert not rig.io.what_is_away()


def test_one_that_hears_and_cannot_be_heard_is_left_to_its_timer():
    """As after a restart of the service: with `keepalive: any`, asking it who it is would keep its timer going."""
    rig = Rig(MODULE)
    port = Port(rig)
    rig.pass_time(100)
    port.types(**ON_AND_FAST)
    rig.board.mute = True
    rig.io.loan.end("it was closed")
    rig.pass_time(9)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    assert "should have gone safe by itself" in rig.io.view().note


def test_nobody_says_that_a_timer_runs_which_nobody_has_started():
    """With signs of life of its own, it only starts with one of them, and a person types none."""
    rig = Rig()
    port = Port(rig)
    port.types(**ON_AND_FAST)
    rig.board.silent = True
    rig.io.loan.end("it was closed")
    for of in (rig, rig.restart_of_the_service()):
        of.pass_time(20)
        assert of.io.view().note.endswith("These may still be on: dut_power, fan.")


@pytest.mark.parametrize("restarts", [False, True])
def test_who_cannot_be_reached_can_be_tried_again_at_once(rig, restarts):
    """To find out why it does not say who it is, a person has to get at it, and that MetriDeck cannot make it safe is just what
    is wrong."""
    Port(rig).types(**ON_AND_FAST)
    rig.board.silent = True
    rig.io.loan.end("it was closed")
    Port(rig)                                                           # (nothing has been asked yet)
    rig.io.loan.end("it was closed")
    rig.pass_time(20)
    assert rig.io.view().contact == "lost"
    rig = rig.restart_of_the_service() if restarts else rig
    port = Port(rig)
    port.types()
    rig.board.silent = False
    rig.pass_time(20)
    assert rig.io.view().note == "The MetriDeck window has its port open as a terminal."
    rig.io.loan.end("it was closed")
    rig.pass_time(1)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0} and not rig.io.what_is_away()


def test_what_a_script_has_left_on_keeps_the_port_even_out_of_reach(rig):
    Port(rig).types(**ON_AND_FAST)
    rig.io.loan.end("it was closed")
    rig.pass_time(1)
    script = rig.session()
    rig.io.set(script, "dut_power", "on")
    rig.board.silent = True
    rig.pass_time(20)
    rig.io.end_session(script, clean=True)
    with pytest.raises(DsoError, match="^MetriDeck needs the port to make dut_power, fan safe$"):
        Port(rig)


def test_a_board_that_is_there_and_does_not_go_safe_keeps_its_port(rig):
    """MetriDeck can get at it, so it goes on trying."""
    Port(rig).types(**ON_AND_FAST)
    rig.board.stuck["dut_power"] = "on"
    rig.io.loan.end("it was closed")
    rig.pass_time(5)
    assert rig.io.view().contact == "open" and [out.name for out in rig.io._outs.values() if out.by_hand] == ["dut_power"]
    with pytest.raises(DsoError, match="^MetriDeck needs the port to make dut_power safe$"):
        Port(rig)


def test_only_who_has_the_port_gives_it_back(rig):
    before = Port(rig)
    rig.io.loan.end("it was closed", of=before.close)
    port = Port(rig)
    rig.io.loan.end("it was closed", of=before.close)
    assert port.why == "" and rig.io.loan.to == WINDOW


def test_stopping_refuses_new_lines_before_waiting_for_any_serial_port(rig):
    port = Port(rig)
    port.types(**ON_AND_FAST)
    rig.io.nothing_more("the service is stopping")
    assert port.why == ""  # this phase must never wait for the OS to release a port
    with pytest.raises(DsoError, match="the service is stopping"):
        port.types(**ON_AND_FAST)
    rig.io.make_safe_and_close("the service is stopping")
    assert port.why == "the service is stopping"
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}


def test_once_the_service_stops_nobody_gets_it_any_more(rig):
    port = Port(rig)
    port.types(**ON_AND_FAST)
    results = rig.io.make_safe_and_close("the MetriDeck service is stopping")
    assert port.why == "the MetriDeck service is stopping" and [r.outcome for r in results] == ["confirmed"] * 2
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    again = rig.restart_of_the_service()
    again.io.nothing_more("the MetriDeck service is stopping")
    with pytest.raises(DsoError, match="the MetriDeck service is stopping"):
        Port(again)


def test_a_safe_state_while_somebody_is_just_opening_it(rig):
    """The lock comes first: whoever opens it a moment later is refused, so nobody has to be asked twice for the port."""
    refused = []

    def another_window(why: str) -> None:
        try:
            rig.io.loan.begin(WINDOW, lambda why: None)
        except DsoError as exc:
            refused.append(str(exc))
    rig.io.loan.begin(WINDOW, another_window)
    assert {r.outcome for r in rig.io.safe_state("bench").results} == {"confirmed"}
    assert len(refused) == 1


def test_a_line_after_somebody_has_taken_the_port_back_marks_nothing(rig):
    port = Port(rig)
    rig.io.safe_state("bench")
    port.types()
    assert not rig.io.what_is_away()
