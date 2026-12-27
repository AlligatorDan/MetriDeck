"""Messages on a serial Modbus line have no number: the answer to one question looks just like that to another one. An answer
that may be a late one counts for nothing, whoever has asked, and the question is asked again."""
from __future__ import annotations

import contextlib
import itertools
from typing import Any

import pytest

from metrideck.auxio.modbus import read_registers, rtu
from metrideck.errors import DsoError, ExchangeFailed

from .rig import MODULE, Rig
from .test_modbus import READ_K1, Linked, coils, make_link, refusal, registers  # noqa: F401 - a fixture
from .test_several_modules import CABLE

T_BOARD, FAN = "01 03 00 14 00 01", "01 03 00 04 00 01"         # the questions for them
SPARE = "01 03 00 64 00 01"                                     # and for a register that the file does not know
READ_A, READ_B = rtu(1, read_registers(0, 1)), rtu(1, read_registers(10, 1))
TWO = {"a": {"register": 0}, "b": {"register": 10}}


@pytest.fixture
def link(make_link):  # noqa: F811
    """Two registers, in one message each; `a` was asked for, and has not answered in time."""
    link = make_link(outputs=None, inputs=TWO, identify=None, baudrate=115200, first=READ_A, says=registers(0))
    link.says(READ_A)
    link.says(READ_B, (0.01, registers(2)))
    return link


def in_vain(link: Linked, index: int = 0) -> None:
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.poll(index)


def test_an_answer_that_may_be_a_late_one_is_in_doubt(link):
    in_vain(link)
    link.time.sleep(1.1)
    link.scripted.prints(0.055, registers(1))                   # what `a` has been asked for: only now
    assert link.poll(1)["b"].value == 1 and link.doubtful
    link.time.sleep(0.1)                                        # (now its own answer has come, too)
    assert link.poll(1)["b"].value == 2 and not link.doubtful


def test_so_is_a_right_one_since_nobody_can_tell(link):
    in_vain(link)
    assert link.poll(1)["b"].value == 2 and link.doubtful
    link.says(READ_A, (0.01, registers(1)))
    assert link.poll(1) and link.doubtful and link.poll(1) and not link.doubtful


def test_what_did_not_come_is_in_no_doubt(link):
    in_vain(link)
    assert link.poll(1) and link.doubtful
    in_vain(link)
    assert not link.doubtful


def test_a_new_connection_changes_nothing_about_that(link, make_link):  # noqa: F811
    """The module goes on with what it was asked before, and sends that to whoever listens now."""
    in_vain(link)
    after = make_link(outputs=None, inputs=TWO, identify=None, baudrate=115200, first=READ_A, says=registers(0))
    after.time.now = link.time.now + 1.5
    after.goes_on(link, after_a_rest=False)
    after.says(READ_B, (0.01, registers(1)))
    assert after.poll(1) and after.doubtful


def test_something_else_that_was_answered_settles_it(make_link):  # noqa: F811
    link = make_link(outputs=None, inputs={**TWO, "door": {"coil": 0}}, identify=None)
    link.says(READ_A)
    link.says(READ_B, (0.01, registers(2)))
    in_vain(link, 1)
    link.says(READ_K1, (0.01, coils(1)))
    link.poll(0)
    assert not link.doubtful and link.poll(2)["b"].value == 2 and not link.doubtful


def test_a_quick_first_reply_does_not_clear_a_slower_retry(link):
    link.says(READ_A, (0.60, registers(1)))
    # The retry is sent after the first timeout. Its answer comes while we ask about b.
    link.missed = lambda exc: link.says(READ_A, (1.16, registers(1)))
    assert link.poll(0)["a"].value == 1
    link.says(READ_B, (0.25, registers(2)))
    assert link.poll(1)["b"].value == 1 and link.doubtful


