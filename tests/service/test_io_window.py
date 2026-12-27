"""What the service tells the window about an I/O board: what has changed, its messages, and that the port is free."""
from __future__ import annotations

import contextlib
import threading
import time

import pytest

from metrideck.errors import DsoError

from auxio.rig import MODULE, TEXT
from outputs.rig import Pause, in_thread

from .conftest import wait_until

BOTH = pytest.mark.parametrize("board_text", [TEXT, MODULE], ids=["text", "modbus"])


@contextlib.contextmanager
def heard(client):
    """The status events that come from now on, as what each says about the board."""
    events: list[dict] = []
    stop = client._remote.subscribe(lambda e: events.append(e["status"]["instruments"]["fixture"]["io"])
                                    if e.get("event") == "status" else None)
    try:
        wait_until(lambda: events)
        yield events
    finally:
        stop()


def quiet(events: list, seconds: float = 0.4) -> None:
    """Until nothing has come for so long."""
    n = -1
    while n != len(events):
        n = len(events)
        time.sleep(seconds)


def open_streams(io) -> list:
    return [s for s in io.board._streams if not s.broken]


# ---- what has changed --------------------------------------------------------------------------------------------
@BOTH
def test_whoever_listens_hears_what_changes(io):
    c = io.client("window")
    with heard(c) as events:
        c.set("dut_power", "on")
        wait_until(lambda: events[-1]["controller_name"] == "window" and events[-1]["outputs"][0]["state"] == "away")
        c.set("dut_power", "off")
        wait_until(lambda: events[-1]["outputs"][0]["state"] == "safe")
        stop = c.safe_state()
        wait_until(lambda: events[-1]["latched"] and events[-1]["controller"] is None)
        c.rearm(stop.revision)
        wait_until(lambda: not events[-1]["latched"])
        io.board.unplug()
        wait_until(lambda: events[-1]["contact"] == "lost", timeout=6)


def test_a_new_reading_is_no_change(make_io):
    io = make_io(poll_s=0.05)
    c = io.client("window")
    c.refresh()
    with heard(c) as events:
        quiet(events)
        n = len(events)
        for t in range(20, 40):
            io.board.set_input("t_board", t)
            time.sleep(0.03)
        assert c.view().inputs[0].value > 30
        assert len(events) == n


def test_it_is_told_without_holding_the_board_up(io):
    """Whoever is told takes the service's lock, which others hold while they open a board."""
    held = threading.Event()

    def hold() -> None:
        with io.service._state:
            held.set()
            time.sleep(0.5)
    c = io.client("window")
    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    began = time.perf_counter()
    io.io.view()
    assert time.perf_counter() - began < 0.2
    t.join()
    c.set("dut_power", "on")
    assert io.board.outputs["dut_power"] == "on"


# ---- its messages ------------------------------------------------------------------------------------------------
@BOTH
def test_watching_gives_the_view_and_what_was_said_since(io):
    c = io.client("window")
    c.set("fan", 40)
    first = c.watch(0)
    assert first.view.output("fan").value == 40 and first.missed == 0
    assert [m.about for m in first.messages if m.way == ">" and m.cause == "command"][-1] == "fan = 40"
    again = c.watch(first.messages[-1].number)
    assert all(m.number > first.messages[-1].number for m in again.messages)
    c.set("fan", 60)
    later = c.watch(first.messages[-1].number).messages
    assert later[0].number == first.messages[-1].number + 1 and "fan = 60" in {m.about for m in later}


def test_watching_does_not_wait_for_a_slow_board(make_io):
    io = make_io(reply_timeout_ms=2000, timeout_s=10)
    script, window = io.client("ripple_test.py"), io.client("window")
    script.set("fan", 50)
    io.board.delay = 1.0
    t = threading.Thread(target=script.set, args=("fan", 40))
    t.start()
    wait_until(lambda: "FAN 40" in io.board.received, timeout=5)
    began = time.perf_counter()
    got = window.watch(0)
    assert time.perf_counter() - began < 0.5 and t.is_alive()
    assert got.view.controller_name == "ripple_test.py" and got.messages[-1].text == "FAN 40"
    io.board.delay = 0.002
    t.join(10)


def test_many_long_lines_come_in_parts(io):
    """An answer of the service has a limit."""
    c = io.client("window")
    c.refresh()
    for _ in range(600):
        io.io.messages.add("?", "\u00e9" * 900, "routine")      # (six bytes each on the way)
    after, seen, rounds = 0, 0, 0
    while (got := c.watch(after)).messages:
        assert got.missed == 0 and got.messages[0].number == after + 1
        after, seen, rounds = got.messages[-1].number, seen + len(got.messages), rounds + 1
    assert seen >= 600 and rounds < 60


# ---- the port is free --------------------------------------------------------------------------------------------
@BOTH
def test_letting_go_closes_the_port_at_once(io):
    c = io.client("window")
    c.set("dut_power", "on")
    c.set("dut_power", "off")
    c.set("fan", 100)
    assert open_streams(io)
    c.let_go()
    assert not open_streams(io) and io.io.view().contact == "closed"
    with pytest.raises(DsoError):
        c.view()
    time.sleep(0.5)
    assert not open_streams(io)
    assert c.close() == []


def test_letting_go_is_refused_while_something_is_on(io):
    c = io.client("window")
    c.set("dut_power", "on")
    with pytest.raises(DsoError, match="dut_power is not at its safe value"):
        c.let_go()
    assert open_streams(io) and io.board.outputs["dut_power"] == "on"
    c.set("dut_power", "off")                                   # (it can go on, and try again)
    c.let_go()
    assert not open_streams(io)


def test_letting_go_is_refused_while_another_program_uses_it(io):
    script, c = io.client("ripple_test.py"), io.client("window")
    c.refresh()
    with pytest.raises(DsoError, match="ripple_test.py uses it"):
        c.let_go()
    assert open_streams(io) and script.refresh().contact == "open"
    script.close()
    c.let_go()
    assert not open_streams(io)


@pytest.mark.parametrize("silent", [False, True])
def test_letting_go_is_refused_if_another_program_opens_it_just_then(make_io, monkeypatch, silent):
    """...and nothing has changed for whoever wanted to."""
    io = make_io()
    io.board.silent = silent
    c = io.client("window")
    wait_until(lambda: "ID?" in io.board.received, timeout=5) if silent else c.refresh()
    pause, submit = Pause(), io.io._worker.submit

    def just_then(work, **kw):
        if work.__name__ == "work":
            pause()
        return submit(work, **kw)
    monkeypatch.setattr(io.io._worker, "submit", just_then)
    t, out = in_thread(c.let_go)
    assert pause.inside.wait(5)
    script = io.client("ripple_test.py")
    pause.go.set()
    t.join(10)
    assert isinstance(out[0], DsoError) and "ripple_test.py uses it" in str(out[0]), out
    io.board.silent = False
    wait_until(lambda: io.io.view().contact == "open", timeout=5)
    assert c.refresh().contact == script.refresh().contact == "open"
    script.close()
    c.let_go()
    assert not open_streams(io)


def test_letting_go_of_a_board_that_does_not_answer_does_not_take_long(make_io):
    """The wrong firmware is on it, and the right one is to be uploaded now."""
    io = make_io()
    io.board.silent = True
    c = io.client("window")
    wait_until(lambda: io.board.received.count("ID?") >= 1, timeout=5)
    began = time.perf_counter()
    c.let_go()
    assert time.perf_counter() - began < 2.5 and not open_streams(io)
    assert not [e for e in io.io.errors() if "closed while" in e.why]
