"""What a board and MetriDeck have said to each other, kept for the window: each message with what caused it."""
from __future__ import annotations

import threading

from metrideck.auxio.messages import Messages

from .rig import MODULE, Rig

PRINTED = [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]


def said(rig: Rig) -> list:
    got, missed = rig.io.messages.after(0, limit=2000)
    assert missed == 0
    return got


def test_each_message_says_what_caused_it():
    rig = Rig()
    rig.io.set(rig.session(), "fan", 40)
    got, missed = rig.io.messages.after(0)
    each = {(m.way, m.text): m for m in got}
    assert each[">", "FAN 40"].cause == "command" and each[">", "FAN 40"].about == "fan = 40"
    assert each[">", "ID?"].cause == "connect" and each[">", "STATUS?"].cause == "routine"
    assert [m.number for m in got] == list(range(1, len(got) + 1)) and missed == 0


def test_an_answer_belongs_to_its_question():
    rig = Rig()
    rig.io.set(rig.session(), "fan", 40)
    got = said(rig)
    at = next(n for n, m in enumerate(got) if m.text == "FAN 40")
    assert (got[at + 1].way, got[at + 1].text, got[at + 1].cause, got[at + 1].about) == ("<", "OK", "command", "fan = 40")
    assert {m.cause for m in got if m.text.startswith("K1=")} == {"routine"}


def test_only_the_last_ones_are_kept_and_the_rest_is_counted():
    m = Messages(keep=2000)
    for n in range(2500):
        m.add("?", f"line {n}", "routine")
    first, missed = m.after(0)
    assert (first[0].text, len(first), missed) == ("line 500", 500, 500)
    assert m.after(2499)[0][0].text == "line 2499"
    assert m.after(2500) == ([], 0)


def test_numbers_that_begin_anew_are_read_from_the_start():
    """After a restart of the service the window still asks for what comes after the last number it has seen."""
    m = Messages()
    m.add("<", "OK", "routine")
    assert [x.text for x in m.after(1700)[0]] == ["OK"]


def test_a_number_below_the_first_one_is_the_start():
    m = Messages(keep=10)
    m.add(">", "ID?", "connect")
    assert m.after(-5) == m.after(0) and m.after(-5)[1] == 0
    for _ in range(12):
        m.add(">", "ID?", "connect")
    assert m.after(-5)[1] == 3


def test_a_very_long_line_is_cut():
    m = Messages()
    m.add("?", "x" * 5000, "routine", "y" * 5000)
    assert (m.after(0)[0][0].text, m.after(0)[0][0].about) == ("x" * 1000 + "...", "y" * 1000 + "...")


def test_threads_may_add_and_read_at_once():
    m, wrong = Messages(keep=50), []

    def add() -> None:
        for n in range(3000):
            m.add("?", str(n), "routine")

    def read() -> None:
        after, seen = 0, 0
        while seen < 9000:
            got, missed = m.after(after)
            seen += missed + len(got)
            if got and got[0].number != after + missed + 1:
                wrong.append((after, missed, got[0].number))
            after = got[-1].number if got else after
    threads = [threading.Thread(target=add) for _ in range(3)] + [threading.Thread(target=read)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not wrong and not any(t.is_alive() for t in threads)


def test_a_line_that_fits_nothing_in_the_file_is_marked():
    rig = Rig()
    rig.session()
    rig.pass_time(1.5)
    rig.board._streams[-1].says(b"v1.3 Dec 20\n", rig.clock.now)
    rig.pass_time(1.5)
    line, = [m for m in said(rig) if m.text == "v1.3 Dec 20"]
    assert (line.way, line.cause, line.about) == ("?", "routine", "")


def test_a_missing_answer_stands_there_in_words():
    rig = Rig()
    s = rig.session()
    rig.pass_time(1.5)
    rig.board.faults["FAN 40"] = "lost_reply"
    rig.io.set(s, "fan", 40)
    got = said(rig)
    failure, = [m for m in got if m.way == "!"]
    assert "no reply" in failure.text and (failure.cause, failure.about) == ("command", "fan = 40")
    assert got[got.index(failure) - 1].text == "FAN 40"


def test_a_board_that_does_not_say_who_it_is_still_shows_what_is_asked():
    rig = Rig()
    rig.board.silent = True
    rig.session()
    rig.pass_time(15)
    got = said(rig)
    assert {(m.way, m.cause) for m in got} == {(">", "connect"), ("!", "connect")}
    assert {m.text for m in got if m.way == ">"} == {"ID?"}
    assert "did not say who it is" in next(m.text for m in got if m.way == "!")


def test_what_is_made_safe_is_a_command_and_a_sign_of_life_is_not():
    rig = Rig()
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(3)
    rig.io.safe_state("test")
    cause = {m.text: m.cause for m in said(rig) if m.way == ">"}
    assert cause["K1 0"] == cause["K1 1"] == "command" and cause["ALIVE 2000"] == "routine"


def test_modbus_messages_are_hex_and_say_which_channel():
    rig = Rig(MODULE)
    rig.io.set(rig.session(), "fan", 40)
    commands = [m for m in said(rig) if m.cause == "command" and m.about == "fan = 40"]
    sent, answered = commands[0], commands[1]
    assert (sent.way, answered.way) == (">", "<") and sent.text.startswith("01 06 00 04 01 90 ")
    assert answered.text == sent.text                           # (a module repeats the command)
    assert {m.cause for m in said(rig) if m.text.startswith("01 03 00 28 ")} == {"connect"}


def test_a_board_that_floods_holds_nothing_up():
    rig, hz = Rig(reads=PRINTED), 300
    rig.board.prints_every = 1 / hz
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for t in range(50, 60):
        rig.pass_time(1)
        rig.board.set_input("t_board", t)
        rig.clock.sleep(2 / hz)                                 # (until it has said so)
        before = rig.clock.now
        assert rig.io.read(s, "t_board").value == t
        assert rig.clock.now - before < 0.1
    assert rig.board.outputs["dut_power"] == "on"               # (its timer never ran out: signs of life came on time)
    assert rig.io.view().controller == s
    got, missed = rig.io.messages.after(0, limit=5000)
    assert len(got) == 2000 and missed == got[0].number - 1 > 500
