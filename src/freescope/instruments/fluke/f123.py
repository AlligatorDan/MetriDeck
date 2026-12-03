"""The Fluke 123 ScopeMeter: what Plans 1-4 call, with the 123's numbers in `PROFILE_123`.

The behaviour is `scopemeter.FlukeScopeMeter`, which reads every model-specific number and framing rule from
the profile, so this class only says which model it is and which link opens a port to it. `READING_FIELDS`,
`MeterStatus`, `SetupBlock`, `SetupNode` and `TrendRecord` stay importable from here, as Plans 1-4 left them.
"""
from __future__ import annotations

from .codec import SetupNode
from .link import SerialLink
from .profiles import PROFILE_123
from .scopemeter import FlukeScopeMeter, MeterStatus, SetupBlock, TrendRecord

__all__ = ["Fluke123", "MeterStatus", "READING_FIELDS", "SetupBlock", "SetupNode", "TrendRecord"]

READING_FIELDS: dict[str, int] = PROFILE_123.reading_fields        # Plan 1's name for the profile's table


class Fluke123(FlukeScopeMeter):
    """A Fluke 123 at the end of an open link. Not thread safe."""

    PROFILE = PROFILE_123
    READING_FIELDS = PROFILE_123.reading_fields

    @classmethod
    def serial_link(cls, port: str) -> SerialLink:
        """The serial link to a 123 on `port`, not yet opened. It names this module's own `SerialLink`, which
        is where a test of the 123 puts a simulated meter; `SerialLink`'s default profile is the 123's."""
        return SerialLink(port)