def test_queued_replies_that_keep_arriving_stay_in_doubt(link):
    """A busy module draining its queue in order (heard_at recent) must not have queued reads marked over."""
    # Queue READ_A #0 (arrives at ~3.35), #1 (at ~5.85), #2 (at ~7.55).
    # At ~5.75 (> #1.at + 5.0, only 2.4 s after #0's reply refreshed heard_at), a write arrives before #1 finishes.
    # Without heard_at, #1 is marked is_over=True, so #1's reply cascades is_over=True onto #2,
    # and READ_B then takes #2's late reply (value 1) with doubtful=False.
    link.may_repeat = lambda: False
    link.says(READ_A, (3.2, registers(1)))
    in_vain(link)                                               # #0 sent at ~0.0 -> arrives at ~3.35
    link.says(READ_A, (2.5, registers(1)))                      # queued behind #0 -> arrives at ~5.85
    in_vain(link)                                               # #1 sent at ~0.7
    link.time.sleep(2.0)
    link.says(READ_A, (1.7, registers(1)))                      # queued behind #1 -> arrives at ~7.55
    assert link.poll(0)["a"].value == 1                         # #2 sent at ~3.25; #0 arrives at ~3.35 (heard_at=3.35)
    link.time.sleep(2.4)                                        # ~5.75 >= #1.at(0.7)+5.0, only 2.4 s after heard_at!
    with contextlib.suppress(ExchangeFailed):
        link.write_raw(1, "register", 20, [0], lambda: None)    # sees #1's late reply at ~5.85; must NOT mark #2 over!
    link.says(READ_B, (0.4, registers(2)))
    link.time.sleep(1.1)                                        # ~7.35: #2 arrives at ~7.55 during READ_B
    res = link.poll(1)
    assert res["b"].value == 2 or link.doubtful, (res["b"].value, link.doubtful)


def test_a_late_reply_that_arrives_during_pacing_pause_is_not_mistaken_for_the_next_read(make_link):  # noqa: F811
    """Listening during pacing/min_poll pauses absorbs late replies before they age past 10 reply timeouts."""
    inputs = {"a": {"coil": 0}, "b": {"coil": 10}}
    read_a = rtu(1, bytes([1, 0, 0, 0, 1]))
    read_b = rtu(1, bytes([1, 0, 10, 0, 1]))
    link = make_link(outputs=None, inputs=inputs, identify=None, baudrate=9600, reply_timeout_ms=20, pacing_ms=500,
                     min_poll_ms=0, first=read_a, says=coils(1))
    link.says(read_a, (0.12, coils(1)))                         # first reply arrives during the 500 ms pacing pause
    link.missed = lambda exc: link.says(read_a, (0.008, coils(1)))
    link.says(read_b, (0.008, coils(0)))
    assert link.poll(0)["a"].value == "on"                      # times out once, retries after pacing
    res = link.poll(1)
    assert res["b"].value == "off" and not link.doubtful, (res["b"].value, link.doubtful)


def test_after_a_while_nothing_can_be_late_any_more(link):
    """Each unanswered question gets ten reply times, even after another reply."""
    in_vain(link)
    link.time.sleep(10 * 0.5)
    assert link.poll(1) and not link.doubtful
    in_vain(link)
    link.poll(1), link.poll(1), link.poll(1)
    link.says(READ_A, (0.01, registers(1)))
    link.time.sleep(10 * 0.5)
    assert link.poll(0)["a"].value == 1 and not link.doubtful


def test_a_late_refusal_does_not_take_channels_apart(make_link):  # noqa: F811
    """It would be refused together for good, and nothing was wrong with it."""
    link = make_link(outputs=None, inputs={**TWO, "c": {"register": 11}}, identify=None, first=READ_A, says=registers(0))
    link.says(READ_A)
    in_vain(link)
    link.says(rtu(1, read_registers(10, 2)), (0.01, refusal(3, 2)), (0.01, registers(2, 3)))
    link.may_repeat = lambda: False
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier question") as e:
        link.poll(1)
    assert e.value.kind == "garbled" and link.polls == (("a",), ("b", "c"))


