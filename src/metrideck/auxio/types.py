"""What the parts of an I/O board pass to each other, and to programs."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from ..drivers.protocols import SafeStateResult

Value = str | float         # a name from the description file ("on"), or a number


def shown(value: Value | None) -> str:
    """A value as people write it: 40, not 40.0."""
    if value is None:
        return "-"
    return value if isinstance(value, str) else f"{value:g}"


@dataclass(frozen=True)
class Reading:
    """What one channel says. A fault never comes with a value: `open`, `range` (outside its limits), `invalid`
    (something that is no number, such as nan), `stale` (nothing new for too long), or a word of the file."""

    channel: str
    value: Value | None
    unit: str = ""
    fault: str | None = None
    at: float | None = None

    def __str__(self) -> str:
        if self.fault is not None:
            return f"fault: {self.fault}"
        return f"{shown(self.value)} {self.unit}".rstrip()


@dataclass(frozen=True)
class OutputView:
    """One output as the controller knows it. `safe`: the board has said so twice in a row. `away`: it is not at its safe
    value. `sent`: it cannot report itself, `asked` is what it was told last. `unknown`: nobody can say right now."""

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


class BoardLink(Protocol):
    """How the controller talks to a board, whatever it speaks. Used from one thread, except `give_up`. Everything may
    raise `ExchangeFailed`; after the kind `lost` it has to be opened anew."""

    polls: tuple[tuple[str, ...], ...]          # what is read together
    printed: tuple[str, ...]                    # what the board says by itself
    trace: Callable[[str, str], None] | None

    def open(self) -> None: ...
    def give_up(self) -> None: ...
    def close(self) -> None: ...
    def poll(self, index: int) -> dict[str, Reading]: ...
    def set(self, output: str, value: Value) -> None: ...
    def make_safe(self) -> bool: ...
    def run(self, action: str, params: dict[str, Value]) -> dict[str, str]: ...
    def keepalive(self, timeout_ms: int) -> None: ...
    def ask_who(self) -> None: ...
    def listen(self, timeout: float) -> dict[str, Reading]: ...
