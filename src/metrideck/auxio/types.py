"""What the parts of an I/O board pass to each other, and to programs."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from ..drivers.protocols import SafeStateResult
from ..errors import ExchangeFailed, UncertainExecution
from .address import Table
from .messages import Message

Value = str | float         # a name from the description file ("on"), or a number


def shown(value: Value | None) -> str:
    """A value as people write it: 40, not 40.0."""
    if value is None:
        return "-"
    if isinstance(value, str):
        return value
    return f"{value:.0f}" if abs(value) < 1e15 and value == int(value) else f"{value:.7g}"


def with_unit(value: Value | None, unit: str) -> str:
    return f"{shown(value)} {unit}".rstrip()


def uncertain(exc: ExchangeFailed) -> UncertainExecution:
    """A command went out, and nobody knows what became of it."""
    return UncertainExecution(f"{exc}. It may have been done all the same; it is not sent again.")


@dataclass(frozen=True)
class Reading:
    """What one channel says. A fault never comes with a value: `open`, `range` (outside its limits), `invalid`
    (something that is no number, such as nan), `stale` (nothing new for too long), or a word of the file."""

    channel: str
    value: Value | None
    unit: str = ""
    fault: str | None = None
    at: float | None = None

    def asked_for(self, at: float = float("-inf")) -> Reading:
        """The same once somebody has asked (`at`): that nothing has come since is a fault then."""
        if self.at is not None and self.at >= at and (self.value is not None or self.fault is not None):
            return self
        return self if self.fault is not None else replace(self, value=None, fault="stale")

    def __str__(self) -> str:
        if self.fault is not None:
            return f"fault: {self.fault}"
        if self.value is None:
            return "not read yet"
        return f"{shown(self.value)} {self.unit}".rstrip()


@dataclass(frozen=True)
class OutputView:
    """One output as the controller knows it. `safe`: the board has said so twice in a row. `away`: it is not at its safe
    value. `sent`: it cannot report itself, `asked` is what it was told last. `unknown`: nobody can say right now, or it
    should be safe, and the board has not taken that."""

    channel: str
    state: Literal["safe", "away", "sent", "unknown"]
    value: Value | None                 # what the board says
    asked: Value | None                 # what it was last told
    safe: Value
    unit: str = ""
    when: Literal["now", "after_power"] = "after_power"
    responsible: str | None = None      # the program that moved it away from safe
    responsible_pid: int = 0
    on_record: bool = False             # MetriDeck has it down as away from safe, whoever moved it


def may_be_away(out: OutputView) -> bool:
    """Is it, or may it be, away from its safe value?"""
    if out.state == "unknown":                      # (if nobody has moved it, it has only not been read yet)
        return out.on_record or out.asked is not None and out.asked != out.safe
    return out.state != "safe" and not (out.state == "sent" and out.asked == out.safe)


@dataclass(frozen=True)
class ErrorEntry:
    """Something that went wrong with the board; what repeats is counted. Times of day (`time.time()`)."""

    at: float
    channel: str
    wanted: str
    sent: str
    received: str
    why: str
    count: int
    last_at: float


@dataclass(frozen=True)
class Lock:
    """The Safe State that has locked a board. `at`: time of day."""

    by: str
    at: float


@dataclass(frozen=True)
class IoView:
    """Everything the controller knows about a board, at one moment (`seq` puts the views in order)."""

    instrument: str
    model: str
    incarnation: str
    seq: int
    latched: bool
    stop_revision: int
    controller: str | None
    controller_name: str | None
    controller_pid: int
    contact: Literal["open", "closed", "lost"]
    lost_since: float | None            # time of day
    goes_safe_by_itself: bool
    timeout_s: float
    outputs: tuple[OutputView, ...]
    inputs: tuple[Reading, ...]
    actions: tuple[str, ...]
    last_error: ErrorEntry | None
    error_count: int
    note: str
    lock: Lock | None = None            # while it is `latched`

    def output(self, name: str) -> OutputView:
        for out in self.outputs:
            if out.channel == name:
                return out
        raise KeyError(name)


@dataclass(frozen=True)
class SetResult:
    """`serial`: what the program acknowledges once it has this answer (`IoController.acknowledge`)."""

    serial: int
    output: OutputView
    view: IoView


@dataclass(frozen=True)
class IoStop:
    """A Safe State: one result for each output. `record_error`: the lock could not be written to disk."""

    revision: int
    results: tuple[SafeStateResult, ...]
    by: str
    at: float
    record_error: str = ""


@dataclass(frozen=True)
class Watched:
    """The view, and what has been said since the last question; `missed`: so many messages are no longer kept."""

    view: IoView
    messages: tuple[Message, ...]
    missed: int


@dataclass(eq=False)
class Module:
    """One of the modules on a cable. A board that speaks text is just one, and so are most Modbus files.

    `reached`: when the last message that it has answered was sent (None: not known, only `Contact` says it); `replies`: so
    many answers have come. For Modbus, `misses`: messages without an answer since; `tried`: when the last of them was given
    up; `sent_at`: when it was sent something last; `next_at`: until then it is to be sent nothing at all (`min_poll_ms`).

    `quiet_until`: the same, so that its own timer runs out (`leave_alone`); None: it has answered since."""

    device: int = 0
    one_of_several: bool = False
    reached: float | None = None
    replies: int = 0
    tried: float = float("-inf")
    misses: int = 0
    sent_at: float = float("-inf")
    next_at: float = float("-inf")
    quiet_until: float | None = None
    quiet_for: float = 0.0

    @property
    def silent(self) -> bool:
        """It does not answer, while others may. (If it is the only one, that is what `Contact` is for.)"""
        return self.one_of_several and self.misses >= 2

    @property
    def free_at(self) -> float:
        """It may be sent something again."""
        return self.next_at if self.quiet_until is None else max(self.next_at, self.quiet_until)

    def sent(self, at: float, next_at: float) -> None:
        self.sent_at, self.next_at = at, next_at
        if self.left_alone(at):                                 # (it was on its way already: its timer starts anew)
            self.quiet_until = at + self.quiet_for

    def answered(self, sent_at: float) -> None:
        self.reached, self.replies = sent_at, self.replies + 1
        if self.quiet_until is None or sent_at >= self.quiet_until:         # (else its answer was on its way already)
            self.misses, self.quiet_until = 0, None

    def missed(self, now: float) -> None:
        self.tried, self.misses = now, self.misses + 1

    def goes_on(self, before: Module, *, after_a_rest: bool) -> None:
        """The same module on a new connection: what was before still counts. `after_a_rest`: somebody may have repaired it,
        but it is not to be asked too soon."""
        self.sent_at, self.next_at = before.sent_at, before.next_at
        if not after_a_rest:
            self.reached, self.tried, self.misses = before.reached, before.tried, before.misses
            self.quiet_until, self.quiet_for = before.quiet_until, before.quiet_for

    def leave_alone(self, for_s: float) -> None:
        """Send it nothing until so long after the last message, once, as it may hear, and only not be heard."""
        if self.quiet_until is None:
            self.quiet_until, self.quiet_for, self.misses = self.sent_at + for_s, for_s, max(self.misses, 2)

    def left_alone(self, now: float) -> bool:
        return self.quiet_until is not None and now < self.quiet_until


class BoardLink(Protocol):
    """How the controller talks to a board, whatever it speaks. Used from one thread, except `give_up`. Everything may
    raise `ExchangeFailed`; after the kind `lost` it has to be opened anew.

    `last_moment` is called right before the command itself goes out, after any wait and whatever has to be asked first.
    What it raises is raised, and nothing is sent then.

    `open` asks the board who it is, until it has said so, or `patience` is over: so long at most, from the first question
    on. `goes_on`: this link follows another one to the same board. `sent_at`: when the last message went out.

    Set by whoever uses the link: `hurry` says that something more urgent waits (waiting ends with `Interrupted` then),
    `may_repeat` whether a question may be asked a second time, and `missed` gets a failure that is not raised: it is asked
    a second time, or these channels are read apart from now on. `is_there` is called at each answer, also one that is too
    late for its question. (Not if it only says who it is before it is asked something else: one that
    can do no more than that is out of reach.) `trace` hears each message; `about` says what that one is for, or nothing if
    it was not asked for.

    A board that speaks text can be told something that its file does not know (`say`). `get_in_step` afterwards: from then on
    nothing that is heard is older than that. In a Modbus module, coils and registers that its file does not know can be read
    and written (`read_raw`, `write_raw`), also in one that is none of `modules` (`module_at`).

    `doubtful`: what the last question brought (`poll`, `read_raw`) may be the late answer to another one: it says nothing, and
    has to be asked again. Each such answer brings the end of that nearer.

    `is_behind`: a module that answers may still answer a command from long ago, too, as far as anybody knows; then one that
    looks like it is in doubt. Each question that is answered brings the end of that nearer."""

    doubtful: bool
    is_behind: bool
    polls: tuple[tuple[str, ...], ...]          # what is read together; `poll` may put two in the place of one instead
    modules: tuple[Module, ...]                 # with several, each has at least one of the `polls`, if only an empty one
    printed: tuple[str, ...]                    # what the board says by itself
    sent_at: float
    trace: Callable[[str, str], None] | None
    about: str
    hurry: Callable[[], bool]
    may_repeat: Callable[[], bool]
    missed: Callable[[ExchangeFailed], None]
    is_there: Callable[[], None]

    def goes_on(self, before: Any, *, after_a_rest: bool) -> None: ...
    def open(self, patience: Callable[[], float] = ...) -> None: ...
    def give_up(self) -> None: ...
    def close(self) -> None: ...
    def module(self, name: str) -> Module: ...          # of a channel or an action
    def module_of(self, index: int) -> Module: ...      # of one of `polls`
    def poll(self, index: int) -> dict[str, Reading]: ...
    def set(self, output: str, value: Value, last_moment: Callable[[], None] | None = None) -> None: ...
    def make_safe(self) -> bool: ...
    def run(self, action: str, params: dict[str, Value],
            last_moment: Callable[[], None] | None = None) -> dict[str, str]: ...
    def say(self, line: str, last_moment: Callable[[], None]) -> list[str]: ...
    def get_in_step(self) -> None: ...
    def module_at(self, device: int) -> Module: ...
    def read_raw(self, device: int, table: Table, address: int, count: int) -> list[int]: ...
    def write_raw(self, device: int, table: Table, address: int, words: list[int], last_moment: Callable[[], None]) -> None: ...
    def keepalive(self, timeout_ms: int) -> None: ...
    def ask_who(self) -> None: ...
    def listen(self, timeout: float) -> dict[str, Reading]: ...
