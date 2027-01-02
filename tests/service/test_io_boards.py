"""I/O boards in the service, in real time: programs that end well or badly, the service that stops or crashes, a
description file that changes."""
from __future__ import annotations

import json
import sys
import threading
import time
from decimal import Decimal

import pytest
import yaml

from metrideck import open_instrument
from metrideck.auxio.contact import steady

from metrideck.drivers.loader import REGISTRY
from metrideck.errors import (ControlDenied, DsoError, ExchangeFailed, Interrupted, SafeStateLatched, ServiceGone,
                              VerificationFailed, StaleDecision)
from metrideck.pytest_plugin import _make_board_safe, _open_board
from metrideck.service import app, boards

from auxio.rig import MODULE, TEXT, described

from .conftest import call, connect, hello_header, wait_until
from .io_rig import PtyBoard, TcpBoard

SAFE = {"dut_power": "off", "fan": 100.0}
BOTH = pytest.mark.parametrize("board_text", [TEXT, MODULE], ids=["text", "modbus"])


# ---- how a program ends ----------------------------------------------------------------------------------------
@BOTH
def test_a_program_that_crashes_leaves_nothing_on(io):
    c = io.client()
    assert c.set("dut_power", "on").output.value == "on"
    c.abort()                                                   # its socket is gone, without a word
    wait_until(lambda: io.board.outputs["dut_power"] == "off")


@BOTH
def test_a_program_that_crashes_may_have_asked_for_its_outputs_to_stay(io):
    c = io.client(keep_outputs_on=True)
    c.set("dut_power", "on")
    c.abort()
    wait_until(lambda: not io.service._conns and not io.io._access.sessions)
    assert io.board.outputs["dut_power"] == "on" and io.io.away()


@BOTH
def test_a_program_that_ends_well_leaves_what_it_was_told_of(io):
    c = io.client()
    c.set("dut_power", "on")
    assert c.close() == []
    assert io.board.outputs["dut_power"] == "on"
    assert io.io.away()


@BOTH
def test_what_a_program_was_never_told_of_is_made_safe_when_it_ends_well(io):
    with io.raw() as send:
        assert send("io_set", output="dut_power", value="on", decided_at=steady())["ok"]
        results = send("io_end", clean=True)["results"]         # and never `io_told`
    assert [(r["channel"], r["outcome"]) for r in results] == [("dut_power", "confirmed")]
    assert io.board.outputs == SAFE


# ---- how the service ends --------------------------------------------------------------------------------------
@BOTH
def test_the_service_makes_it_safe_before_it_stops(io):
    c = io.client()
    c.set("dut_power", "on")
    c.set("fan", 40)
    c.close()
    io.service.stop()
    assert io.board.outputs == SAFE
    assert io.note() == {}


@BOTH
def test_a_board_that_does_not_answer_does_not_hold_up_the_stop(make_io):
    io = make_io(poll_s=0.1)
    io.client().set("dut_power", "on")
    io.board.silent = True
    started = time.perf_counter()
    io.service.stop()
    assert time.perf_counter() - started < 7.0
    assert io.note()                                            # the next service knows


@BOTH
def test_the_service_does_not_stop_for_being_idle_while_something_is_on(make_io):
    io = make_io(idle_s=0.2)
    c = io.client()
    c.set("dut_power", "on")
    c.close()
    assert not io.service.wait(1.0)
    c = io.client()
    c.all_safe()
    c.close()
    assert io.service.wait(5.0)


@BOTH
def test_after_a_crash_of_the_service_the_next_one_makes_it_safe(make_io):
    io = make_io(keepalive=None)                                # its firmware does nothing by itself
    io.client().set("dut_power", "on")
    io.dies()
    assert io.board.outputs["dut_power"] == "on" and io.note()
    io.start()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)
    wait_until(lambda: not io.note(), timeout=5)


