"""A `FlukeLink` to a meter the FreeScope service owns, over the service's request/reply socket.

Each call that must not be split (an exchange, programming a setup, a reset or default setup with its settle
and resync) is one service operation, so a program that dies leaves nothing half-done. Each request has a
budget: the time the service may take from the moment it starts the operation. Waiting for another program to
let go of the meter is not counted.
"""
from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable
from typing import Literal

from ...errors import DsoError, ScopeBusy
from ...service import launch
from ...service.client import RemoteTransport
from ...service.endpoint import Endpoint
from ...service.protocol import FLUKE_COMMAND, check_cancel
from ..registry import HANTEK, normalize_port
from .link import _REPLY_DEADLINE_S, _SCREEN_DEADLINE_S, FlukeLink, Reply

# The link sends a command up to four times (the first, then a resend after each of three refusals or
# silences), and each try may last the whole reply deadline. The margin covers the pauses and ESC drains
# between the tries, and opening the port.
EXCHANGE_ATTEMPTS = 4
EXCHANGE_MARGIN_S = 20.0
IDENTITY_BUDGET_S = 40.0            # it may have to open the port
PROGRAM_SETUP_BUDGET_S = 40.0
SETTLE_COMMAND_BUDGET_S = 40.0
RESYNC_BUDGET_S = 40.0
POWER_OFF_BUDGET_S = 40.0

_OLD_SERVICE = ("the running FreeScope service is older than this FreeScope; restart it "
                "(freescope-service --stop)")


def exchange_budget_s(reply: Reply, timeout_s: float | None = None) -> float:
    """The budget of one exchange: 60 s for most replies, 260 s for a screen (`timeout_s`: the reply
    deadline asked for, if not the link's own)."""
    if timeout_s is None:
        timeout_s = _SCREEN_DEADLINE_S if reply is Reply.SCREEN else _REPLY_DEADLINE_S
    return EXCHANGE_ATTEMPTS * timeout_s + EXCHANGE_MARGIN_S


class ServiceFlukeLink(FlukeLink):
    """One connection to one meter of the service. `model` is the model the service has configured.

    A request that is interrupted, or runs out of its budget, drops the connection: the service finishes the
    transaction by itself, and this link is of no further use."""

    def __init__(self, transport: RemoteTransport, model: str):
        self.transport = transport
        self.model = model
        self._identity: str | None = None

    @classmethod
    def connect(cls, ep: Endpoint, instrument: str, *, name: str, kind: str = "client", share: bool = False,
                wait_s: float | None = None, on_wait: Callable[[dict | None], None] | None = None,
                expect_port: str | None = None, cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None) -> ServiceFlukeLink:
        """A connection to the meter `instrument`. Nothing is sent to the meter. A `client` that does not
        `share` queues for it and holds it until `close()`; the others take no lock here. With `expect_port`
        the service refuses the connection, before any lock, unless it has the meter on that port. `cancel` and
        `on_socket` are as for `RemoteTransport.connect`."""
        if instrument == HANTEK.id:                 # its hello would queue for the scope
            raise DsoError(f"{instrument!r} is the oscilloscope, not a Fluke meter")
        # Asked first, without becoming a client: an older service would take a meter's hello for the
        # scope's, and hand this program the scope's lock.
        status = launch.fetch_status(ep, protocol=2, cancel=cancel, on_socket=on_socket)
        if status is None:
            raise DsoError("lost connection to the scope service: it did not answer")
        if status.get("protocol", 1) < 2:
            raise DsoError(_OLD_SERVICE)
        transport = RemoteTransport.connect(
            ep, name=name, kind=kind, share=share, wait_s=wait_s, on_wait=on_wait, instrument=instrument,
            protocol=2, serial_port=expect_port, cancel=cancel, on_socket=on_socket)
        return cls(transport, transport.model)

    @property
    def identity(self) -> str:
        """The meter's ID, asked for when first wanted (under the caller's hold, if there is one)."""
        if self._identity is None:
            reply, _ = self.transport._request({"op": "fluke_identity"}, deadline_s=IDENTITY_BUDGET_S)
            self._identity = reply["identity"]
        return self._identity

    def exchange(self, command: str | bytes, reply: Reply, *, timeout_s: float | None = None,
                 retry_rejected: bool = False) -> bytes:
        """As `SerialLink.exchange`, for a text command. Raw bytes reach a meter only as a setup block."""
        if not isinstance(command, str) or not FLUKE_COMMAND.fullmatch(command):
            raise ValueError(f"not one Fluke command as text: {command!r}")
        request = {"op": "fluke_exchange", "command": command, "reply": reply.name, "timeout_s": timeout_s,
                   "retry_rejected": retry_rejected}
        return self.transport._request(request, deadline_s=exchange_budget_s(reply, timeout_s))[1]

    def program_setup(self, raw: bytes) -> None:
        self.transport._request({"op": "fluke_program_setup"}, bytes(raw), deadline_s=PROGRAM_SETUP_BUDGET_S)

    def settle_command(self, command: Literal["RI", "DS"]) -> None:
        self.transport._request({"op": "fluke_settle_command", "command": command},
                                deadline_s=SETTLE_COMMAND_BUDGET_S)

    def resync(self) -> None:
        self.transport._request({"op": "fluke_resync"}, deadline_s=RESYNC_BUDGET_S)

    def power_off(self) -> None:
        """GD. The service then closes the port."""
        self.transport._request({"op": "fluke_power_off"}, deadline_s=POWER_OFF_BUDGET_S)

    def hold(self, wait_s: float | None = None) -> contextlib.AbstractContextManager[None]:
        return self.transport.hold(wait_s=wait_s)

    def close(self) -> None:
        self.transport.close()


def refuse_port_held_by_service(port: str, *, cancel: threading.Event | None = None,
                                on_socket: Callable[[socket.socket], None] | None = None) -> None:
    """`ScopeBusy` if a running service has the serial port `port` open. No service is started."""
    watched = {} if cancel is None and on_socket is None else {"cancel": cancel, "on_socket": on_socket}
    ep = launch.find_service(**watched)
    status = None if ep is None else launch.fetch_status(ep, protocol=2, **watched)
    check_cancel(cancel)
    wanted = normalize_port(port)
    for ident, entry in (status or {}).get("instruments", {}).items():
        if entry.get("state") == "open" and normalize_port(entry["port"]) == wanted:
            holder = entry.get("holder")
            used = "" if holder is None else f", held by {holder['name']} (PID {holder['pid']})"
            raise ScopeBusy(f"{wanted} is open in the FreeScope service (instrument {ident}{used}); connect "
                            "through the service, or wait until it closes the port", holder=holder)
