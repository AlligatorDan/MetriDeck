"""Which line is which. A board that speaks text does not say what it answers: a line is known by its looks alone. So a file
in which one of its lines could be taken for another one is refused, before a sensor is read as a relay.

Answers to questions come one after the other, so they may look alike. What the board says by itself comes at any time, an
error in the place of any answer, and the answer to `identify` is where everything late ends."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .profile import Channel, Reply

_ANY_WORDS = ("0", "x", "not now")              # for a name that is no channel, such as {version} or {message}


def _examples(reply: Reply, channels: Mapping[str, Channel]) -> set[str]:
    """Lines the board could say here: each channel at one of its limits, with one of its words, or one of its faults."""
    words = {name: _words(channels[name]) if name in channels else _ANY_WORDS for name in reply.names}
    lines = set()
    for n in range(max(map(len, words.values()), default=1)):
        line = reply.render({name: some[n % len(some)] for name, some in words.items()})
        lines |= {line, line.replace(": ", ":").replace(", ", ",")}             # (JSON is also written without spaces)
    return {line for line in lines if reply.match(line) is not None}


def _words(channel: Channel) -> tuple[str, ...]:
    numbers = [channel.wire(limit) for limit in (channel.min, channel.max) if limit is not None and channel.values is None]
    return (*(channel.values or {}).values(), *(numbers or ["0", "-12.5"] if channel.values is None else []),
            *channel.faults.values())


def check_lines(printed: Iterable[tuple[str, Reply]], answers: Iterable[tuple[str, Reply]], identify: Reply | None,
                error: Reply | None, channels: Mapping[str, Channel]) -> None:
    """`printed`: what the board says by itself. `answers`: all others but the one to `identify`. Each with its place in the
    file. `ValueError` if two could not be told apart."""
    printed, answers = list(printed), list(answers)
    who = [("identify", identify)] if identify is not None else []
    wrong = [("error", error)] if error is not None else []
    for (where, reply), others in (
            *((one, [other for other in (*printed, *answers, *who, *wrong) if other is not one]) for one in printed),
            *((one, [*printed, *who, *wrong]) for one in answers), *((one, [*printed, *wrong]) for one in who),
            *((one, [*answers, *who]) for one in wrong)):
        for line in sorted(_examples(reply, channels)):
            for elsewhere, other in others:
                if other.match(line) is not None:
                    raise ValueError(f"{where}: a line such as {line!r} would also fit {elsewhere}, so nobody could tell which "
                                     "of them it is. Let the board begin each of its lines with a word of its own")