def test_nothing_is_changed_any_more_from_the_moment_the_service_stops():
    """Also on the boards whose turn has not come yet, however slowly that begins."""
    order = []

    class Board:
        def __init__(self, name):
            self.instrument_id, self.profile = name, type("Profile", (), {"takes_its_time_s": 0})

        def nothing_more(self, why):
            order.append((self.instrument_id, "nothing more", why))

        def make_safe_and_close(self, why, *, power_off):
            order.append((self.instrument_id, "safe", why))
            return []
    boards.Boards.make_all_safe_and_close([Board("a"), Board("b")], "it stops", power_off=lambda: True)
    assert [(name, what) for name, what, _why in order[:2]] == [("a", "nothing more"), ("b", "nothing more")]
    assert sorted(order[2:]) == [("a", "safe", "it stops"), ("b", "safe", "it stops")]


# ---- the description file --------------------------------------------------------------------------------------
@BOTH
def test_a_changed_file_counts_once_the_board_is_free_and_safe(io):
    c = io.client()
    c.set("dut_power", "on")
    io.edit("safe: 100", "safe: 80")
    other = io.client("other")
    assert other.view().output("fan").safe == 100.0
    assert "description file has changed" in other.view().note
    c.all_safe()
    io.close_all()
    view = io.client().view()
    assert view.output("fan").safe == 80.0 and view.note == ""


@BOTH
def test_a_changed_file_does_not_enable_a_locked_board(io):
    c = io.client()
    c.safe_state()
    io.close_all()
    io.edit("safe: 100", "safe: 80")
    c = io.client()
    assert c.view().output("fan").safe == 80.0
    with pytest.raises(SafeStateLatched) as e:
        c.set("dut_power", "on")
    c.rearm(e.value.revision)
    assert c.set("dut_power", "on").output.value == "on"


def test_nor_does_it_enable_one_whose_lock_could_not_be_written_to_disk(io, monkeypatch):
    c = io.client()
    c.set("dut_power", "on")
    c.close()                                                   # (so there is a note, and it knows of no lock)

    def disk_is_full(*_args, **_kw):
        raise OSError("no space left on the disk")
    with monkeypatch.context() as patched:
        patched.setattr(io.service._boards.notes(), "save_state", disk_is_full)
        io.board.unplug()
        assert io.io.safe_state("somebody").record_error
        wait_until(lambda: io.io.view().contact == "lost", timeout=10)
    io.edit("Bench fixture (Mega)", "Bench fixture (Mega, second one)")
    b = io.client("b")
    assert io.io.profile.display_name == "Bench fixture (Mega, second one)" and b.view().latched
    with pytest.raises(SafeStateLatched, match="somebody"):
        b.set("dut_power", "on")
    wait_until(lambda: io.note()["bench-fixture@com7"]["latch"])        # and the next service knows it, too


def test_nor_one_that_is_locked_while_the_file_is_taken_over(io, monkeypatch):
    def disk_is_full(*_args, **_kw):
        raise OSError("no space left on the disk")
    close = io.io.close

    def locked_just_before(**kw):
        io.io.safe_state("somebody else")                       # (everything is safe then, so the board is free again)
        return close(**kw)
    monkeypatch.setattr(io.service._boards.notes(), "save_state", disk_is_full)
    monkeypatch.setattr(io.io, "close", locked_just_before)
    io.edit("safe: 100", "safe: 80")
    view = io.client().view()
    assert view.output("fan").safe == 80.0 and view.latched and view.lock.by == "somebody else"


def test_a_file_that_is_read_again_while_the_service_stops(io, monkeypatch):
    """The controller for the new description is not left behind: it would keep the port."""
    made, go_on, make = threading.Event(), threading.Event(), io.service._boards._controller
    new = []

    def slowly(*args, **kw):
        made.set()
        go_on.wait(10)
        new.append(make(*args, **kw))
        return new[0]
    monkeypatch.setattr(io.service._boards, "_controller", slowly)
    io.edit("Bench fixture (Mega)", "Bench fixture (Mega, second one)")
    looks = threading.Thread(target=io.service._look_at_the_file_of, args=("fixture",))
    looks.start()
    assert made.wait(5)
    io.service.stop()
    go_on.set()
    looks.join(5)
    wait_until(lambda: not new[0]._worker._thread.is_alive())


