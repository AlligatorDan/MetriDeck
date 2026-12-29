"""The controller of an I/O board: nothing leaves its safe value, and nothing counts as safe or as it was, without evidence
from the board. Found by the second review."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.auxio.sim import SimStream
from metrideck.errors import ControlEnded, DsoError, SafeStateLatched, StaleDecision

from .rig import KEEPALIVE, MODULE, TEXT, described

PRINTS = [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]
ON = {"set": lambda io, s: io.set(s, "dut_power", "on"), "run": lambda io, s: io.run(s, "move", {"steps": 200})}
LINE = {"set": "K1 1", "run": "MOVE 200"}


# ---- the timer of its firmware ----------------------------------------------------------------------------------
@pytest.mark.parametrize("change", ON)
@pytest.mark.parametrize("fault", ["lost_command", "lost_reply"])
def test_nothing_is_changed_before_the_timer_runs_for_certain(rig, change, fault):
    s = rig.session()
    rig.board.faults["ALIVE 2000"] = fault
    ON[change](rig.io, s)
    sent = rig.board.received
    assert sent[:sent.index(LINE[change])].count("ALIVE 2000") == 2


@pytest.mark.parametrize("change", ON)
def test_a_board_that_never_confirms_its_timer_is_not_changed(rig, change):
    s = rig.session()
    rig.board.refuses["ALIVE 2000"] = "what is ALIVE"
    with pytest.raises(DsoError, match="its timer"):
        ON[change](rig.io, s)
    assert LINE[change] not in rig.board.received and not rig.io.away()
    assert rig.io.set(s, "dut_power", "off").output.value == "off"              # what is safe can always be set


def test_after_a_silence_the_timer_is_started_anew(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.check_timer(s, 4)
    sent = len(rig.board.received)
    rig.io.set(s, "dut_power", "on")
    assert "ALIVE 2000" in rig.board.received[sent:rig.board.received.index("K1 1", sent)]
    rig.clock.sleep(60)                                                         # the service dies here
    assert rig.board.outputs["dut_power"] == "off"


def test_after_a_short_break_the_timer_is_started_anew(rig):
    s = rig.session()
    rig.io.set(s, "fan", 100)
    rig.board.unplug(0)
    with pytest.raises(DsoError):
        rig.io.read(s, "fan")
    rig.board.restart(0)
    rig.clock.sleep(0.1)
    sent = len(rig.board.received)
    rig.io.set(s, "dut_power", "on")
    assert "ALIVE 2000" in rig.board.received[sent:rig.board.received.index("K1 1", sent)]


def test_a_sign_of_life_that_is_no_longer_answered_does_not_count_for_long(rig):
    """The board answers everything else, so there is contact; but its timer may have stopped."""
    s = rig.session()
    rig.io.set(s, "dut_power", "off")
    rig.board.refuses["ALIVE 2000"] = "busy"
    rig.pass_time(1.5)
    with pytest.raises(DsoError, match="its timer"):
        rig.io.set(s, "dut_power", "on")
    assert "K1 1" not in rig.board.received


# ---- what `io check` goes by ------------------------------------------------------------------------------------
def test_one_wrong_reply_after_the_silence_proves_no_timer(make_rig):
    rig = make_rig(timer=False)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.faults[len(rig.board.received)] = "wrong_reply"                   # the first word after the silence
    assert rig.io.check_timer(s, 4)["dut_power"].value == "on"


def test_an_output_that_says_nothing_clear_after_the_silence_has_no_value(make_rig):
    rig = make_rig(timer=False)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    take, sent = rig.board.texts, len(rig.board.received)
    rig.board.texts = lambda: {**take(), **({"dut_power": str(len(rig.board.received) % 2)}
                                            if len(rig.board.received) > sent else {})}
    reading = rig.io.check_timer(s, 4)["dut_power"]
    assert (reading.value, reading.fault) == (None, "stale")


def test_what_was_read_before_the_silence_does_not_count(make_rig):
    rig = make_rig(timer=False, reads=PRINTS, stale_s=20)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.prints = []
    assert {r.fault for r in rig.io.check_timer(s, 4).values()} == {"stale"}


# ---- the last moment --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("change", ON)
@pytest.mark.parametrize("end, error", [("safe_state", SafeStateLatched), ("over", DsoError)])
def test_it_is_looked_at_again_right_before_the_bytes_go_out(make_rig, change, end, error):
    """The pause after each command is where a program may end, or somebody press Safe State."""
    rig = make_rig(keepalive=None, pacing_ms=400)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    link, sleep = rig.io._board, rig.clock.sleep

    def meanwhile(seconds: float) -> None:
        sleep(seconds)
        if link._unanswered_line == LINE[change]:
            link._sleep = sleep
            if end == "over":
                rig.io._access.sessions[s].over = True
            else:
                rig.io.safe_state("Pat")
    write = link._write

    def noted(line: str, *args) -> None:
        link._unanswered_line = line
        write(line, *args)
    link._unanswered_line, link._write, link._sleep = "", noted, meanwhile
    with pytest.raises(error):
        ON[change](rig.io, s)
    assert LINE[change] not in rig.board.received and rig.board.outputs["dut_power"] == "off"


def test_what_was_never_sent_is_not_uncertain(rig):
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.io.acknowledge(s, rig.io.set(s, "fan", 40).serial)
    rig.io._board._in_step = False
    rig.board.faults["ID?"] = "lost_command"                    # it does not get as far as the command
    with pytest.raises(DsoError) as e:
        rig.io.set(s, "dut_power", "on")
    assert "may have been done" not in str(e.value) and "K1 1" not in rig.board.received
    assert not rig.io._outs["dut_power"].held and rig.io._outs["dut_power"].expected == "off"


# ---- safe, and no longer ----------------------------------------------------------------------------------------
def test_an_output_that_comes_on_again_while_the_others_settle(make_rig):
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 5000
    rig = make_rig(keepalive=None, outputs=outputs)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    start, again = rig.clock(), []

    def comes_on_again(_n: int, line: str) -> None:
        if rig.clock() - start > 2.5 and not again:
            again.append(True)
            rig.board.outputs["dut_power"] = "on"
    rig.board.before = comes_on_again
    stop = rig.io.safe_state("Pat")
    assert again and rig.board.outputs["dut_power"] == "off"            # it was sent again
    assert [r.outcome for r in stop.results] == ["confirmed", "confirmed"] and not rig.io.away()


def test_an_output_that_does_not_stay_off_while_the_others_settle(make_rig):
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 5000
    rig = make_rig(keepalive=None, outputs=outputs)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    start = rig.clock()

    def comes_on_again(_n: int, line: str) -> None:
        if rig.clock() - start > 2.5:
            rig.board.outputs["dut_power"] = "on"
    rig.board.before = comes_on_again
    assert rig.io.safe_state("Pat").results[0].outcome == "failed"
    assert rig.io.away() and rig.saved[-1][0]


# ---- somebody who asks for everything all the time --------------------------------------------------------------
def refresh_often(rig, s: str, seconds: float) -> None:
    for _ in range(int(seconds / 0.3)):
        rig.clock.sleep(0.3)
        rig.io.refresh(s)
        rig.io.run_due()


def test_asking_for_everything_does_not_put_off_the_look_at_the_outputs(make_rig):
    rig = make_rig(keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.safe_state("Pat")
    rig.board.outputs["dut_power"] = "on"
    refresh_often(rig, s, 3)
    assert rig.board.outputs["dut_power"] == "off"


def test_nor_the_end_of_control_if_one_is_not_as_it_was_set(make_rig):
    rig = make_rig(keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.outputs["fan"] = 0.0
    refresh_often(rig, s, 3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0} and rig.io.view().controller is None


# ---- after a short break ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("keepalive", [None, KEEPALIVE])
def test_a_board_that_prints_has_to_say_first_how_its_outputs_are(make_rig, keepalive):
    rig = make_rig(keepalive=keepalive, reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.unplug(0)
    with pytest.raises(DsoError):
        rig.io.run(s, "move", {"steps": 1})
    rig.board.restart(0)
    rig.clock.sleep(0.1)
    with pytest.raises(ControlEnded, match="fan"):
        rig.io.run(s, "move", {"steps": 200})
    assert "MOVE 200" not in rig.board.received


def test_a_break_and_a_lost_answer(make_rig):
    rig = make_rig(keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.unplug(0)
    with pytest.raises(DsoError):
        rig.io.read(s, "t_board")
    rig.board.outputs["fan"] = 0.0
    rig.board.faults["STATUS?"] = "lost_reply"
    with pytest.raises(ControlEnded, match="fan"):
        rig.io.run(s, "move", {"steps": 200})
    assert "MOVE 200" not in rig.board.received and rig.board.outputs["dut_power"] == "off"


def test_an_output_that_cannot_be_read_after_a_break(make_rig):
    rig = make_rig(keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.unplug(0)
    with pytest.raises(DsoError):
        rig.io.read(s, "t_board")
    rig.board.refuses["STATUS?"] = "busy"
    with pytest.raises(DsoError):
        rig.io.run(s, "move", {"steps": 200})
    assert "MOVE 200" not in rig.board.received and rig.board.outputs["dut_power"] == "off"
    assert rig.io.view().controller is None


def test_a_board_that_is_as_it_was_after_a_break_goes_on(make_rig):
    rig = make_rig(keepalive=KEEPALIVE, reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.unplug(0.5)
    with pytest.raises(DsoError):
        rig.io.run(s, "move", {"steps": 1})
    rig.pass_time(1.5)
    rig.io.run(s, "move", {"steps": 200})
    assert rig.board.outputs["fan"] == 40.0 and "MOVE 200" in rig.board.received


# ---- what nobody has heard --------------------------------------------------------------------------------------
def test_whoever_asks_for_everything_sees_what_has_never_come(make_rig):
    rig = make_rig(outputs=None, actions=None, identify=None, keepalive=None, reads=[{"reply": "T={t_board} LID={lid}"}])
    rig.board.prints = []
    assert {(r.value, r.fault) for r in rig.io.refresh(rig.session()).inputs} == {(None, "stale")}


def test_nor_without_contact(rig):
    rig.board.unplug()
    assert {(r.value, r.fault) for r in rig.io.refresh(rig.session()).inputs} == {(None, "stale")}


# ---- who may ----------------------------------------------------------------------------------------------------
def test_making_everything_safe_is_no_way_to_take_a_board_over(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    assert [r.outcome for r in rig.io.all_safe(b)] == ["confirmed", "confirmed"]
    with pytest.raises(SafeStateLatched, match="Safe State of B"):
        rig.io.set(b, "dut_power", "on")
    rig.io.rearm(b, rig.io.view().stop_revision)
    rig.io.set(b, "dut_power", "on")


def test_nor_does_it_wait_for_what_the_other_program_is_doing(threaded):
    io, board = threaded(timer=False)
    a, b = io.open_session("A"), io.open_session("B")
    io.set(a, "dut_power", "on")
    t = threading.Thread(target=lambda: pytest.raises(DsoError, io.check_timer, a, 20.0))
    t.start()
    time.sleep(0.2)
    at = time.perf_counter()
    io.all_safe(b)
    assert time.perf_counter() - at < 1.0 and board.outputs["dut_power"] == "off" and io.view().latched
    t.join(2)


def test_the_program_in_control_and_a_free_board_are_not_locked(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.all_safe(b)
    rig.io.set(a, "dut_power", "on")
    rig.io.all_safe(a)
    assert not rig.io.view().latched and rig.io.view().controller == a


def test_enabling_the_board_after_an_older_safe_state_does_not_lift_a_newer_one(rig):
    """Also if the service was restarted in between, and had forgotten the first."""
    s = rig.session()
    first = rig.io.safe_state("one").revision
    rig.io.rearm(s, first)
    rig = rig.restart_of_the_service()
    assert rig.io.safe_state("two").revision != first
    with pytest.raises(StaleDecision, match="another Safe State since"):
        rig.io.rearm(rig.session(), first)


# ---- the disk ---------------------------------------------------------------------------------------------------
def test_a_slow_disk_never_holds_up_a_safe_value(threaded_with_disk):
    """What changes by itself is written on a thread of its own."""
    io, board, disk = threaded_with_disk(keepalive=None)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    io.set(s, "fan", 40)
    disk.go_on.clear()
    board.outputs["fan"] = 0.0                          # everything is made safe by itself, and the note is to be cleared
    assert disk.writing.wait(4)
    board.outputs["dut_power"] = "on"
    stop = threading.Thread(target=io.safe_state, args=("Pat",))
    at = time.perf_counter()
    stop.start()
    while board.outputs["dut_power"] == "on" and time.perf_counter() - at < 2:
        time.sleep(0.005)
    took = time.perf_counter() - at
    disk.go_on.set()
    stop.join(5)
    assert took < 0.5 and board.outputs["dut_power"] == "off"


def test_an_off_does_not_wait_for_a_disk_that_hangs(threaded_with_disk):
    """The board has done it: the program that asked goes on, and the note follows once the disk is back."""
    io, board, disk = threaded_with_disk(keepalive=None)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    disk.go_on.clear()
    try:
        at = time.perf_counter()
        io.set(s, "dut_power", "off")
        off_after = time.perf_counter() - at
        at = time.perf_counter()
        stop = io.safe_state("Pat")
        stop_after = time.perf_counter() - at
    finally:
        disk.go_on.set()
    assert board.outputs["dut_power"] == "off" and off_after < 1 and stop_after < 1.5
    assert {r.outcome for r in stop.results} == {"confirmed"} and "disk does not answer" in stop.record_error


def test_nothing_is_written_once_it_is_closed(threaded_with_disk):
    """The next controller of the same board writes there now."""
    io, board, disk = threaded_with_disk(keepalive=None)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    disk.go_on.clear()
    disk.writing.clear()
    board.outputs["dut_power"] = "off"
    assert disk.writing.wait(4)
    threading.Timer(0.2, disk.go_on.set).start()
    io.close()
    written = len(disk.written)
    time.sleep(0.3)
    assert len(disk.written) == written


@pytest.mark.parametrize("text, question, then", [
    pytest.param(TEXT, "STATUS?", 1, id="text"),                # (after it asks who it is)
    pytest.param(MODULE, "01 01 00 00 00 01", 0, id="modbus"),
])
def test_after_a_missing_reply_one_reading_is_not_enough(make_rig, text, question, then):
    """The board restarted right after the command, and then said once that the relay was on."""
    rig = make_rig(text, keepalive=None)
    s = rig.session()
    rig.io.refresh(s)
    asked = []

    def before(_n: int, line: str) -> None:
        if line == question and rig.board.received[-2:-1] == [{TEXT: "K1 1", MODULE: "01 05 00 00 FF 00"}[text]]:
            rig.board.restart(0.3)
            rig.board.faults[len(rig.board.received) + then] = "wrong_reply"
            asked.append(line)
    rig.board.before = before
    with pytest.raises(DsoError, match="still reads off"):
        rig.io.set(s, "dut_power", "on")
    assert asked and rig.board.outputs["dut_power"] == "off"


@pytest.mark.parametrize("phase", range(10))
def test_nothing_is_confirmed_that_its_timer_may_have_ended_meanwhile(make_rig, phase):
    """It stops hearing the signs of life right after the command, but goes on printing."""
    rig = make_rig(reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.pass_time(phase / 10)

    def before(n: int, line: str) -> None:
        if line.startswith("ALIVE") and "K1 1" in rig.board.received:
            rig.board.faults[n] = "lost_command"
    rig.board.before = before
    try:
        rig.io.set(s, "dut_power", "on")
    except DsoError as exc:
        assert "may have gone safe" in str(exc) or "still reads off" in str(exc)
    else:
        assert rig.board.outputs["dut_power"] == "on"


# ---- found by the review of the Modbus part ----------------------------------------------------------------------
@pytest.mark.parametrize("identify", [{"register": 40, "value": 1234}, None])
@pytest.mark.parametrize("code", ["2", "3", "4", "5", "6", "8"])
def test_an_output_beside_something_that_cannot_be_read_still_goes_off(make_rig, code, identify):
    """The heater and a probe stand side by side and are read together. The probe comes off."""
    rig = make_rig(MODULE, keepalive=None, identify=identify, actions=None,
                   outputs={"heater": {"register": 4, "min": 0, "max": 100, "safe": 0}},
                   inputs={"probe": {"register": 5}})
    s = rig.session()
    rig.io.set(s, "heater", 40)
    rig.board.refuses.update(dict.fromkeys(["01 03 00 04 00 02", "01 03 00 05 00 01"], code))
    rig.pass_time(5)
    if code != "6":                                             # (busy: then the heater cannot be read either)
        assert rig.io.view().output("heater").value == 40.0 and rig.io.view().controller == s
        assert rig.io.read(s, "heater").value == 40.0
    rig.io.safe_state("bench")
    rig.pass_time(5)
    assert rig.board.outputs["heater"] == 0.0 and rig.io.view().contact == "open"


@pytest.mark.parametrize("at", range(9, 20))
def test_a_restart_while_an_output_settles(make_rig, at):
    """The board restarts at a sign of life during the pause, and then says once that the relay is on."""
    for lie in range(1, 6):
        rig = make_rig(MODULE, actions=None, outputs={"dut_power": {"coil": 0, "safe": "off", "settle_ms": 3000}})
        s = rig.session()
        rig.io.refresh(s)
        rig.board.faults.update({at: "restart", at + lie: "wrong_reply"})
        try:
            rig.io.set(s, "dut_power", "on")
        except DsoError:
            continue
        assert rig.board.outputs["dut_power"] == "on", lie


@pytest.mark.parametrize("text, changes", [
    (TEXT, {"keepalive": "any"}), (TEXT, {}), (MODULE, {}), (MODULE, {"connection": "modbus-tcp"}), (MODULE, {"keepalive": None}),
], ids=["text any", "text", "rtu", "tcp", "without timer"])
@pytest.mark.parametrize("readback", [True, "none"])
def test_a_pc_that_slept_before_the_answer_came_confirms_nothing(make_rig, monkeypatch, text, changes, readback):
    outputs = described(text)["outputs"]
    outputs["dut_power"]["readback"] = readback
    rig = make_rig(text, outputs=outputs, **changes)
    s = rig.session()
    rig.io.refresh(s)
    command, question = ("K1 1", "STATUS?") if text == TEXT else ("01 05 00 00 FF 00", "01 01 00 00 00 01")
    last, read, slept = question if readback is True else command, SimStream.read, []

    def sleeps_once(self: SimStream, timeout: float) -> bytes:
        data = read(self, timeout)
        if data and not slept and command in rig.board.received and rig.board.received[-1] == last:
            slept.append(True)
            rig.clock.sleep(3600)
        return data
    monkeypatch.setattr(SimStream, "read", sleeps_once)
    with pytest.raises(DsoError, match="may have"):
        rig.io.set(s, "dut_power", "on")
    assert slept and rig.io.view().controller is None


TWO_READS = [{"send": "IN?", "reply": "T={t_board} LID={lid}"}, {"send": "OUT?", "reply": "K1={dut_power} FAN={fan}"}]


def test_a_read_without_an_answer_does_not_put_off_the_others(make_rig):
    """What an output does now is found out in the same round, and what was missing soon afterwards."""
    rig = make_rig(TEXT, reads=TWO_READS, keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.board.faults["IN?"], asked = "lost_reply", []
    rig.board.before = lambda _n, line: asked.append((rig.clock.now, line))
    rig.pass_time(3)
    lost = next(at for at, line in asked if line == "IN?")
    for line, within in (("OUT?", 0.6), ("IN?", 1.1)):          # (after 0.5 s without an answer)
        assert next(at for at, said in asked if at > lost and said == line) < lost + within


def test_a_read_that_is_refused_does_not_stop_making_safe(make_rig):
    """The first one is about an output that the board cannot report just now, the second about one that is off."""
    reads = [{"send": "FAN?", "reply": "FAN={fan}"}, {"send": "K1?", "reply": "K1={dut_power} T={t_board} LID={lid}"}]
    rig = make_rig(TEXT, reads=reads)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.refuses["FAN?"] = "busy"
    results = {r.channel: r.outcome for r in rig.io.safe_state("bench").results}
    assert results == {"dut_power": "confirmed", "fan": "failed"}


@pytest.mark.parametrize("ends", ["safe state", "crash"])
def test_a_late_answer_to_the_command_before_does_not_confirm_the_safe_value(make_rig, ends):
    """Over RTU the answer to a value of two registers does not say which value has arrived."""
    heater = {"heater": {"register": 4, "type": "float32", "min": 0, "max": 100, "safe": 0, "readback": "none"}}
    rig = make_rig(MODULE, outputs=heater)
    hot, cold = "01 10 00 04 00 02 04 42 C8 00 00", "01 10 00 04 00 02 04 00 00 00 00"
    s = rig.session()
    rig.board.faults[hot] = "late_reply"
    with pytest.raises(DsoError, match="may have"):
        rig.io.set(s, "heater", 100.0)
    rig.board.faults[cold] = "lost_command"
    if ends == "crash":
        rig.io.end_session(s, clean=False)
    else:
        rig.io.safe_state("somebody")
    assert rig.board.outputs["heater"] == 0 and not rig.io.away()


# ---- what Neon's review found besides ----------------------------------------------------------------------------
def test_a_lock_is_not_lifted_while_the_service_stops(rig):
    """The next service would find the board enabled."""
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    stop = rig.io.safe_state("somebody")
    rig.io.nothing_more("the service is stopping")
    with pytest.raises(DsoError, match="the service is stopping"):
        rig.io.rearm(s, stop.revision)
    rig.io.make_safe_and_close("the service is stopping")
    assert rig.saved[-1][1]["by"] == "somebody"


def test_a_board_without_anything_that_waits_does_not_wait(make_rig):
    """Only fans: no supply holds them up, and one message is enough."""
    fans = {name: {"send": f"{name.upper()} {{value:.0f}}", "reply": "OK", "min": 0, "max": 100, "safe": 100, "when": "now"}
            for name in ("fan", "pump")}
    rig = make_rig(outputs=fans, inputs=None, reads=[{"send": "STATUS?", "reply": "F={fan} P={pump}"}], actions=None)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.io.set(s, "pump", 40)
    begun, before = rig.clock.now, len(rig.board.received)
    results = rig.io.safe_state("somebody", power_off=lambda: False).results
    assert {r.outcome for r in results} == {"confirmed"} and rig.clock.now - begun < 0.1
    assert sorted(line for line in rig.board.received[before:] if line != "STATUS?") == ["FAN 100", "PUMP 100"]


@pytest.mark.parametrize("fault", ["refuses", "says nothing"])
def test_a_safe_value_that_was_not_taken_is_not_shown_as_told(make_rig, fault):
    """Nobody can read this output. All there is to know is that the board has not taken it."""
    outputs = described(TEXT)["outputs"]
    outputs["dut_power"]["readback"] = "none"
    rig = make_rig(outputs=outputs, reads=[{"send": "STATUS?", "reply": "FAN={fan} T={t_board} LID={lid}"}])
    rig.io.set(rig.session(), "dut_power", "on")
    if fault == "refuses":
        rig.board.refuses["K1 0"] = "stuck"
    else:
        rig.board.before = lambda _n, line: line == "K1 0" and rig.board.faults.update({"K1 0": "lost_command"})
    assert {r.channel: r.outcome for r in rig.io.safe_state("somebody").results}["dut_power"] == "failed"
    out = rig.io.view().output("dut_power")
    assert (out.state, out.value) == ("unknown", None) and "dut_power was not set to off" in rig.io.view().note
    rig.board.refuses.clear()
    rig.board.before = None
    rig.pass_time(35)
    assert (rig.io.view().output("dut_power").state, rig.board.outputs["dut_power"]) == ("sent", "off")
