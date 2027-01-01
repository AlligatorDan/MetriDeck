"""What the controller knows about one output, and what each reading of it means."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..drivers.protocols import SafeStateResult
from .access import Session
from .profile import Output
from .types import Module, OutputView, Reading, Value, shown

RETURNS_AT_MOST, RETURNS_WITHIN_S = 3, 30.0     # so often one that does not stay safe is made safe again by itself
_NEW_CHANGES_AT_MOST = 4                        # how many changing answers after a typed line before it counts as unstable


@dataclass
class OutputState:
    """`held`: it was moved away from safe and has not been confirmed safe since. `owed`: it has to be made safe.

    `unsure_since`: it is held, and since then nobody knows for certain that it is as it was set, or it should be safe and
    is not yet. `let_go`: because of that, its timer has been left to run out. `found_on`: an earlier service has left it on,
    and may not have been sure of it for a while."""

    spec: Output
    expected: Value | None = None       # what it was told last; None: whatever it says next
    reading: Reading | None = None      # what the board said last, on this connection
    safe_streak: int = 0                # so many times in a row it said safe (negative: something else)
    differs: int = 0                    # so many times in a row it was not as expected
    unread_since: float | None = None   # the board has said nothing about it since then, although it should have
    away_since: float | None = None     # its module fell silent, or its reading is too old; not asked since then
    held: bool = False
    owed: bool = False
    accepted: bool = False              # the board took its safe value (all there is to know with `readback: none`)
    told_safe: bool = False             # that has been sent since it was moved away: only then can it be safe
    sent_at: float = float("-inf")      # when that was sent last
    moves_until: float = float("-inf")  # it has been set, and is given time (`settle_ms`): what it says meanwhile is nothing
    breaks: int = 0                     # so many times in a row the connection broke at that
    trouble: str = ""                   # why it could not be made safe
    by: Session | None = None           # who set it last
    serial: int = 0
    told: bool = True                   # that program has acknowledged it
    unsure_since: float | None = None
    let_go: bool = False
    found_on: bool = False
    waits: bool = False                 # it is still on on purpose, until the supplies are off
    typed: bool = False                 # nobody has asked for a value since a person has typed something
    is_new: bool = False                # and it has not said the same twice in a row since: what counts is how it is found
    new_changes: int = 0                # how many times it changed while `is_new`
    by_hand: bool = False               # that was while the port was lent (`Loan`): its timer may not run, either
    returned: deque[float] = field(default_factory=lambda: deque(maxlen=RETURNS_AT_MOST))   # when it did not stay safe

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def safe(self) -> str:
        return shown(self.spec.safe)

    def with_unit(self, value: Value | None) -> str:
        return value if isinstance(value, str) else f"{shown(value)} {self.spec.unit}".rstrip()

    @property
    def silent(self) -> bool:
        """It has not said what it is, since `forget_reading`."""
        return self.reading is None or self.reading.value is None

    def says(self) -> str:
        return "nothing" if self.reading is None else str(self.reading)

    def in_words(self) -> str:
        """How it is, as far as anybody knows."""
        if self.spec.readback or self.expected is None:
            return f"{self.name} is " + ("UNKNOWN" if self.silent else self.with_unit(self.reading.value))
        return f"{self.name} was set to {self.with_unit(self.expected)}"

    def may_be_anything(self, by: Session, at: float) -> None:
        """A person has typed something for the board, and nobody knows what that does. If it was safe, it need not be told so
        again, should it say that it still is."""
        self.told_safe = self.told_safe and not (self.held or self.owed)
        self.held, self.owed, self.accepted, self.expected = True, False, False, None
        self.by, self.told, self.typed, self.is_new, self.new_changes = by, False, True, self.spec.readback, 0
        self.forget_reading()
        self.away_since, self.moves_until = at if self.spec.readback else None, at + self.spec.settle_ms / 1000
        self.returned.clear()

    @property
    def is_safe_by_hand(self) -> bool:
        """What was typed has made it safe, or it was not told so: that is what it says, twice in a row."""
        return self.typed and self.held and self.safe_streak >= 2 and self.spec.same(self.expected, self.spec.safe)

    def is_so_then(self) -> None:
        """What it said last counts as what was asked for, and not what it said before: a line that it printed before it had
        moved may be read after it should have."""
        if self.reading is not None:
            self.expected, self.differs = self.reading.value, 0
            self.safe_streak = 1 if self.spec.same(self.expected, self.spec.safe) else -1

    def heard(self, reading: Reading) -> None:
        value, self.reading, self.unread_since, self.away_since = reading.value, reading, None, None
        if reading.at is not None and reading.at < self.moves_until:
            return
        if value is None:
            self.safe_streak = 0
        elif self.spec.same(value, self.spec.safe):
            self.safe_streak = max(self.safe_streak, 0) + 1
        else:
            self.safe_streak = min(self.safe_streak, 0) - 1
        if self.is_new and not self.owed and value is not None and self.expected is not None:
            self.is_new = not self.spec.same(value, self.expected)
            if self.is_new:
                self.new_changes += 1
                if self.new_changes < _NEW_CHANGES_AT_MOST:
                    self.is_so_then()
                    return
                self.is_new = False
        if self.expected is None and self.held:
            self.expected = value
        fits = self.spec.same(value, self.expected) if self.expected is not None else value is not None or not self.held
        self.differs = 0 if fits else self.differs + 1
        self.settle()

    def settle(self) -> None:
        """Once it has said twice that it is safe, and is to be, nobody has to answer for it any more. But not only because
        it says so: on a serial cable, that may be the late answer about another channel. The one to a command is not."""
        done = self.told_safe and (self.safe_streak >= 2 if self.spec.readback else self.accepted)
        if done and (self.owed or self.spec.same(self.expected, self.spec.safe)):
            self.held = self.owed = self.by_hand = self.is_new = False
            self.new_changes = 0
            self.expected, self.differs, self.trouble = self.spec.safe, 0, ""       # (it may have got there by itself)

    def forget_reading(self) -> None:
        """What was read before no longer says how it is now."""
        self.reading, self.safe_streak, self.differs, self.unread_since, self.away_since = None, 0, 0, None, None

    def wait_to_send(self, now: float) -> float:
        """Seconds until its safe value may be sent by itself: an output that was safe, and does not stay so, is not fought
        without end. (One that has never got there is another matter. A program that sets it, and a new connection, start
        the count anew.)"""
        return 0.0 if len(self.returned) < RETURNS_AT_MOST else max(0.0, self.returned[0] + RETURNS_WITHIN_S - now)

    def sure(self, module: Module) -> bool:
        """The board has said that it is as it was set, and nothing speaks against it since."""
        return not (self.owed and not self.waits or self.differs or module.misses or self.unread_since is not None
                    or self.away_since is not None)

    def does_not_stay(self, sent_again: str = "") -> None:
        self.trouble = f"does not stay at {self.safe}: it reads {self.says()}"
        if sent_again:
            self.owed = True
            self.trouble += f", and that is sent again at {sent_again}"

    def result(self, why: str) -> SafeStateResult:
        """What became of making it safe. `why`: the reason if it was not tried to the end."""
        if self.owed:
            if why:
                self.trouble = f"is not confirmed at {self.safe}: {why}"
            return SafeStateResult(self.name, "failed", self.trouble or f"is not confirmed at {self.safe}")
        if self.spec.readback:
            reads = self.safe if self.silent else shown(self.reading.value)
            return SafeStateResult(self.name, "confirmed",
                                   f"reads {reads}" + (f", safe is {self.safe}" if reads != self.safe else ""))
        return SafeStateResult(self.name, "unconfirmed", f"set to {self.safe}; it cannot report itself, please check")

    def view(self, reading: Reading) -> OutputView:
        """`reading`: its last one, if that still counts."""
        spec = self.spec
        if not spec.readback:
            state = "unknown" if self.expected is None or self.owed and not self.accepted else "sent"
        elif reading.value is None:
            state = "unknown"
        elif self.held or not spec.same(reading.value, spec.safe):
            state = "away"
        else:
            state = "safe" if self.safe_streak >= 2 else "unknown"
        by = self.by if self.held else None
        return OutputView(self.name, state, reading.value, self.expected, spec.safe, spec.unit, spec.when,
                          by.name if by else None, by.pid if by else 0, self.held)