def test_a_file_that_was_broken_meanwhile(io):
    io.edit("safe: 100", "safe: 200")
    with pytest.raises(DsoError, match="fan.*0 to 100"):
        io.client()
    io.edit("safe: 200", "safe: 90")
    assert io.client().view().output("fan").safe == 90.0


def test_whoever_opened_it_only_to_look_changes_nothing(io):
    io.edit("safe: 100", "safe: 200")
    with io.client("looks", only_looks=True) as c:
        assert c.refresh().output("fan").safe == 100.0 and "0 to 100" in c.view().note
        for change in (lambda: c.set("dut_power", "on"), lambda: c.run("move", {"steps": 1}), lambda: c.check_timer(1)):
            with pytest.raises(DsoError, match="only to look"):
                change()
        assert io.board.history == []
        assert [r.outcome for r in c.safe_state().results] == ["confirmed"] * 2


def test_a_file_that_describes_another_board_now(io):
    io.edit("bench-fixture", "something-else")
    with pytest.raises(DsoError, match="something-else"):
        io.client()


def test_the_settings_given_when_it_was_added_outlast_a_change_of_the_file(io):
    import dataclasses

    io.configs[1] = dataclasses.replace(io.configs[1], options=(("timeout_s", 1.0),))
    from metrideck.instruments.registry import _save, instruments_path

    _save(instruments_path(), io.configs[1:])
    io.service.reload_instruments()
    assert io.client().view().timeout_s == 1.0
    io.close_all()
    io.edit("safe: 100", "safe: 80")
    view = io.client().view()
    assert (view.timeout_s, view.output("fan").safe) == (1.0, 80.0)


def test_a_board_added_while_the_service_runs(io):
    io.add_file("second", TEXT.replace("bench-fixture", "second"))
    io.register("two", "second", port="COM8")
    assert io.client(instrument="two").view().model == "second"


# ---- a file that was changed while something was on ------------------------------------------------------------
def without_the_relay() -> str:
    """A valid file in which the relay is a mere input."""
    data = described(keepalive=None, reads=[{"send": "STATUS?", "reply": "K1={spare} FAN={fan} T={t_board} LID={lid}"}])
    del data["outputs"]["dut_power"]
    data["inputs"]["spare"] = {"min": 0, "max": 1}
    return yaml.safe_dump(data, sort_keys=False)


def test_after_a_crash_the_old_file_counts_until_the_board_is_safe(make_io):
    io = make_io(keepalive=None)
    io.client().set("dut_power", "on")
    io.dies()
    io.add_file("fixture", without_the_relay())
    REGISTRY.reload()
    io.start()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)
    wait_until(lambda: not io.note() and not io.io.on_record(), timeout=5)         # (it knows a moment after the disk)
    assert [o.channel for o in io.client().view().outputs] == ["fan"]              # and then the new one


@BOTH
def test_a_new_file_counts_if_the_board_cannot_be_reached_with_the_old_one(make_io):
    """It got other firmware after the crash, say."""
    io = make_io(keepalive=None)
    io.client().set("dut_power", "on")
    io.dies()
    io.board.unplug()
    io.edit("safe: 100", "safe: 80")
    REGISTRY.reload()
    io.start()
    wait_until(lambda: io.io.view().contact == "lost", timeout=5)
    assert io.io.view().output("fan").safe == 100.0
    assert io.client().view().output("fan").safe == 80.0
    assert io.note()["bench-fixture@com7"]["records"][0]["outputs"] == ["dut_power"]
    io.board.plug_in()
    wait_until(lambda: io.board.outputs == {"dut_power": "off", "fan": 80.0}, timeout=5)


