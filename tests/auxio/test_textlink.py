"""Text boards: one command, one reply, and getting back in step when one was missed."""
from __future__ import annotations

import contextlib

import pytest

from metrideck.auxio.sim import VirtualClock
from metrideck.auxio.textlink import TextLink
from metrideck.errors import ExchangeFailed, InstrumentMismatch

from .rig import Scripted, profile

OK = [(0.01, b"OK\r\n")]


class Linked(TextLink):
    """A text link on a scripted board, and what a test wants to see of both."""

    def __init__(self, described) -> None:
        self.time = VirtualClock()
        self.scripted = Scripted(self.time, {"*": OK, "ID?": [(0.01, b"bench-fixture\r\n")]})
        super().__init__(described, self.scripted.connect, clock=self.time, sleep=self.time.sleep)
        self.traced: list[tuple[str, str]] = []
        self.trace = lambda way, text: self.traced.append((way, text))

    board = property(lambda self: self.scripted.board)
    sent = property(lambda self: self.scripted.sent)


@pytest.fixture
def make_link():
    def make(**changes) -> Linked:
        return Linked(profile(**changes))
    return make


@pytest.fixture
def link(make_link):
    made = make_link()
    made.open()
    made.sent.clear()
    return made


def test_a_command_and_its_answer(link):
    link.set("dut_power", "on")
    assert link.run("move", {"steps": 200.0}) == {}
    link.board["STATUS?"] = [(0.01, b"K1=1 FAN=40 T=24.6 LID=0\n")]
    readings = link.poll(0)
    assert link.polls == (("dut_power", "fan", "t_board", "lid"),)
    assert {name: r.value for name, r in readings.items()} == {"dut_power": "on", "fan": 40.0, "t_board": 24.6,
                                                              "lid": "closed"}
    assert readings["fan"].at == link.time.now
    assert link.sent == ["K1 1", "MOVE 200", "STATUS?"]


def test_a_line_that_fits_nothing_is_ignored(link):
    link.board["K1 1"] = [(0.01, b"[I] relay task\r\nK1 1\r\nOK\r\n")]          # a log line, and an echo
    link.set("dut_power", "on")
    assert ("?", "[I] relay task") in link.traced and ("<", "OK") in link.traced


def test_a_late_answer_is_not_taken_for_the_next_one(link):
    link.board["K1 1"] = [(0.8, b"OK\r\n")]                                     # after the 0.5 s
    with pytest.raises(ExchangeFailed, match="no reply") as e:
        link.set("dut_power", "on")
    assert e.value.kind == "no reply"
    link.board["K1 0"] = []                                                     # never answered
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("dut_power", "off")
    assert link.sent == ["K1 1", "ID?", "K1 0"]


def test_who_are_you_waits_for_its_own_reply_after_a_late_answer(link):
    """If ID? was queued behind the late answer, give it `reply_timeout_ms` once that late answer finishes."""
    link.board["K1 1"] = [(0.9, b"OK\r\n")]                                     # arrives 0.4 s into ID?'s 0.5 s wait
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("dut_power", "on")
    link.board["ID?"] = [(0.2, b"bench-fixture\r\n")]                           # 0.2 s after the late OK (0.6 s after ID?)
    link.board["K1 0"] = [(0.01, b"OK\r\n")]
    link.set("dut_power", "off")
    assert link.sent == ["K1 1", "ID?", "K1 0"]


def test_extra_who_are_you_reply_after_getting_in_step_is_still_skipped(make_link):
    """When ID? was asked twice and only the first answered before _get_in_step returned, the second is not a reading."""
    link = make_link(reply_timeout_ms=100, reads=[{"send": "T0?", "reply": "{t_board}"}, {"send": "T1?", "reply": "{lid}"}],
                     outputs={}, inputs={"t_board": {}, "lid": {}})
    link.open()
    link.board["T0?"] = []
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.poll(0)
    # Two ID? attempts: first times out with a late reply, second answers right after; a second "bench-fixture" arrives during T0?.
    link.board["ID?"] = [(0.25, b"bench-fixture\r\n")]
    with pytest.raises(ExchangeFailed, match="the board no longer answers"):
        link.poll(0)
    link.time.sleep(0.1)
    link.board["ID?"] = [(0.14, b"bench-fixture\r\n")]                          # first arrives at +0.05, second arrives during T0?
    link.board["T0?"] = [(0.01, b"25\r\n")]
    link.board["T1?"] = [(0.01, b"50\r\n")]
    assert link.poll(0)["t_board"].value == 25.0
    assert link.poll(1)["lid"].value == 50.0