def test_messages_over_tcp_have_a_number():
    asked = []
    for connection in ("modbus-rtu", "modbus-tcp"):
        rig = slow_rig(connection=connection)
        s = rig.session()
        rig.io.set(s, "fan", 40)
        rig.board.before = lambda n, line, rig=rig: "03 00 14 00 01" in line and rig.board.faults.update({n: "lost_reply"})
        with pytest.raises(ExchangeFailed):
            rig.io.read(s, "t_board")
        sent = len(rig.board.received)
        assert rig.io.read(s, "fan").value == 40.0
        asked.append(len(rig.board.received) - sent)
    assert asked[0] > asked[1] == 1


# ---- what the controller makes of it -----------------------------------------------------------------------------------
def slow_rig(**changes) -> Rig:
    return Rig(MODULE, **{"reply_timeout_ms": 200, "timeout_s": 4.0, "min_poll_ms": 0, "poll_s": 60, **changes})


def test_an_output_that_is_stuck_is_never_taken_for_safe():
    """Something else reads just like its safe value. One slow answer about that, and one wrong one, are not two that agree."""
    for late_by, lates, lie_at in itertools.product([0.05, 0.2, 0.25, 0.4, 0.45, 0.7, 1.2, 1.7], [1, 2, 3], [1, 2, 3]):
        rig = slow_rig()
        rig.board.set_input("t_board", 100.0)
        s = rig.session("script")
        rig.io.set(s, "fan", 40)
        rig.board.stuck["fan"] = 40.0
        rig.io.safe_state("operator")
        other = rig.session("reader", pid=99)
        rig.board.late_by, seen = late_by, {T_BOARD: 0, FAN: 0}

        def before(n: int, line: str, rig=rig, seen=seen, lates=lates, lie_at=lie_at) -> None:
            if line in seen:
                seen[line] += 1
                if line == T_BOARD and seen[line] <= lates:
                    rig.board.faults[n] = "late_reply"
                if line == FAN and seen[line] == lie_at:
                    rig.board.faults[n] = "wrong_reply"
        rig.board.before = before
        with contextlib.suppress(DsoError):
            rig.io.read(other, "t_board")
        for _ in range(4):
            with contextlib.suppress(DsoError):
                rig.io.read(other, "fan")
            assert rig.io.view().output("fan").state != "safe" and "fan" in rig.io.on_record(), (late_by, lates, lie_at)


@pytest.mark.parametrize("late_by", [0.05, 0.25, 0.45, 0.8, 1.3])
def test_no_channel_ever_shows_the_value_of_another(late_by):
    rig = slow_rig()
    rig.board.set_input("t_board", 85.0)
    rig.board.places[1, "register"] = {100: 250}
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.late_by = late_by
    for slow, others in ((T_BOARD, {"fan": 40.0}), (SPARE, {"t_board": 85.0, "fan": 40.0}), (FAN, {"t_board": 85.0})):
        rig.board.faults[slow] = "late_reply"
        with contextlib.suppress(ExchangeFailed):
            if slow == SPARE:
                rig.io.typed.registers(s, 1, "register", 100, 1)
            else:
                rig.io.read(s, "fan" if slow == FAN else "t_board")
        for name, value in others.items():
            with contextlib.suppress(ExchangeFailed):
                assert rig.io.read(s, name).value == value
            with contextlib.suppress(ExchangeFailed):
                assert rig.io.typed.registers(s, 1, "register", 100, 1) == [250]
        rig.board.faults.clear()
        rig.pass_time(1.5)
        assert rig.board.outputs["fan"] == 40.0 and rig.io.view().controller == s
        rig.io.set(s, "fan", 40)