def test_but_not_if_it_leaves_out_what_may_still_be_on(make_io):
    io = make_io(keepalive=None, timeout_s=0.5)
    c = io.client()
    c.set("dut_power", "on")
    io.board.unplug()
    wait_until(lambda: io.io.view().contact == "lost", timeout=5)
    c.close()
    io.add_file("fixture", without_the_relay())
    view = io.client().view()
    assert [o.channel for o in view.outputs] == ["dut_power", "fan"] and "description file has changed" in view.note
    io.board.plug_in()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)


# ---- a board that does not answer ------------------------------------------------------------------------------
def test_who_looks_at_a_board_that_does_not_answer_waits_for_one_try_only(io, monkeypatch):
    """Each try may take 10 s: an Arduino needs time to start. The next one is made all the same, and at once."""
    connects, go_on, connect = [], [threading.Event(), threading.Event()], io.io._connect

    def opens(_patience) -> None:
        connects.append(None)
        go_on[min(len(connects), 2) - 1].wait(20)
        raise ExchangeFailed("nobody there", kind="lost")

    def link():
        made = connect()
        made.open = opens
        return made
    monkeypatch.setattr(io.io, "_connect", link)
    c, views = io.client(), []
    wait_until(lambda: len(connects) == 1, timeout=5)           # (the first try begins when the board is opened)
    looks = threading.Thread(target=lambda: views.append(c.refresh()))
    looks.start()
    wait_until(lambda: io.io._worker._others, timeout=5)
    go_on[0].set()
    looks.join(10)
    try:
        assert views and views[0].contact == "lost" and "nobody there" in views[0].last_error.why
        assert {r.fault for r in views[0].inputs} == {"stale"}
        wait_until(lambda: len(connects) == 2, timeout=5)
    finally:
        go_on[1].set()


# ---- a board that is taken out of the list ----------------------------------------------------------------------
@BOTH
def test_a_board_that_was_removed_can_be_made_safe_until_it_is_gone(io):
    owner = io.client("owner")
    owner.set("dut_power", "on")
    io.remove()
    other = io.client("other")
    assert other.refresh().output("dut_power").value == "on"
    with pytest.raises(DsoError, match="removed"):
        other.set("fan", 40)
    with pytest.raises(DsoError, match="removed"):
        other.run("move", {"steps": 1})
    assert owner.set("fan", 40).output.value == 40.0
    assert [r.outcome for r in other.safe_state().results] == ["confirmed"] * 2 and io.board.outputs == SAFE
    owner.close()
    with pytest.raises(DsoError, match="removed"):
        other.set("fan", 40)                                    # nor when nobody is in control any more
    other.close()
    wait_until(lambda: "fixture" not in io.service._slots, timeout=5)


@BOTH
def test_removing_it_waits_for_the_program_that_uses_it_and_makes_it_safe(io):
    c = io.client()
    c.set("dut_power", "on")
    board = io.board
    io.remove()
    assert c.set("fan", 40).output.value == 40.0
    assert [r.outcome for r in c.safe_state().results] == ["confirmed"] * 2        # also when no new connection is taken
    c.rearm(c.view().stop_revision)
    c.set("dut_power", "on")
    c.close()                                                                       # that leaves it on
    wait_until(lambda: "fixture" not in io.service._slots, timeout=5)
    assert board.outputs == SAFE


# ---- who may, and what a program is told ----------------------------------------------------------------------
def test_raw_text_is_refused(io):
    with io.raw() as send:
        reply = send("scpi_write", cmd="K1 1")
        assert not reply["ok"] and "io_" not in reply["message"]     # in words a user knows
        wait_until(lambda: io.board._streams, timeout=10)            # the service's own, in the background
        assert not send("fluke_identity")["ok"] and not send("scpi_query", cmd="STATUS?")["ok"]
        assert len(io.board._streams) == 1                           # nobody else connects to it
    assert "K1 1" not in io.board.received


