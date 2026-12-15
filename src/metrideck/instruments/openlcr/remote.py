"""An `OpenLcrLink` backed by a MetriDeck `RemoteTransport` to the scope service."""
from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable

from ...errors import DsoError, ProtocolError, ScopeBusy, ServiceGone
from ...service import launch
from ...service.client import RemoteTransport
from ...service.endpoint import Endpoint
from ...service.protocol import check_cancel
from ..registry import HANTEK, normalize_port
from .protocol import LcrIdentity, parse_idn, raise_if_err_reply

_IDENTITY_BUDGET_S = 15.0
_DEFAULT_OP_BUDGET_S = 15.0
_OLD_SERVICE = (
    "the running MetriDeck service is older than this MetriDeck; restart it "
    "(metrideck service --stop)"
)


class RemoteOpenLcrLink:
    """Client link to an OpenLCR meter managed by the MetriDeck service."""

    def __init__(self, transport: RemoteTransport, model: str | None = None):
        self.transport = transport
        self.model = model
        self._identity: LcrIdentity | None = None

    @classmethod
    def connect(
        cls,
        ep: Endpoint,
        instrument: str,
        *,
        name: str,
        kind: str = "client",
        share: bool = False,
        wait_s: float | None = None,
        on_wait: Callable[[dict | None], None] | None = None,
        expect_port: str | None = None,
        cancel: threading.Event | None = None,
        on_socket: Callable[[socket.socket], None] | None = None,
    ) -> RemoteOpenLcrLink:
        """Connect to `instrument` via `RemoteTransport` (protocol >= 2)."""
        if instrument == HANTEK.id:
            raise DsoError(f"{instrument!r} is the oscilloscope, not an OpenLCR meter")
        status = launch.fetch_status(ep, protocol=2, cancel=cancel, on_socket=on_socket)
        if status is None:
            raise ServiceGone("lost connection to the scope service: it did not answer")
        if status.get("protocol", 1) < 2:
            raise DsoError(_OLD_SERVICE)
        transport = RemoteTransport.connect(
            ep,
            name=name,
            kind=kind,
            share=share,
            wait_s=wait_s,
            on_wait=on_wait,
            instrument=instrument,
            protocol=2,
            serial_port=expect_port,
            cancel=cancel,
            on_socket=on_socket,
        )
        return cls(transport, transport.model)

    @property
    def identity(self) -> LcrIdentity:
        if self._identity is None:
            reply, _ = self.transport._request(
                {"op": "lcr_identity"},
                deadline_s=_IDENTITY_BUDGET_S,
            )
            ident = reply["identity"]
            if isinstance(ident, dict):
                self._identity = LcrIdentity.from_dict(ident)
            else:
                self._identity = parse_idn(str(ident))
        return self._identity

    def query(self, cmd: str, timeout_s: float | None = None) -> str:
        request: dict[str, object] = {"op": "lcr_query", "cmd": cmd}
        if timeout_s is not None:
            request["timeout_s"] = float(timeout_s)
        budget = (float(timeout_s) + 5.0) if timeout_s is not None else _DEFAULT_OP_BUDGET_S
        reply, _ = self.transport._request(request, deadline_s=budget)
        return str(reply["reply"])

    def write(self, cmd: str) -> None:
        self.transport._request(
            {"op": "lcr_write", "cmd": cmd},
            deadline_s=_DEFAULT_OP_BUDGET_S,
        )

    def read_screen_bmp(self, timeout_s: float = 10.0) -> bytes:
        _, data = self.transport._request(
            {"op": "lcr_screen", "timeout_s": float(timeout_s)},
            deadline_s=float(timeout_s) + 10.0,
        )
        return data

    def read_framed_block(
        self,
        cmd: str,
        begin_marker: str,
        end_marker: str,
        timeout_s: float = 10.0,
    ) -> list[str]:
        reply, _ = self.transport._request(
            {
                "op": "lcr_query",
                "cmd": cmd,
                "begin_marker": begin_marker,
                "end_marker": end_marker,
                "timeout_s": float(timeout_s),
            },
            deadline_s=float(timeout_s) + 5.0,
        )
        if "lines" in reply:
            return [str(line) for line in reply["lines"]]
        raw = str(reply.get("reply", ""))
        lines = raw.splitlines()
        if not lines:
            return []
        raise_if_err_reply(lines[0])
        if lines[0].strip() == begin_marker:
            if lines[-1].strip() != end_marker:
                raise ProtocolError(f"missing end marker {end_marker!r} in {cmd!r} response")
            return lines[1:-1]
        return lines

    def hold(self, wait_s: float | None = None) -> contextlib.AbstractContextManager[None]:
        return self.transport.hold(wait_s=wait_s)

    @property
    def service_lost(self) -> str | None:
        return self.transport.lost

    @property
    def service_taken_over(self) -> str | None:
        return getattr(self.transport, "taken_over", None)

    def ask_release(self) -> bool:
        return self.transport.ask_release()

    def override(self) -> dict | None:
        return self.transport.override()

    def release(self) -> None:
        self.transport.release()

    def abort(self) -> None:
        self.transport.abort()

    def close(self) -> None:
        self.transport.close()


def refuse_port_held_by_service(
    port: str,
    *,
    cancel: threading.Event | None = None,
    on_socket: Callable[[socket.socket], None] | None = None,
) -> None:
    """Raise `ScopeBusy` if a running service already holds `port` open."""
    watched = {} if cancel is None and on_socket is None else {"cancel": cancel, "on_socket": on_socket}
    ep = launch.find_service(**watched)
    status = None if ep is None else launch.fetch_status(ep, protocol=2, **watched)
    check_cancel(cancel)
    wanted = normalize_port(port)
    for ident, entry in (status or {}).get("instruments", {}).items():
        if entry.get("state") == "open" and normalize_port(entry["port"]) == wanted:
            holder = entry.get("holder")
            used = "" if holder is None else f", held by {holder['name']} (PID {holder['pid']})"
            raise ScopeBusy(
                f"{wanted} is open in the MetriDeck service (instrument {ident}{used}); connect "
                "through the service, or wait until it closes the port",
                holder=holder,
            )