def test_the_answer_is_there_all_the_same():
    """Whoever has asked does not notice, but for a moment."""
    rig = slow_rig()
    rig.board.set_input("t_board", 85.0)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.late_by, rig.board.faults[T_BOARD] = 1.2, "late_reply"
    with pytest.raises(ExchangeFailed):
        rig.io.read(s, "t_board")
    rig.board.faults.clear()
    rig.clock.sleep(0.6)                                # (what it has been asked four times has been answered once)
    before = rig.clock.now
    assert rig.io.read(s, "fan").value == 40.0 and rig.io.typed.registers(s, 1, "register", 20, 1) == [850]
    assert rig.io.read(s, "t_board").value == 85.0 and rig.clock.now - before < 1


def test_the_other_modules_have_their_turn_between_two_questions():
    """It is asked again only after them: they have a timer, too."""
    rig = Rig(CABLE, keepalive="any", reply_timeout_ms=200, min_poll_ms=400, poll_s=0.5, timeout_s=8)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    rig.board.faults["01 01 00 00 00 01"] = "lost_reply"
    rig.pass_time(3)
    rig.board.faults.clear()
    rig.pass_time(20)
    assert rig.board.outputs["heater"] == "on" and rig.io.view().controller == s


def always_in_doubt(rig: Rig, question: str) -> None:
    """Here nothing that was asked before is ever over."""
    link = rig.io._link
    asks = getattr(link, question)

    def in_doubt(*what) -> Any:
        said, link.doubtful = asks(*what), True
        return said
    setattr(link, question, in_doubt)


def test_if_no_answer_can_be_told_from_a_late_one_nothing_has_been_heard():
    rig = slow_rig()
    s = rig.session()
    rig.board.set_input("t_board", 25.0)
    assert rig.io.read(s, "t_board").value == 25.0
    always_in_doubt(rig, "poll")
    rig.board.set_input("t_board", 85.0)
    with contextlib.suppress(ExchangeFailed):
        assert rig.io.read(s, "t_board").value != 85.0
    assert rig.io.view().inputs[0].value != 85.0


def test_a_sign_of_life_is_not_repeated_for_that():
    """There has been one, and somebody may be waiting."""
    rig = slow_rig()
    rig.io.refresh(rig.session())
    always_in_doubt(rig, "poll")
    before = len(rig.board.received)
    rig.io._sign_of_life()
    assert len(rig.board.received) - before == 1


def test_the_pause_that_a_module_needs_holds_between_two_of_these_questions_too():
    rig, at = slow_rig(min_poll_ms=400, timeout_s=10), []
    s = rig.session()
    rig.io.refresh(s)
    always_in_doubt(rig, "read_raw")
    rig.board.before = lambda _n, _line: at.append(rig.clock.now)
    with pytest.raises(ExchangeFailed):
        rig.io.typed.registers(s, 1, "register", 4, 1)
    assert len(at) >= 3 and min(b - a for a, b in itertools.pairwise(at)) >= 0.4 - 1e-6


def test_nor_do_the_others_wait_until_it_has_been_asked_so_often():
    rig = Rig(CABLE, keepalive="any", reply_timeout_ms=200, min_poll_ms=400, poll_s=0.5, timeout_s=4)
    s = rig.session()
    rig.io.set(s, "heater", "on")
    always_in_doubt(rig, "read_raw")
    begun = rig.clock.now
    with pytest.raises(ExchangeFailed):
        rig.io.typed.registers(s, 3, "register", 20, 1)
    assert rig.clock.now - begun > 4 and rig.board.outputs["heater"] == "on" and rig.io.view().controller == s


def test_a_register_that_cannot_be_told_from_another_is_not_shown():
    """However often it is asked for."""
    rig = slow_rig()
    s = rig.session()
    rig.io.read(s, "fan")
    before = len(rig.board.received)
    always_in_doubt(rig, "read_raw")
    with pytest.raises(ExchangeFailed, match="may be the late answer to an earlier question"):
        rig.io.typed.registers(s, 1, "register", 4, 1)
    assert 3 <= len(rig.board.received) - before <= 30