@pytest.mark.parametrize("fields", [{}, {"aux_io": 99}, {"protocol": 1}])
def test_a_program_that_does_not_know_io_boards_is_refused(io, fields):
    s = connect(io.endpoint)
    try:
        reply = call(s, hello_header(io.endpoint, **{"protocol": 2, "instrument": "fixture", **fields}))[0]
    finally:
        s.close()
    assert not reply["ok"]
    if fields.get("protocol") != 1:
        assert "update" in reply["message"]
    assert not io.io._access.sessions


def test_another_instrument_by_the_same_name_is_refused(io):
    with pytest.raises(DsoError, match="COM7"):
        io.client(expect={"model": "bench-fixture", "endpoint": "COM9"})


def test_errors_arrive_as_they_are(io):
    c, other = io.client(), io.client("other")
    io.board.refuses["K1 1"] = "interlock"
    with pytest.raises(ExchangeFailed, match="interlock"):
        c.set("dut_power", "on")
    assert c.errors()[-1].why and "interlock" in c.errors()[-1].why
    io.board.refuses.clear()
    io.board.stuck["fan"] = 100.0
    with pytest.raises(VerificationFailed, match="was set to 40 %, but still reads 100 %"):
        c.set("fan", 40)
    with pytest.raises(ControlDenied, match="controlled by script"):
        other.set("dut_power", "on")
    with pytest.raises(ValueError, match="fan.*0 to 100"):
        c.set("fan", 400)
    with pytest.raises(ValueError, match="did you mean"):
        c.read("t_bord")
    stop = other.safe_state()
    with pytest.raises(SafeStateLatched, match="Safe State of other") as e:
        c.set("dut_power", "on")
    assert e.value.revision == stop.revision


def test_every_call_of_a_program(io):
    c = io.client()
    io.board.set_input("t_board", "open")
    assert c.refresh().outputs[0].state == "safe"
    assert c.read("t_board").fault == "open"
    assert c.read("lid").value == "closed"
    assert c.run("move", {"steps": 5}) == {}
    assert "MOVE 5" in io.board.received
    assert [r.outcome for r in c.all_safe()] == ["confirmed", "confirmed"]
    readings = c.check_timer(0.1)
    assert readings["fan"].value == 100.0 and set(readings) == {"dut_power", "fan", "t_board", "lid"}
    assert c.set("fan", Decimal("40")).output.value == 40.0
    with pytest.raises(ValueError, match="neither a number nor a word"):
        c.set("fan", None)
    for seconds in (-1, float("nan"), "long", 1e9):
        with pytest.raises(DsoError, match="seconds"):
            c.check_timer(seconds)


def test_checking_its_timer_is_decided_at_some_time_too(io):
    """And another connection of the same program has made everything safe since."""
    c, before = io.client(), steady()
    io.client().all_safe()
    with pytest.raises(StaleDecision), c.decided(before):
        c.check_timer(0.1)


def test_the_time_of_a_decision_is_when_the_program_took_it(io):
    c, seen = io.client(), []
    real = io.service._ops["io_set"]
    io.service._ops["io_set"] = lambda conn, h, payload: (seen.append(h["decided_at"]), real(conn, h, payload))[1]
    with c._remote._lock:                                       # its connection is busy
        t = threading.Thread(target=c.set, args=("dut_power", "on"))
        started = steady()
        t.start()
        time.sleep(0.2)
    t.join(5)
    assert started <= seen[0] < started + 0.15
    with io.raw() as send:
        assert "decided" in send("io_set", output="dut_power", value="on")["message"]
        assert "decided" in send("io_run", action="move", params={"steps": 1}, decided_at="now")["message"]


