"""The Fluke 123 ScopeMeter: what Plans 1-4 call, with the 123's numbers in `PROFILE_123`.

The behaviour is `scopemeter.FlukeScopeMeter`, which reads every model-specific number and framing rule from
the profile, so this class only says which model it is: which profile it drives by default, what `connect` looks
for in the instrument list when it is not told, and which link opens a port to it. `READING_FIELDS`,
`MeterStatus`, `SetupBlock`, `SetupNode` and `TrendRecord` stay importable from here, as Plans 1-4 left them.
"""
from __future__ import annotations

import socket
import threading
from collections.abc import Callable

from .codec import SetupNode
from .link import SerialLink
from .profiles import PROFILE_123
from .scopemeter import FlukeScopeMeter, MeterStatus, SetupBlock, TrendRecord

__all__ = ["Fluke123", "MeterStatus", "READING_FIELDS", "SetupBlock", "SetupNode", "TrendRecord"]

READING_FIELDS: dict[str, int] = PROFILE_123.reading_fields        # Plan 1's name for the profile's table


class Fluke123(FlukeScopeMeter):
    """A Fluke 123 at the end of an open link. Not thread safe."""

    PROFILE = PROFILE_123
    MODEL = PROFILE_123.display_name
    READING_FIELDS = PROFILE_123.reading_fields

    @classmethod
    def connect(cls, instrument: str = "fluke123", *, direct: bool = False, port: str | None = None,
                fake: bool = False, fake_mode: str = "scope", name: str | None = None, kind: str = "client",
                share: bool = False, wait_s: float | None = None,
                on_wait: Callable[[dict | None], None] | None = None,
                expect_port: str | None = None, cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None) -> Fluke123:
        """As `FlukeScopeMeter.connect`, with the 123's own id in the instrument list as the default
        `instrument`: that is the contract Plans 1-4 call, and each model's class gives its own."""
        return super().connect(instrument, direct=direct, port=port, fake=fake, fake_mode=fake_mode,
                               name=name, kind=kind, share=share, wait_s=wait_s, on_wait=on_wait,
                               expect_port=expect_port, cancel=cancel, on_socket=on_socket)

    @classmethod
    def serial_link(cls, port: str) -> SerialLink:
        """The serial link to a 123 on `port`, not yet opened. It names this module's own `SerialLink`, which
        is where a test of the 123 puts a simulated meter; `SerialLink`'s default profile is the 123's."""
        return SerialLink(port)
