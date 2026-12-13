"""A `FlukeLink` to a meter the MetriDeck service owns, over the service's request/reply socket.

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

from ...errors import DsoError, ScopeBusy, ServiceGone
from ...service import launch
from ...service.client import RemoteTransport
from ...service.endpoint import Endpoint
from ...service.protocol import FLUKE_COMMAND, check_cancel
from ..registry import HANTEK, normalize_port
from .link import FlukeLink, Reply, worst_case_s
from .profiles import profile_for

# Each budget is the link's own worst case for what the service does for that request (`worst_case_s` has the
# arithmetic). `attempts`: the commands that may each last their reply deadline and then drain. `sessions`: the
# open before the op, then each resync or restore of 1200 baud, the close of a link that lost the meter's speed
# included, which is over before the reply is sent.
IDENTITY_BUDGET_S = worst_case_s(Reply.LINE, attempts=0, sessions=2)         # open; if it fails, its close
# PS, then the block (its write and its acknowledge each have 10 s, and a drain follows a failure)
PROGRAM_SETUP_BUDGET_S = worst_case_s(Reply.ACK, attempts=3, sessions=3)     # open, resync, close
SETTLE_COMMAND_BUDGET_S = worst_case_s(Reply.ACK, attempts=1, sessions=3)    # RI or DS; open, resync, close
RESYNC_BUDGET_S = worst_case_s(Reply.ACK, attempts=0, sessions=3)            # open, resync, close
POWER_OFF_BUDGET_S = worst_case_s(Reply.ACK, attempts=1, sessions=3)         # GD; open, 1200 baud, close

_OLD_SERVICE = ("the running MetriDeck service is older than this MetriDeck; restart it "
                "(metrideck service --stop)")


def exchange_budget_s(reply: Reply, timeout_s: float | None = None) -> float:
    """The budget of one exchange, every try of it and the open before it: about 8 minutes for most replies and
    11 for a screen (`timeout_s`: the reply deadline asked for, if not the link's own)."""
    return worst_case_s(reply, timeout_s)


class ServiceFlukeLink(FlukeLink):
    """One connection to one meter of the service. `model` is the model the service has configured, from the
    hello reply, and `profile` the profile of that model in `profiles.PROFILES` (None when this MetriDeck has
    no profile for it): the meter layer drives the meter from that profile, so nothing is asked of the meter to
    find out which model it is.

    A request that is interrupted, or runs out of its budget, drops the connection: the service finishes the
    transaction by itself, and this link is of no further use."""

    def __init__(self, transport: RemoteTransport, model: str):
        self.transport = transport
        self.model = model
        self.profile = profile_for(model)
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
            raise ServiceGone("lost connection to the scope service: it did not answer")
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
                 retry_rejected: bool = False, single_resend: bool = False) -> bytes:
        """As `SerialLink.exchange`, for a text command. Raw bytes reach a meter only as a setup block."""
        if not isinstance(command, str) or not FLUKE_COMMAND.fullmatch(command):
            raise ValueError(f"not one Fluke command as text: {command!r}")
        request = {"op": "fluke_exchange", "command": command, "reply": reply.name, "timeout_s": timeout_s,
                   "retry_rejected": retry_rejected}
        if single_resend:
            # Only to a service that says it has it: an older one would ignore the flag and send the command once.
            # Then the download is sent as it was before the flag, with no resend, rather than looking resent.
            if "single_resend" in getattr(self.transport, "features", ()):
                request["single_resend"] = True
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

    @property
    def service_lost(self) -> str | None:
        """Why this connection to the service stopped working, or None while it works: a request that ran
        out of its budget drops the connection, and this link is of no further use either way.

        Named for what it is, and not `lost`: a `SerialLink` says `lost` about its baud rate - a meter whose
        speed the host can no longer confirm - which is a thing to fix by opening the meter again, not a
        connection a log must stop working over."""
        return self.transport.lost

    @property
    def service_taken_over(self) -> str | None:
        """Why this connection to the service was taken over by another client, or None: the client latches
        that, so this link is of no further use either."""
        return getattr(self.transport, "taken_over", None)

    def ask_release(self) -> bool:
        """Ask the meter's holder to let go. True when it listens for release requests."""
        return self.transport.ask_release()

    def override(self) -> dict | None:
        """Pre-empt the holder (MetriDeck only) and take the meter; `close()` or `release()` lets go again.

        It needs no access to the meter and does not queue for it, so it works while another program holds it.
        """
        return self.transport.override()

    def release(self) -> None:
        """Let go of the meter taken by `override()` (a no-op otherwise)."""
        self.transport.release()

    def abort(self) -> None:
        """Cut the connection from another thread, while a request is outstanding: the service finishes the
        transaction by itself and this does not wait for the meter."""
        self.transport.abort()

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
            raise ScopeBusy(f"{wanted} is open in the MetriDeck service (instrument {ident}{used}); connect "
                            "through the service, or wait until it closes the port", holder=holder)