@BOTH
def test_a_safe_state_does_not_wait_for_what_the_same_program_is_doing(io):
    c, ended = io.client(), []

    def long():
        try:
            c.check_timer(20)
        except DsoError as exc:
            ended.append(exc)
    t = threading.Thread(target=long)
    t.start()
    wait_until(lambda: io.io._silence, timeout=5)
    started = time.perf_counter()
    stop = c.safe_state()
    assert time.perf_counter() - started < 10.0 and [r.outcome for r in stop.results] == ["confirmed"] * 2
    assert stop.by == "script"
    t.join(5)
    assert isinstance(ended[0], Interrupted)


def test_an_answer_that_was_set_but_could_not_be_acknowledged_is_still_given(io):
    c = io.client()
    io.service._ops["io_told"] = lambda conn, _h, _p: conn.sock.close()
    assert c.set("dut_power", "on").output.value == "on"        # the program never hears that this failed
    wait_until(lambda: io.board.outputs["dut_power"] == "off")
    with pytest.raises(ServiceGone):
        c.view()


def test_closing_twice_and_leaving_a_block(io):
    with io.client() as c:
        c.set("dut_power", "on")
    assert io.board.outputs["dut_power"] == "on" and c.close() == []
    with pytest.raises(ZeroDivisionError), io.client() as c:
        c.set("dut_power", "on")
        raise ZeroDivisionError
    assert io.board.outputs["dut_power"] == "off"


def test_the_status_of_the_service_says_how_it_is(io, capsys):
    io.client().set("dut_power", "on")
    assert app.main(["--status"]) == 0
    entry = json.loads(capsys.readouterr().out)["instruments"]["fixture"]
    assert (entry["model"], entry["port"], entry["state"]) == ("bench-fixture", "COM7", "open")
    assert (entry["io"]["contact"], entry["io"]["controller_name"]) == ("open", "script")
    io.board.unplug()
    wait_until(lambda: io.slot.public()["state"] == "error", timeout=5)
    assert "No contact since" in io.slot.public()["error"]


# ---- real connections -----------------------------------------------------------------------------------------
PTY = pytest.mark.skipif(sys.platform == "win32", reason="no pseudo-terminals")


@pytest.mark.parametrize("board_text, served, connection", [
    pytest.param(TEXT, TcpBoard, "tcp", id="tcp"),
    pytest.param(MODULE, TcpBoard, "modbus-tcp", id="modbus-tcp"),
    pytest.param(TEXT, PtyBoard, "serial", id="serial", marks=PTY),
    pytest.param(MODULE, PtyBoard, "modbus-rtu", id="modbus-rtu", marks=PTY),
])
def test_a_whole_run_over_a_real_connection(make_io, served, connection):
    io = make_io(served=served, connection=connection)
    io.board.set_input("t_board", 31.5)
    c = io.client()
    assert c.set("dut_power", "on").output.value == "on"
    assert str(c.read("t_board")) == "31.5 degC"
    assert io.board.outputs["dut_power"] == "on"
    c.abort()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=5)


# ---- in a script ------------------------------------------------------------------------------------------------
def test_a_real_board_through_the_service(io, monkeypatch):
    monkeypatch.setattr("metrideck.service.launch.start_service", lambda *a, **kw: pytest.fail("it is running"))
    with open_instrument("fixture") as board:
        assert board.sim is None
        assert board.set("dut_power", "on") == "on"
        assert board.read("dut_power").value == "on"
        assert [r.outcome for r in board.safe_state()] == ["confirmed", "confirmed"]
        board.rearm()
    with pytest.raises(ZeroDivisionError), open_instrument("fixture", options={"keep_outputs_on": True}) as board:
        board.set("dut_power", "on")
        1 / 0
    assert io.board.outputs["dut_power"] == "on"
    with pytest.raises(ZeroDivisionError), open_instrument("fixture") as board:
        board.set("dut_power", "on")
        io.service.stop()
        1 / 0
    assert io.board.outputs["dut_power"] == "off"


