"""What the parts of an I/O board pass to each other, and to programs."""
from __future__ import annotations

from dataclasses import dataclass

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
