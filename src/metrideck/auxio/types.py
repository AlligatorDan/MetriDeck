"""What the parts of an I/O board pass to each other, and to programs."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from ..drivers.protocols import SafeStateResult
from ..errors import ExchangeFailed, UncertainExecution

Value = str | float         # a name from the description file ("on"), or a number


def shown(value: Value | None) -> str:
    """A value as people write it: 40, not 40.0."""
    if value is None:
        return "-"
    return value if isinstance(value, str) else f"{value:g}"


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

    def asked_for(self) -> Reading:
        """The same once somebody has asked: that nothing has come is a fault then."""
        return self if self.value is not None or self.fault is not None else replace(self, fault="stale")

    def __str__(self) -> str:
        if self.fault is not None:
            return f"fault: {self.fault}"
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


@dataclass(eq=False)
class Module:
    """One of the modules on a cable. A board that speaks text is just one, and so are most Modbus files.

    `reached`: when the last message that it has answered was sent (None: not known, only `Contact` says it). For Modbus,
    `misses`: messages without an answer since; `tried`: when the last of them was given up; `next_at`: until then it is to
    be sent nothing at all (`min_poll_ms`)."""

    device: int = 0
    one_of_several: bool = False
    reached: float | None = None
    tried: float = float("-inf")
    misses: int = 0
    next_at: float = float("-inf")

    @property
    def silent(self) -> bool:
        """It does not answer, while others may. (If it is the only one, that is what `Contact` is for.)"""
        return self.one_of_several and self.misses >= 2

    def answered(self, sent_at: float) -> None:
        self.reached, self.misses = sent_at, 0

    def missed(self, now: float) -> None:
        self.tried, self.misses = now, self.misses + 1

    def goes_on(self, before: Module) -> None:
        """The same module on a new connection: what was before still counts."""
        self.reached, self.tried, self.misses, self.next_at = before.reached, before.tried, before.misses, before.next_at

    def cut_off(self, now: float, timeout: float) -> bool:
        """For it, contact is lost."""
        return self.one_of_several and self.reached is not None and now - self.reached >= timeout


class BoardLink(Protocol):
    """How the controller talks to a board, whatever it speaks. Used from one thread, except `give_up`. Everything may
    raise `ExchangeFailed`; after the kind `lost` it has to be opened anew.

    `last_moment` is called right before the command itself goes out, after any wait and whatever has to be asked first.
    What it raises is raised, and nothing is sent then.

    `open` waits so long at most until the board has said who it is. `sent_at`: when the last message went out.

    Set by whoever uses the link: `hurry` says that something more urgent waits (then nothing is asked a second time, and
    waiting ends with `Interrupted`), and `missed` gets a failure that is not raised: the second attempt has made it
    good, or other channels of the same poll could be read."""

    polls: tuple[tuple[str, ...], ...]          # what is read together; `poll` may split one of them into several
    modules: tuple[Module, ...]                 # with several, each has at least one of the `polls`, if only an empty one
    printed: tuple[str, ...]                    # what the board says by itself
    sent_at: float
    trace: Callable[[str, str], None] | None
    hurry: Callable[[], bool]
    missed: Callable[[ExchangeFailed], None]

    def open(self, within: float = ...) -> None: ...
    def give_up(self) -> None: ...
    def close(self) -> None: ...
    def module(self, name: str) -> Module: ...          # of a channel or an action
    def module_of(self, index: int) -> Module: ...      # of one of `polls`
    def poll(self, index: int) -> dict[str, Reading]: ...
    def set(self, output: str, value: Value, last_moment: Callable[[], None] | None = None) -> None: ...
    def make_safe(self) -> bool: ...
    def run(self, action: str, params: dict[str, Value],
            last_moment: Callable[[], None] | None = None) -> dict[str, str]: ...
    def keepalive(self, timeout_ms: int) -> None: ...
    def ask_who(self) -> None: ...
    def listen(self, timeout: float) -> dict[str, Reading]: ...