# ---- a program that dies while its request is being worked on -----------------------------------------------------
@BOTH
def test_nothing_is_done_for_a_program_that_died_meanwhile(io):
    """The board restarts when it is connected; the script is killed while it waits for that."""
    io.board.restarts_on_connect = 2.0
    a, b = io.client("a"), io.client("b")
    work = [threading.Thread(target=lambda: pytest.raises(DsoError, a.set, "dut_power", "on")),
            threading.Thread(target=lambda: pytest.raises(DsoError, b.run, "move", {"steps": 200}))]
    for thread in work:
        thread.start()
    time.sleep(0.5)
    a.abort()
    b.abort()
    for thread in work:
        thread.join(5)
    wait_until(lambda: "STATUS?" in io.board.received or not io.service._conns, timeout=10)
    time.sleep(0.5)
    assert not {"K1 1", "MOVE 200"} & set(io.board.received) and io.board.history == []


def test_nothing_is_done_for_a_program_that_died_while_the_note_was_written(io):
    c = io.client()
    c.set("fan", 40)
    writing, go_on, write = threading.Event(), threading.Event(), io.io._note._write

    def slow_disk(records, latch):
        writing.set()
        go_on.wait(5)
        write(records, latch)
    io.io._note._write = slow_disk
    t = threading.Thread(target=lambda: pytest.raises(DsoError, c.set, "dut_power", "on"))
    t.start()
    assert writing.wait(2)
    c.abort()
    time.sleep(0.05)
    go_on.set()
    t.join(5)
    wait_until(lambda: not io.io.away())
    assert "K1 1" not in io.board.received and io.board.outputs == SAFE


def test_a_program_that_dies_during_a_long_request_is_noticed_at_once(make_io):
    io = make_io(timer=False)
    c = io.client()
    c.set("dut_power", "on")
    work = threading.Thread(target=lambda: pytest.raises(DsoError, c.check_timer, 20))
    work.start()
    time.sleep(0.3)
    c.abort()
    wait_until(lambda: io.board.outputs["dut_power"] == "off", timeout=2)
    work.join(5)


def test_requests_sent_ahead_are_all_answered(io):
    """What the service reads while it looks whether the program is still there is not lost."""
    from metrideck.service.protocol import recv_msg, send_msg

    io.board.restarts_on_connect = 1.0
    sock = connect(io.endpoint)
    try:
        call(sock, hello_header(io.endpoint, protocol=2, instrument="fixture", aux_io=1))
        for channel in ("fan", "lid", "t_board"):
            send_msg(sock, {"op": "io_read", "channel": channel})
        assert [recv_msg(sock)[0]["reading"]["channel"] for _ in range(3)] == ["fan", "lid", "t_board"]
    finally:
        sock.close()


# ---- the description that is in force -----------------------------------------------------------------------------
def test_a_program_gets_the_description_that_is_in_force(io):
    c = io.client()
    c.set("dut_power", "on")
    io.edit("safe: 100", "safe: 20")
    REGISTRY.reload()                                       # as in a program that starts now
    with open_instrument("fixture") as board:
        assert board.profile.outputs["fan"].safe == 100.0
    c.set("dut_power", "off")
    c.close()
    with open_instrument("fixture") as board:
        assert board.profile.outputs["fan"].safe == 20.0


def test_a_slow_output_is_waited_for(make_io, monkeypatch):
    from auxio.rig import described
    from metrideck.auxio import client

    outputs = described()["outputs"]
    outputs["dut_power"]["settle_ms"] = 1500
    monkeypatch.setattr(client, "_WAIT_S", 2.0)             # shorter than two of them
    c = make_io(outputs=outputs).client()
    assert c.set("dut_power", "on").output.value == "on"    # (the first change makes everything safe before)


