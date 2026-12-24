"""A board that speaks text: one command, one reply.

Text has no message numbers, so an answer that comes late could be taken for the next one. After a missing or garbled
reply the link therefore asks `identify` first and ignores everything before that answer. A board works through its
commands in order, so whatever was still to come has come by then.

Used from one thread; only `give_up()` may come from another."""
from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping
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
_LINES_AT_ONCE = 1000           # that have come already; so nobody who never stops talking takes up all the time


def excerpt(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


class TextLink:
    def __init__(self, profile: IoProfile, connect: Callable[[], Stream], *,
                 clock: Callable[[], float] = steady, sleep: Callable[[float], None] = time.sleep) -> None:
        self.profile = profile
        self._connect, self._clock, self._sleep = connect, clock, sleep
        self._asked = tuple(x for x in profile.reads if x.send is not None)
        self._printing = tuple(x.reply for x in profile.reads if x.send is None and x.reply is not None)
        self.polls: tuple[tuple[str, ...], ...] = tuple(x.reply.names if x.reply else () for x in self._asked)
        self.printed: tuple[str, ...] = tuple(name for reply in self._printing for name in reply.names)
        self.modules = (Module(),)
        self.sent_at = float("-inf")
        self.trace: Callable[[str, str], None] | None = None
        self.hurry: Callable[[], bool] = lambda: False
        self.may_repeat: Callable[[], bool] = lambda: True                      # (nothing is asked a second time here)
        self.missed: Callable[[ExchangeFailed], None] = lambda exc: None
        self._stream: Stream | None = None
        self._buffer = bytearray()
        self._in_step = False
        self._unanswered = False            # the last command gets no reply: it may still be on its way
        self._next_at = 0.0                 # `pacing_ms` after the last command
        self._heard: dict[str, Reading] = {}
        self._given_up = False

    # ---- connecting ------------------------------------------------------------------------------------------
    def goes_on(self, before: Any, *, after_a_rest: bool) -> None:
        self.modules[0].goes_on(before.modules[0], after_a_rest=after_a_rest)

    def open(self, patience: Callable[[], float] = lambda: float("inf")) -> None:
        """Connect, and wait until the board has said who it is."""
        self.close()
        self._stream = self._connect()
        try:
            if self.profile.settings.boot_delay_ms:
                self._sleep(self.profile.settings.boot_delay_ms / 1000)
            within = time_to_ask(patience)
            if self.profile.identify is None:
                self._wait_for_quiet()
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
                if identify.reply.match(line) is not None:
                    self._note("<", line)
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

    def give_up(self) -> None:
        """Stop waiting for a board that is just being opened (from another thread)."""
        self._given_up = True

    def _check_given_up(self) -> None:
        if self._given_up:
            raise ExchangeFailed("closed while it was being connected", kind="lost")

    def close(self) -> None:
        stream, self._stream = self._stream, None
        self._buffer.clear()
        self._in_step = False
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
        last value of each channel counts: a board prints whether anybody listens or not."""
        until = self._clock() + timeout
        self._hear_what_has_come()
        while not self._heard and self._clock() < until and (line := self._line(until)) is not None:
            self._unexpected(line)
            self._hear_what_has_come()
        heard, self._heard = self._heard, {}
        return heard

    def _hear_what_has_come(self) -> None:
        """Lines that nobody waits for: printed ones, a late answer, a log line."""
        for _ in range(_LINES_AT_ONCE):
            if (line := self._line(self._clock())) is None:
                break
            self._unexpected(line)

    def _exchange(self, exchange: Exchange, values: Mapping[str, Any], channel: str, wanted: str,
                  last_moment: Callable[[], None] | None = None) -> dict[str, str]:
        line = exchange.render(values)
        about = {"channel": channel, "wanted": wanted, "sent": line}
        try:
            self._get_in_step()
            self._write(line, last_moment)
            if exchange.reply is None:
                self._unanswered = True
                return {}
            return self._reply(exchange.reply, self.profile.settings.reply_timeout_ms / 1000)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                self.close()
            elif exc.kind != "refused":
                self._in_step = False
            raise ExchangeFailed(exc.why, kind=exc.kind, received=exc.received, **about) from exc

    def _reply(self, expected: Reply, timeout: float) -> dict[str, str]:
        """The answer, whatever other lines come before it."""
        sent_at, others = self._clock(), []
        until = sent_at + timeout
        while (line := self._line(until)) is not None:
            found = expected.match(line)
            if found is not None:
                self._note("<", line)
                self.modules[0].answered(sent_at)
                return found
            if self.profile.error is not None and (said := self.profile.error.match(line)) is not None:
                self._note("<", line)
                self.modules[0].answered(sent_at)
                raise ExchangeFailed(f"the board said: {said.get('message', line)}", kind="refused", received=line)
            if self._unexpected(line):
                others.append(line)
        if others:
            raise ExchangeFailed(f"no reply that fits within {timeout:g} s, only {excerpt(others[-1])!r}", kind="garbled",
                                 received=excerpt(" | ".join(others)))
        raise ExchangeFailed(f"no reply within {timeout:g} s", kind="no reply")

    def _get_in_step(self) -> None:
        if self._stream is None:
            raise ExchangeFailed("not connected", kind="lost")
        if self._in_step:
            self._hear_what_has_come()
        elif self.profile.identify is None:
            self._wait_for_quiet()
        else:
            identify = self.profile.identify
            self._write(identify.render())
            until = self._clock() + self.profile.settings.reply_timeout_ms / 1000
            while (line := self._line(until)) is not None:
                if identify.reply.match(line) is not None:
                    self._note("<", line)
                    break
                self._unexpected(line)
            else:
                raise ExchangeFailed("the board no longer answers", kind="lost")
        self._in_step = True

    def _wait_for_quiet(self) -> None:
        give_up_at = self._clock() + 5 * _QUIET_S
        while self._clock() < give_up_at and (line := self._line(self._clock() + _QUIET_S)) is not None:
            self._unexpected(line)

    # ---- lines -----------------------------------------------------------------------------------------------
    def _write(self, line: str, last_moment: Callable[[], None] | None = None) -> None:
        assert self._stream is not None
        if (pause := self._next_at - self._clock()) > 0:
            self._sleep(pause)
        if last_moment is not None:
            last_moment()
        self._note(">", line)
        self._unanswered = False
        try:
            self._stream.write((line + self.profile.settings.eol).encode("utf-8"))
        finally:                                # (if that failed, it may have been sent all the same)
            self.sent_at = self._clock()
            self._next_at = self.sent_at + self.profile.settings.pacing_ms / 1000

    def _line(self, until: float) -> str | None:
        """The next line that is not empty, or None if none is complete by then."""
        assert self._stream is not None
        while True:
            end = next((i for i, byte in enumerate(self._buffer) if byte in b"\r\n"), None)
            if end is not None:
                line = bytes(self._buffer[:end]).decode("utf-8", "replace").strip()
                del self._buffer[:end + 1]
                if line:
                    return line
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
                return None

    def _is_printed(self, line: str) -> bool:
        """A line that the board prints by itself, by its file: its values are kept."""
        for reply in self._printing:
            found = reply.match(line)
            if found is not None:
                self._note("<", line)
                self._heard.update(self._readings(found))
                return True
        return False

    def _unexpected(self, line: str) -> bool:
        """A line nobody asked for. True if it fits nothing in the file."""
        if self._is_printed(line):
            return False
        self._note("?", line)
        return True

    def _readings(self, found: Mapping[str, str]) -> dict[str, Reading]:
        now = self._clock()
        channels = {**self.profile.outputs, **self.profile.inputs}
        return {name: replace(channels[name].heard(text), at=now) for name, text in found.items() if name in channels}

    def _note(self, way: str, line: str) -> None:
        if self.trace is not None:
            self.trace(way, line)
