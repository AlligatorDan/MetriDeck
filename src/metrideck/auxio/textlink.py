"""A board that speaks text: one command, one reply.

Text has no message numbers, so an answer that comes late could be taken for the next one. After a missing or garbled
reply the link therefore asks `identify` first and ignores everything before that answer. A board works through its
commands in order, so whatever was still to come has come by then.

A board without `identify` cannot be asked that. For it, the link remembers which questions have not been answered
(`_awaited`). An answer that may just as well be the late one to another of them says nothing (`doubtful`), and whoever has
asked asks again.

Used from one thread; only `give_up()` may come from another."""
from __future__ import annotations

import contextlib
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any

from ..errors import ExchangeFailed, InstrumentMismatch
from .contact import steady, time_to_ask
from .profile import Exchange, IoProfile, Reply
from .stream import Stream
from .types import Module, Reading, Value, shown

_ASK_EVERY_S = 1.0
_LONGEST_LINE = 4096
_QUIET_S = 0.2
_LINES_AT_ONCE = 1000           # that have come already, and
_READS_THEM_WITHIN_S = 0.05     # ...how long that may take: so nobody who never stops talking takes up all the time
_LOOKS_EVERY_S = 0.05           # whether somebody is in a hurry, while the answer to a typed line is awaited
_STILL_TO_SAY_AT_MOST = 5       # so many late answers to "who are you" are believed in: while it starts, it is asked often
_OTHERS_KEPT = 5                # of the lines that came instead of an answer, the last ones: to say what they were
_AWAITED_AT_MOST = 10           # so many unanswered questions are remembered, the last ones (fewer than `DOUBTS_AT_MOST`)
_SLOWEST = 10                   # a board that says nothing for so many reply times, all in all, owes no answer any more