@pytest.mark.parametrize("text, changes", [
    (TEXT, {"outputs": {**(OUTS := described()["outputs"]), "dut_power": {**OUTS["dut_power"], "settle_ms": 1500}}}),
    (MODULE, {"outputs": {f"k{n}": {"coil": 2 * n, "safe": "off"} for n in range(5)}, "min_poll_ms": 200}),
], ids=["it settles slowly", "it needs a pause between messages"])
def test_a_slow_board_is_waited_for_when_the_service_stops(make_io, monkeypatch, text, changes):
    monkeypatch.setattr(boards, "_STOP_WITHIN_S", 0.5)
    io = make_io(text, **changes)
    c = io.client()
    relays = changes["outputs"].keys() - {"fan"}
    for name in relays:
        c.set(name, "on")
    io.service.stop()
    assert {io.board.outputs[name] for name in relays} == {"off"} and io.note() == {}


# ---- a note that nobody can act on ----------------------------------------------------------------------------------
def test_a_board_whose_file_is_broken_after_a_crash_is_not_forgotten(make_io, caplog, capsys):
    io = make_io(keepalive=None)
    io.client().set("dut_power", "on")
    io.dies()
    io.edit("outputs:", "outputs: [")
    REGISTRY.reload()
    from functools import partial

    from metrideck.fake import FakeTransport
    from metrideck.instruments.registry import load_instruments

    io.service, io.endpoint = io.make_service(lambda _r, _m: FakeTransport(), instruments=load_instruments(),
                                              load_registry=partial(load_instruments, strict=True))
    assert any(r.levelname == "ERROR" and "bench-fixture" in r.message and "dut_power" in r.message
               for r in caplog.records)
    left = io.service.status_v2()["io_left"]
    assert [(e["model"], e["endpoint"], e["outputs"]) for e in left] == [("bench-fixture", "COM7", ["dut_power"])]
    from click.testing import CliRunner

    from metrideck.cli import main

    out = CliRunner().invoke(main, ["status"]).output
    assert "bench-fixture on COM7" in out and "dut_power" in out and "may not be at" in out


# ---- the log --------------------------------------------------------------------------------------------------------
def test_only_a_program_that_crashed_is_said_to_have_crashed(io, caplog):
    caplog.set_level("INFO")
    c = io.client("good script")
    c.safe_state()
    c.close()
    wait_until(lambda: not io.service._conns, timeout=5)
    assert not [r for r in caplog.records if "without closing" in r.message]
    io.client("bad script").abort()
    wait_until(lambda: any("bad script" in r.message and "without closing" in r.message for r in caplog.records), timeout=5)


# ---- a test with pytest that only tries what is refused ---------------------------------------------------------------
@pytest.mark.parametrize("tries", ["an unknown value", "an unknown output", "an unknown action", "a locked board"])
def test_what_is_refused_changes_nothing(io, tries):
    """After a test everything is made safe that it may have changed. What was refused before anything went out is not."""
    with io.client("somebody") as c:
        c.set("dut_power", "on")
    board = _open_board("fixture", fake=False)
    try:
        if tries == "a locked board":
            with io.client("somebody else") as c:
                c.safe_state()
            with pytest.raises(SafeStateLatched):
                board.set("dut_power", "on")
        else:
            with pytest.raises(ValueError):
                board.run("dance") if "action" in tries else board.set(*(("lamp", "on") if "output" in tries else ("dut_power", "x")))
            assert io.board.outputs["dut_power"] == "on"
        assert not board.has_changed
        _make_board_safe(board)
        assert io.board.outputs["dut_power"] == ("off" if tries == "a locked board" else "on")
        io.board.refuses["K1 0"] = "interlock"                  # (this did go out)
        with pytest.raises(DsoError):
            board.set("fan", 40) if tries == "a locked board" else board.set("dut_power", "off")
        assert board.has_changed is (tries != "a locked board")
        io.board.refuses.clear()
    finally:
        board.close()