def test_bare_channel_reply_does_not_swallow_garbled_line(make_link):
    """A reply template `{t_board}` with no framing must not accept garbage and shift later replies."""
    link = make_link(reply_timeout_ms=100, reads=[{"send": "T0?", "reply": "{t_board}"}, {"send": "T1?", "reply": "{lid}"}],
                     outputs={}, inputs={"t_board": {}, "lid": {}})
    link.open()
    link.board["T0?"] = [(0.01, b"~any-\r\n25\r\n")]
    link.board["T1?"] = [(0.01, b"50\r\n")]
    assert link.poll(0)["t_board"].value == 25.0
    assert link.poll(1)["lid"].value == 50.0


def test_an_answer_that_comes_between_two_commands_is_nobodys(link):
    link.scripted.prints(0.1, b"OK\r\n")
    link.time.sleep(1.0)
    link.board["K1 1"] = []
    with pytest.raises(ExchangeFailed, match="no reply"):
        link.set("dut_power", "on")


def test_the_boards_own_error_comes_through(link):
    link.board["FAN 40"] = [(0.01, b"ERR fan is blocked\n")]
    with pytest.raises(ExchangeFailed, match="the board said: fan is blocked") as e:
        link.set("fan", 40.0)
    assert (e.value.kind, e.value.sent, e.value.channel) == ("refused", "FAN 40", "fan")
    link.set("fan", 50.0)
    assert link.sent == ["FAN 40", "FAN 50"]                                    # it was an answer: still in step


def test_a_garbled_answer(link):
    link.board["FAN 40"] = [(0.01, b"O\xff\x80\n")]
    with pytest.raises(ExchangeFailed) as e:
        link.set("fan", 40.0)
    assert e.value.kind == "garbled" and "O" in e.value.received


def test_a_board_that_restarts_when_it_is_connected(link):
    link.sent.clear()
    link.scripted.silent_for = 3.0
    before = link.time.now
    link.open()
    assert link.time.now - before >= 3.0 and set(link.sent) == {"ID?"}


def test_it_waits_before_it_asks_if_the_file_says_so(make_link):
    link = make_link(boot_delay_ms=1500)
    link.open()
    assert link.time.now >= 1.5 and link.sent == ["ID?"]


def test_another_board_gets_nothing_but_the_question(link):
    link.board["ID?"] = [(0.01, b"some-other-board\n")]
    link.sent.clear()
    with pytest.raises(InstrumentMismatch, match="some-other-board.*bench-fixture"):
        link.open()
    assert set(link.sent) == {"ID?"}


def test_what_a_board_says_while_it_starts_is_no_answer(link):
    """The same line over and over is not yet another board."""
    link.scripted.silent_for = 6.0
    connect = link.scripted.connect

    def starts():
        stream = connect()
        for n in range(12):
            stream.prints(0.5 * n + 0.1, b"Connecting to WiFi...\n")
        return stream
    link._connect = starts
    link.open()
    assert set(link.sent) == {"ID?"}


def test_no_answer_at_all_is_said_after_ten_seconds(link):
    link.scripted.silent_for = 1e9
    before = link.time.now
    with pytest.raises(ExchangeFailed, match="did not say who it is within 10 s"):
        link.open()
    assert 9.5 < link.time.now - before < 11.5


def test_opening_can_be_given_up(link):
    link.scripted.silent_for = 1e9
    link.scripted.read = lambda timeout: (link.give_up(), link.time.sleep(timeout), b"")[-1]
    before = link.time.now
    with pytest.raises(ExchangeFailed, match="closed"):
        link.open()
    assert link.time.now - before < 1.5


def test_endless_bytes_without_a_line_end(link):
    link.board["STATUS?"] = [(0.01, b"\xff" * 100_000)]
    with pytest.raises(ExchangeFailed) as e:
        link.poll(0)
    assert e.value.kind == "garbled" and len(e.value.received) < 300


def test_a_board_that_no_longer_says_who_it_is(link):
    link.board["K1 1"] = link.board["ID?"] = []
    with pytest.raises(ExchangeFailed):
        link.set("dut_power", "on")
    for _ in range(4):
        with pytest.raises(ExchangeFailed, match="the board no longer answers") as e:
            link.set("dut_power", "on")
        assert e.value.kind == "no reply"                                       # (one late answer is no end of contact)
    assert link.sent == ["K1 1", "ID?", "ID?"]          # no command any more, and only every second time the question again