def excerpt(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


class TextLink:
    is_behind = False

    def __init__(self, profile: IoProfile, connect: Callable[[], Stream], *,
                 clock: Callable[[], float] = steady, sleep: Callable[[float], None] = time.sleep) -> None:
        self.profile = profile
        self._connect, self._clock, self._sleep = connect, clock, sleep
        self._asked = tuple(x for x in profile.reads if x.send is not None)
        self._printing = tuple(x.reply for x in profile.reads if x.send is None and x.reply is not None)
        self.polls: tuple[tuple[str, ...], ...] = tuple(x.reply.names if x.reply else () for x in self._asked)
        self.printed: tuple[str, ...] = tuple(name for reply in self._printing for name in reply.names)
        self._replies = tuple(x.reply for x in (profile.identify, profile.keepalive, profile.safe, *profile.reads,
                                                *(o.exchange for o in profile.outputs.values()),
                                                *(a.exchange for a in profile.actions.values()))
                              if isinstance(x, Exchange) and x.reply is not None) + (
            () if profile.error is None else (profile.error,))
        self.modules = (Module(),)
        self.sent_at = float("-inf")
        self.doubtful = False
        self.trace: Callable[[str, str], None] | None = None
        self.about = ""
        self.hurry: Callable[[], bool] = lambda: False
        self.may_repeat: Callable[[], bool] = lambda: True                      # (nothing is asked a second time here)
        self.missed: Callable[[ExchangeFailed], None] = lambda exc: None
        self.is_there: Callable[[], None] = lambda: None
        self._stream: Stream | None = None
        self._buffer = bytearray()
        self._overdue = 0                   # so many lines have been taken after the time for that was over,
        self._overdue_since = 0.0           # ...the first of them then
        self._in_step = False
        self._asked_who = 0                 # so often it has been asked who it is without having said it yet
        self._who_was_last = False          # nothing has been sent since then
        self._still_to_say = 0              # as `_asked_who`, but none of them is ever given up: it may come very late
        self._certain_after = 0             # a typed line has gone out: so often it has to say who it is until its answer to
                                            # ...that line is over, whatever that looks like (`_get_in_step_after_a_line`)
        self._late: Reply | None = None     # the answer to the last question, which may still come
        # Without `identify`: what was sent and has not been answered yet, the oldest first. (None: a typed line, to which
        # anything may be the answer.)
        self._awaited: deque[tuple[str, Reply | None]] = deque(maxlen=_AWAITED_AT_MOST)
        self._heard_at = float("-inf")      # when the last line came that it does not print by itself
        self._silent_s = 0.0                # so long it has said nothing since the last answer that was missing
        self._unanswered = False            # the last command gets no reply: it may still be on its way
        self._next_at = 0.0                 # `pacing_ms` after the last command
        self._heard: dict[str, Reading] = {}
        self._given_up = False

    # ---- connecting ------------------------------------------------------------------------------------------
    def goes_on(self, before: Any, *, after_a_rest: bool) -> None:
        self.modules[0].goes_on(before.modules[0], after_a_rest=after_a_rest)
        self._next_at = before._next_at
        self._awaited, self._silent_s = before._awaited, before._silent_s     # (a serial port may still bring the answers)
        self._heard_at = max(before._heard_at, before.sent_at)

    def open(self, patience: Callable[[], float] = lambda: float("inf")) -> None:
        """Connect, and wait until the board has said who it is, or, if its file has no `identify`, answered anything."""
        self.close()
        self.about = "connect"
        self._stream = self._connect()
        try:
            if self.profile.settings.boot_delay_ms:
                self._sleep(self.profile.settings.boot_delay_ms / 1000)
            within = time_to_ask(patience)
            if self.profile.identify is None:
                self._in_step = self._wait_for_an_answer(within)
            else:
                self._ask_who_it_is(within)
                self._in_step = True
        except BaseException:
            self.close()
            raise

    def _ask_who_it_is(self, within: float) -> None:
        identify = self.profile.identify
        assert identify is not None
        end, other = self._clock() + within, ""
        while self._clock() < end:                              # (what it says while it starts may look like an answer)
            self._check_given_up()
            self._write(identify.render())
            until = min(self._clock() + _ASK_EVERY_S, end)
            while (line := self._line(until)) is not None:
                self._check_given_up()
                if self._says_who_it_is(line):
                    self.modules[0].answered(self.sent_at)
                    return
                if not self._is_printed(line):
                    self._note("?", line)
                    other = line
        if other:
            expected = identify.reply
            raise InstrumentMismatch(
                f"another board answers here, or this one has not started within {within:.2g} s: it says "
                f"{excerpt(other)!r}, not {getattr(expected, 'template', None) or getattr(expected, 'example', '')!r} "
                f"({self.profile.display_name})")
        raise ExchangeFailed(f"the board did not say who it is within {within:.2g} s (asked: {identify.render()})",
                             kind="lost", wanted="connect", sent=identify.render())

    def _wait_for_an_answer(self, within: float) -> bool:
        """For one that says nothing about itself: its first question, until it is answered. False if another answer to it may
        still come. (One that can be asked nothing is taken as it is.)"""
        self._wait_for_quiet()
        end, tries, line = self._clock() + within, 0, self._asked[0].render() if self._asked else ""
        while line and self._clock() < end:
            self._check_given_up()
            again_at, tries = min(self._clock() + _ASK_EVERY_S, end), tries + 1
            try:
                self._exchange(self._asked[0], {}, "", "connect")
                break
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                if exc.kind == "refused":
                    break                                       # it is there, and says so
            self._sleep(max(0.0, again_at - self._clock()))
        else:
            if line:
                raise ExchangeFailed(f"the board does not answer within {within:.2g} s (asked: {line})", kind="lost",
                                     wanted="connect", sent=line)
        return tries < 2

    def _says_who_it_is(self, line: str) -> bool:
        if not self._is_who_it_is(line):
            return False
        self._note("<", line)
        self._asked_who = max(0, self._asked_who - 1)
        return True

    def _is_who_it_is(self, line: str) -> bool:
        identify = self.profile.identify
        return isinstance(identify, Exchange) and identify.reply is not None and identify.reply.match(line) is not None

    def give_up(self) -> None:
        """Stop waiting for a board that is just being opened (from another thread)."""
        self._given_up = True

    def _check_given_up(self) -> None:
        if self._given_up:
            raise ExchangeFailed("closed while it was being connected", kind="lost")

    def close(self) -> None:
        stream, self._stream = self._stream, None
        self._buffer.clear()
        self._in_step, self._asked_who, self._still_to_say, self._certain_after = False, 0, 0, 0
        if stream is not None:
            if self._unanswered:
                self._sleep(0.05)
            with contextlib.suppress(Exception):
                stream.close()

    # ---- exchanges -------------------------------------------------------------------------------------------
    def module(self, name: str) -> Module:
        return self.modules[0]

    def module_of(self, index: int) -> Module:
        return self.modules[0]

    def poll(self, index: int) -> dict[str, Reading]:
        """One of `polls`: ask, and what each of its channels says."""
        names = self.polls[index]
        return self._readings(self._exchange(self._asked[index], {}, "", f"read {', '.join(names)}"))

    def set(self, output: str, value: Value, last_moment: Callable[[], None] | None = None) -> None:
        out = self.profile.outputs[output]
        self._exchange(out.exchange, {"value": out.wire(value)}, output, f"{output} = {shown(value)}", last_moment)

    def make_safe(self) -> bool:
        """The file's one line that makes everything safe; False if it has none."""
        if self.profile.safe is None:
            return False
        self._exchange(self.profile.safe, {}, "", "make everything safe")
        return True

    def run(self, action: str, params: dict[str, Value],
            last_moment: Callable[[], None] | None = None) -> dict[str, str]:
        a = self.profile.actions[action]
        return self._exchange(a.exchange, a.wire(params), action, action, last_moment)

    def keepalive(self, timeout_ms: int) -> None:
        if isinstance(self.profile.keepalive, Exchange):
            self._exchange(self.profile.keepalive, {"timeout_ms": timeout_ms}, "", "sign of life")

    def ask_who(self) -> None:
        """Is it still there? For a board that is asked nothing else."""
        assert self.profile.identify is not None
        self._exchange(self.profile.identify, {}, "", "who are you")

    def listen(self, timeout: float) -> dict[str, Reading]:
        """What the board has printed by itself since the last time, waiting `timeout` for it at most. If that is a lot, the
        last value of each channel counts: a board prints whether anybody listens or not. After a typed line nothing counts
        until its answer is over: that may look the same."""
        if self._certain_after:
            self.get_in_step()
        self.about, until = "", self._clock() + timeout
        self._hear_what_has_come()
        while not self._heard and self._clock() < until and (line := self._line(until)) is not None:
            self._unexpected(line)
            self._hear_what_has_come()
        heard, self._heard = self._heard, {}
        return heard

    def _hear_what_has_come(self) -> None:
        """Lines that nobody waits for: printed ones, a late answer, a log line."""
        while (line := self._line(self._clock())) is not None:
            self._unexpected(line)

    def say(self, line: str, last_moment: Callable[[], None]) -> list[str]:
        """What a person has typed, once, and every line that comes within `reply_timeout_ms`, or until somebody is in a hurry.
        None of them says how anything is: that is only certain after `get_in_step`."""
        said, waits = [], self.profile.settings.reply_timeout_ms / 1000
        with self._failing(wanted="a typed line", sent=line):
            while self._whatever_comes(self._clock()) is not None:
                pass                                            # (what has come before)
            self._write(line, last_moment)
            self._owes(line, None)
            self._in_step, self._late, self._certain_after, until = False, None, 1, self._clock() + waits
            self._who_was_last = False                          # (if that was the line: a person has asked, not `get_in_step`)
            while (now := self._clock()) < until and not self.hurry():
                heard = self._whatever_comes(min(until, now + _LOOKS_EVERY_S))
                if heard is not None and len(said) < _LINES_AT_ONCE:
                    said.append(heard)
            self._unanswered, self._silent_s = not said, 0.0
            # What it was asked before may still be answered, and so may this line, even with who it is. One more is new.
            self._certain_after = min(self._still_to_say, _STILL_TO_SAY_AT_MOST) + 2
        return said

    def _whatever_comes(self, until: float) -> str | None:
        """The next line, whatever it is about; also the beginning of one that has no end."""
        try:
            line = self._line(until)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise
            line = exc.received
        if line is not None and not self._is_printed(line) and not (self._asked_who and self._says_who_it_is(line)):
            self._has_come(line)
            self._note("<" if any(self._fits(reply, line) is not None for reply in self._replies) else "?", line)
        return line

    def get_in_step(self) -> None:
        """Whatever was still to come has come: from now on nothing that is heard is older than what was sent last."""
        self.about = ""
        with self._failing(wanted="who are you", sent="" if self.profile.identify is None else self.profile.identify.render()):
            self._get_in_step()
        self._heard.clear()

    @contextlib.contextmanager
    def _failing(self, **about: str) -> Iterator[None]:
        """What has to be done after a failure, and what it was `about`."""
        try:
            yield
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                self.close()
            elif exc.kind != "refused":
                self._in_step = False
            raise ExchangeFailed(exc.why, kind=exc.kind, received=exc.received, **about) from exc

    def _exchange(self, exchange: Exchange, values: Mapping[str, Any], channel: str, wanted: str,
                  last_moment: Callable[[], None] | None = None) -> dict[str, str]:
        line = exchange.render(values)
        self.about, self.doubtful = "", False   # (what comes before the question is no answer to it)
        with self._failing(channel=channel, wanted=wanted, sent=line):
            self._get_in_step(asks_who=exchange is self.profile.identify)
            self.about = wanted
            self._write(line, last_moment)
            self._late = exchange.reply
            if exchange.reply is None:
                self._unanswered = True
                return {}
            self._owes(line, exchange.reply)
            answer = self._reply(exchange, self.profile.settings.reply_timeout_ms / 1000)
            self._in_step, self._late = True, None
            return answer

    def _reply(self, exchange: Exchange, timeout: float) -> dict[str, str]:
        """The answer, whatever other lines come before it. If it was asked more than once who it is, it may say so more than
        once: that must not be taken for something else."""
        sent_at, others, expected = self._clock(), deque(maxlen=_OTHERS_KEPT), exchange.reply
        until = sent_at + timeout
        assert expected is not None
        while (line := self._line(until)) is not None:
            if self._asked_who and exchange is not self.profile.identify and self._says_who_it_is(line):
                continue
            found = self._fits(expected, line)
            if found is not None:
                self.doubtful = self._may_be_about_something_else(line)
                self._has_come(line)
                self._note("<", line)
                self._asked_who = 0
                if exchange is not self.profile.identify:
                    self._still_to_say = 0              # (it works through its commands in order)
                self.modules[0].answered(sent_at)
                self.is_there()
                return found
            if self.profile.error is not None and (said := self.profile.error.match(line)) is not None:
                self._has_come(line)
                self._note("<", line)
                self.modules[0].answered(sent_at)
                self.is_there()
                raise ExchangeFailed(f"the board said: {said.get('message', line)}", kind="refused", received=line)
            if self._unexpected(line):
                others.append(line)
        self._silent_s = 0.0
        if others:
            raise ExchangeFailed(f"no reply that fits within {timeout:g} s, only {excerpt(others[-1])!r}", kind="garbled",
                                 received=excerpt(" | ".join(others)))
        raise ExchangeFailed(f"no reply within {timeout:g} s", kind="no reply")

    # ---- which answer belongs to which question, without `identify` ----------------------------------------------
    def _owes(self, line: str, reply: Reply | None) -> None:
        if self.profile.identify is None:
            self._awaited.append((line, reply))

    def _can_answer(self, line: str, reply: Reply | None) -> bool:
        error = self.profile.error
        return reply is None or self._fits(reply, line) is not None or error is not None and error.match(line) is not None

    def _may_be_about_something_else(self, line: str) -> bool:
        """It fits the last question. But another one, to which it may be the answer as well, has not been answered yet."""
        return any(each != self._awaited[-1] and self._can_answer(line, each[1]) for each in self._awaited)

    def _has_come(self, line: str) -> None:
        """An answer: that to the oldest question it fits. What was asked before that one was lost."""
        self._heard_at = self._clock()
        its = next((n for n, (_sent, reply) in enumerate(self._awaited) if self._can_answer(line, reply)), None)
        for _ in range(0 if its is None else its + 1):
            self._awaited.popleft()

    def _forget_what_was_lost(self) -> None:
        """Before something is sent: a board that still had to answer would have said so in all that silence."""
        if self._awaited:
            self._silent_s += self._clock() - max(self.sent_at, self._heard_at)
            if self._silent_s >= _SLOWEST * self.profile.settings.reply_timeout_ms / 1000:
                self._awaited.clear()

    def _get_in_step(self, *, asks_who: bool = False) -> None:
        """An answer is missing: whatever comes until the board has said who it is belongs to an earlier question. It may need
        longer for that too, so it is not asked again at once; and if it was asked several times, it says so as often, unless
        nothing more comes. `asks_who`: that is the next question anyway."""
        if self._stream is None:
            raise ExchangeFailed("not connected", kind="lost")
        after_a_line = self._certain_after > 0
        if self._in_step or asks_who and not after_a_line:
            self._hear_what_has_come()
            return
        elif self.profile.identify is None:
            self._wait_for_quiet()
        elif after_a_line:
            self._get_in_step_after_a_line(self.profile.identify.render())
        else:
            waits, said, self.about = self.profile.settings.reply_timeout_ms / 1000, False, "who are you"
            if not (self._asked_who and self._who_was_last) or self._clock() >= self.sent_at + 1.9 * waits:
                self._write(self.profile.identify.render())
            until = self._clock() + waits
            while self._asked_who and (line := self._line(until)) is not None:
                if self._says_who_it_is(line):
                    said, until = True, self._clock() + waits
                else:
                    was_late = self._late is not None
                    self._unexpected(line)
                    if was_late and self._late is None:             # ID? was queued behind the late answer
                        until = self._clock() + waits
            if not said:                    # (whether that is the end of contact, `timeout_s` says)
                raise ExchangeFailed("the board no longer answers", kind="no reply")
        if after_a_line:                        # (what it has said since then may have been the answer to it)
            self._heard.clear()
        self._in_step, self._certain_after = True, 0

    def _get_in_step_after_a_line(self, who_are_you: str) -> None:
        """Nobody knows what the answer to a typed line looks like, nor when it comes. So the board is asked who it is again and
        again, until it has said so more often than can be the answers to anything before. That may take a while; it is there."""
        waits, self.about = self.profile.settings.reply_timeout_ms / 1000, "who are you"
        asks = not (self._still_to_say and self._who_was_last) or self._clock() >= self.sent_at + 1.9 * waits
        while self._certain_after:
            if asks:
                self._write(who_are_you)
            asks, until = True, self._clock() + waits
            while (line := self._line(until)) is not None and not self._says_who_it_is(line):
                self._unexpected(line)
            if line is None:
                raise ExchangeFailed("the board no longer answers", kind="no reply")
            self._certain_after -= 1
            self.is_there()

    def _wait_for_quiet(self) -> None:
        """Nothing more comes, except what the board prints by itself: that is no late answer."""
        until, give_up_at = self._clock() + _QUIET_S, self._clock() + 5 * _QUIET_S
        while (line := self._line(min(until, give_up_at))) is not None:
            if self._unexpected(line):
                until = self._clock() + _QUIET_S

    # ---- lines -----------------------------------------------------------------------------------------------
    def _write(self, line: str, last_moment: Callable[[], None] | None = None) -> None:
        assert self._stream is not None
        if (pause := self._next_at - self._clock()) > 0:
            self._sleep(pause)
        if last_moment is not None:
            last_moment()
        self._forget_what_was_lost()
        self._note(">", line)
        self._unanswered = False
        self._who_was_last = isinstance(self.profile.identify, Exchange) and line == self.profile.identify.render()
        self._asked_who += self._who_was_last
        self._still_to_say += self._who_was_last
        try:
            self._stream.write((line + self.profile.settings.eol).encode("utf-8"))
        finally:                                # (if that failed, it may have been sent all the same)
            self.sent_at = self.modules[0].sent_at = self._clock()
            self._next_at = self.sent_at + self.profile.settings.pacing_ms / 1000

    def _line(self, until: float) -> str | None:
        """The next line that is not empty, or None if none is complete by then. What has come already still counts after
        that (this PC may have been busy), but not without end: some boards never stop talking."""
        assert self._stream is not None
        now, empty = self._clock(), 0
        self._overdue = self._overdue + 1 if now >= until else 0
        if self._overdue == 1:
            self._overdue_since = now
        elif self._overdue > _LINES_AT_ONCE or self._overdue and now > self._overdue_since + _READS_THEM_WITHIN_S:
            self._overdue = 0
            return None
        while True:
            end = next((i for i, byte in enumerate(self._buffer) if byte in b"\r\n"), None)
            if end is not None:
                line = bytes(self._buffer[:end]).decode("utf-8", "replace").strip()
                del self._buffer[:end + 1]
                if line:
                    if self._is_who_it_is(line):
                        self._still_to_say = max(0, self._still_to_say - 1)
                    return line
                empty += 1
                if (now := self._clock()) > until + _READS_THEM_WITHIN_S or empty > _LINES_AT_ONCE and now >= until:
                    self._overdue = 0
                    return None
                continue
            if len(self._buffer) > _LONGEST_LINE:
                start = bytes(self._buffer[:100]).decode("utf-8", "replace")
                self._buffer.clear()
                raise ExchangeFailed(f"more than {_LONGEST_LINE} bytes without the end of a line (wrong baudrate?)",
                                     kind="garbled", received=start)
            data = self._stream.read(max(0.0, until - self._clock()))
            if data:
                self._buffer += data
            elif self._clock() >= until:
                self._overdue = 0
                return None

    def _fits(self, reply: Reply, line: str) -> dict[str, str] | None:
        """Match `reply`, except a bare `{channel}` reply does not swallow garbage that cannot be a value or fault."""
        found = reply.match(line)
        if found is not None and type(reply) is Reply and len(reply.names) == 1 and reply.template == f"{{{reply.names[0]}}}":
            name = reply.names[0]
            channel = self.profile.outputs.get(name) or self.profile.inputs.get(name)
            if channel is not None and channel.heard(found[name]).fault == "invalid":
                return None
        return found

    def _is_printed(self, line: str) -> bool:
        """A line that the board prints by itself, by its file: its values are kept."""
        for reply in self._printing:
            found = self._fits(reply, line)
            if found is not None:
                self._note("<", line)
                self._heard.update(self._readings(found))
                return True
        return False

    def _unexpected(self, line: str) -> bool:
        """A line nobody asked for. True if it fits nothing in the file."""
        if self._is_printed(line):
            return False
        self._has_come(line)
        self._note("?", line)
        if self._late is not None and self._fits(self._late, line) is not None:
            self._late = None
            self.is_there()
        return True

    def _readings(self, found: Mapping[str, str]) -> dict[str, Reading]:
        now = self._clock()
        channels = {**self.profile.outputs, **self.profile.inputs}
        return {name: replace(channels[name].heard(text), at=now) for name, text in found.items() if name in channels}

    def _note(self, way: str, line: str) -> None:
        if self.trace is not None:
            self.trace(way, line)