def test_who_it_is_said_more_than_once_is_no_value(make_link):
    """One answer took so long that it was asked several times who it is. `{dut_power}` alone fits all of these lines."""
    link = make_link(reply_timeout_ms=20, reads=[{"send": "K1?", "reply": "{dut_power}"}, {"send": "FAN?", "reply": "FAN={fan}"},
                                                 {"send": "T?", "reply": "T={t_board}"}, {"send": "LID?", "reply": "LID={lid}"}])
    link.open()
    link.board.update({"K1?": [(0.008, b"1\n")], "ID?": [(0.008, b"bench-fixture\n")], "FAN?": [(0.128, b"FAN=4\n")],
                       "T?": [(0.008, b"T=20\n")]})
    said = []
    for n in [1, *[2, 0] * 12]:
        with contextlib.suppress(ExchangeFailed):
            said += [reading for reading in link.poll(n).values() if reading.channel == "dut_power"]
    assert len(said) > 5 and {(reading.value, reading.fault) for reading in said} == {("on", None)}


def test_values_that_a_board_prints_by_itself(make_link):
    link = make_link(outputs=None, actions=None, identify=None, keepalive=None,
                     reads=[{"reply": "T={t_board} LID={lid}"}])
    link.open()
    link.scripted.prints(0.2, b"T=24.6 LID=0\n")
    assert link.listen(1.0)["t_board"].value == 24.6
    assert link.polls == () and link.printed == ("t_board", "lid")
    assert link.listen(1.0) == {}


def test_the_last_of_many_printed_values_counts(make_link):
    link = make_link(outputs=None, actions=None, identify=None, keepalive=None, reads=[{"reply": "T={t_board}"}],
                     inputs={"t_board": {"unit": "degC"}})
    link.open()
    for n in range(50):
        link.scripted.prints(0.1 * n, f"T={n}\n".encode())
    link.time.sleep(3.05)
    assert link.listen(0.0)["t_board"].value == 30.0 and link.listen(0.0) == {}
    assert link.listen(1.0)["t_board"].value == 31.0


def test_a_board_that_never_stops_talking_does_not_hold_up_everything(make_link):
    link = make_link(reads=[{"send": "S", "reply": "K1={dut_power} FAN={fan}"}, {"reply": "T={t_board} LID={lid}"}])
    link.open()
    lines = []
    link.scripted.read = lambda timeout: lines.append(1) or b"T=30 LID=1\n"
    assert link.listen(0.0)["lid"].value == "open" and len(lines) <= 1001
    link.scripted.read = lambda timeout: lines.append(1) or b"noise\n"
    assert link.listen(0.0) == {} and len(lines) <= 2002


def test_printed_values_are_not_lost_while_something_else_is_asked(make_link):
    link = make_link(reads=[{"send": "S", "reply": "K1={dut_power} FAN={fan}"}, {"reply": "T={t_board} LID={lid}"}])
    link.open()
    link.board["K1 1"] = [(0.01, b"T=30 LID=1\nOK\n")]
    link.set("dut_power", "on")
    assert link.listen(0.0)["lid"].value == "open"


def test_the_sign_of_life(link, make_link):
    link.keepalive(2000)
    assert link.sent == ["ALIVE 2000"]
    other = make_link(keepalive="any")
    other.open()
    other.sent.clear()
    other.keepalive(2000)
    assert other.sent == []


def test_a_command_that_gets_no_answer_by_its_file(make_link):
    link = make_link(safe={"send": "SAFE"})
    link.open()
    link.board["SAFE"] = []
    before = link.time.now
    assert link.make_safe() is True and link.time.now == before
    assert make_link().make_safe() is False


def test_a_pause_between_two_commands(make_link):
    link = make_link(pacing_ms=100)
    link.open()
    link.set("fan", 1.0)
    before = link.time.now
    link.set("fan", 2.0)
    assert link.time.now - before >= 0.1


def test_a_connection_that_breaks(link):
    def broken(_data):
        raise ExchangeFailed("the cable is gone", kind="lost")
    link.scripted.write = broken
    with pytest.raises(ExchangeFailed, match="dut_power.*the cable is gone") as e:
        link.set("dut_power", "on")
    assert (e.value.kind, e.value.sent) == ("lost", "K1 1")


@pytest.mark.parametrize("change", [lambda link, check: link.set("dut_power", "on", check),
                                    lambda link, check: link.run("move", {"steps": 9.0}, check)])
def test_the_last_moment_is_right_before_the_command(make_link, change):
    """After it has got back in step, and after the pause."""
    link = make_link(pacing_ms=100)
    link.open()
    link._in_step = False
    link.sent.clear()
    seen, before = [], link.time.now

    def not_any_more() -> None:
        seen.append((list(link.sent), link.time.now - before))
        raise KeyError("not any more")
    with pytest.raises(KeyError):
        change(link, not_any_more)
    assert seen[0][0] == link.sent == ["ID?"] and seen[0][1] >= 0.1
    change(link, lambda: None)
    assert len(link.sent) == 2                          # it is still in step


# ---- one that never stops talking ------------------------------------------------------------------------------------
class Flood:
    """From now on the board prints without end, and answers nothing."""

    def __init__(self, link: Linked, *, line: str = "[D] {n}", then=lambda _n: None) -> None:
        self.link, self.line, self.then, self.reads, self.lines = link, line, then, 0, 0
        link.scripted.read, link.scripted.write = self.read, lambda _data: None

    def read(self, _timeout: float) -> bytes:
        self.reads += 1
        assert self.reads < 5000, "it never stops listening"
        self.then(self.reads)
        self.link.time.now += 0.01
        first, self.lines = self.lines, self.lines + 5
        return "".join(self.line.format(n=n) + "\n" for n in range(first, self.lines)).encode()


def test_a_board_that_never_stops_talking_has_no_answer_in_time(link):
    Flood(link)
    before = link.time.now
    with pytest.raises(ExchangeFailed, match=r"no reply that fits within 0.5 s, only '\[D\] \d+'") as e:
        link.set("dut_power", "on")
    assert link.time.now - before < 0.7 and e.value.kind == "garbled"
    assert e.value.received.count("[D]") == 5                   # what it has said last (the rest is not kept)
    before = link.time.now
    with pytest.raises(ExchangeFailed, match="no longer answers"):
        link.set("dut_power", "on")
    assert link.time.now - before < 0.7


def test_connecting_to_one_that_never_stops_talking_ends_in_time(make_link):
    link = make_link()
    Flood(link)
    with pytest.raises(InstrumentMismatch, match="another board answers here"):
        link.open(lambda: 3.0)
    assert link.time.now < 3.5


def test_connecting_to_one_that_never_stops_talking_can_be_given_up(make_link):
    link = make_link()
    Flood(link, then=lambda n: link.give_up() if n == 20 else None)
    with pytest.raises(ExchangeFailed, match="closed while it was being connected"):
        link.open(lambda: 3.0)
    assert link.time.now < 0.3


def test_one_without_a_name_that_never_stops_talking_is_not_waited_for(make_link):
    link = make_link(outputs=None, actions=None, identify=None, keepalive=None, inputs={"t_board": {}},
                     reads=[{"send": "T?", "reply": "T={t_board}"}])
    Flood(link)
    with pytest.raises(ExchangeFailed, match="does not answer within 3 s"):
        link.open(lambda: 3.0)
    assert link.time.now < 5.0


class OnlyBlankLines:
    """Line ends and spaces, always more of them. `clock`: reading them takes no time, or a little."""

    def __init__(self, clock: VirtualClock, takes_s: float) -> None:
        self.clock, self.takes_s, self.reads = clock, takes_s, 0

    def write(self, data: bytes) -> None:
        pass

    def read(self, timeout: float) -> bytes:
        self.reads += 1
        assert self.reads < 5000, "it never stops listening"
        self.clock.now += self.takes_s
        return b"\r\n  \n" * 4

    def close(self) -> None:
        pass


@pytest.mark.parametrize("takes_s", [0.0, 0.001])
def test_blank_lines_without_end_do_not_hold_it_up_either(takes_s):
    clock = VirtualClock()
    link = TextLink(profile(reply_timeout_ms=100), lambda: OnlyBlankLines(clock, takes_s), clock=clock, sleep=clock.sleep)
    link._stream, link._in_step = OnlyBlankLines(clock, takes_s), True
    begun = clock.now
    assert link._line(clock.now) is None                # (what has come already)
    assert clock.now - begun < 0.1
    if takes_s:
        with pytest.raises(ExchangeFailed, match="no reply"):
            link.set("dut_power", "off")
        with pytest.raises(ExchangeFailed, match="did not say who it is"):
            link.open(lambda: 0.5)
        assert clock.now - begun < 1.5


def test_an_answer_that_has_come_in_time_is_found_after_a_pause_of_the_pc(link):
    """...behind whatever else the board has said meanwhile."""
    read = link.scripted.read

    def late(timeout: float) -> bytes:
        link.time.now += 3.0
        link.scripted.read = read
        return b"[D] a line\n" * 300 + b"OK\n"
    link.scripted.read = late
    link._in_step = True
    link._hear_what_has_come = lambda: None
    link.set("dut_power", "on")
