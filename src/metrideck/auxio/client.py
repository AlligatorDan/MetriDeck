"""An I/O board as a program sees it: every call is a request to its controller in the service.

There is no way around the service: a board is never opened directly from here."""
from __future__ import annotations

import contextlib
import json
import logging
import socket
import threading
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ..drivers.protocols import SafeStateResult
from ..errors import DsoError, ScopeTimeout, ServiceGone
from ..outputs.client import OneEnd
from ..outputs.wire import results_from
from ..service.client import RemoteTransport
from ..service.endpoint import Endpoint
from ..service.protocol import check_cancel
from .address import Table
from .contact import steady
from .profile import io_profile_from_text
from .types import ErrorEntry, IoStop, IoView, Reading, SetResult, Watched
from .wire import (CAPABILITY, IO_VERSION, errors_from, readings_from, set_from, stop_from, view_from,
                   watched_from)

log = logging.getLogger(__name__)

_WAIT_S = 30.0              # for each request, and longer for a slow board. Then the connection is given up, and the
                            # service makes the board safe


class IoClient:
    def __init__(self, remote: RemoteTransport, instrument_id: str, hello: dict[str, Any]) -> None:
        """`hello`: how it was connected; a Safe State is sent on a connection of its own, made the same way. `profile` is
        the description that is in force in the service: the file may say something else by now."""
        self._remote, self.instrument_id, self._hello = remote, instrument_id, hello
        self.first_view = view_from(remote.hello_reply["view"])
        head, text = _request(remote, "io_describe", _WAIT_S, {})
        self.profile = io_profile_from_text(text.decode("utf-8"), source=head["source"]).with_options(head["options"])
        prints = any(x.send is None for x in self.profile.reads)
        # (before its first change everything is made safe, in two attempts, and each waits for the slowest output)
        self._wait_s = _WAIT_S + 4 * (self.profile.takes_its_time_s + (self.profile.settings.stale_s if prints else 0.0))
        self._end = OneEnd(instrument_id)
        self._decided_at: float | None = None

    @property
    def session(self) -> str:
        """With the board's controller. Another one once somebody has stopped this program and allowed it again."""
        return self._remote.hello_reply["session"]

    @classmethod
    def connect(cls, endpoint: Endpoint, instrument_id: str, *, name: str = "MetriDeck", kind: str = "client",
                keep_outputs_on: bool = False, expect: dict[str, str | None] | None = None,
                only_looks: bool = False, cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None) -> IoClient:
        """`keep_outputs_on`: the outputs stay as they are even if this program ends badly. `only_looks`: it changes nothing,
        but may make the board safe; then a mistake in the description file is no error. `expect`: the `model` and
        `endpoint` this program takes the instrument for. `cancel`, `on_socket`: to give it up, see `RemoteTransport.connect`."""
        hello = {"ep": endpoint, "name": name, "kind": kind, "instrument": instrument_id, "expect": expect}
        remote = _open(hello, keep_outputs_on=keep_outputs_on, only_looks=only_looks, cancel=cancel, on_socket=on_socket)
        try:
            return cls(remote, instrument_id, hello)
        except DsoError:
            check_cancel(cancel)                                # (closed while it was asked for the board's description)
            raise

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the service stopped working, or None while it is there."""
        return self._remote.lost

    def _ask(self, op: str, *, more_s: float = 0.0, **fields: Any) -> dict:
        return _request(self._remote, op, self._wait_s + more_s, fields)[0]

    # ---- reading ----------------------------------------------------------------------------------------------
    def view(self) -> IoView:
        """What the service knows right now, without asking the board."""
        return view_from(self._ask("io_view")["view"])

    def refresh(self) -> IoView:
        """Asks the board for everything first."""
        return view_from(self._ask("io_refresh")["view"])

    def read(self, channel: str) -> Reading:
        return readings_from({channel: self._ask("io_read", channel=channel)["reading"]})[channel]

    def errors(self) -> list[ErrorEntry]:
        """The last 100, the newest last."""
        return errors_from(json.loads(_request(self._remote, "io_errors", self._wait_s, {})[1]))

    def watch(self, after: int) -> Watched:
        """What the service knows right now, and what it and the board have said since the message with this number (0: as
        far back as it goes). The board is not asked, and not waited for."""
        head, messages = _request(self._remote, "io_watch", self._wait_s, {"after": int(after)})
        return watched_from(head, json.loads(messages))

    # ---- changing ---------------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def decided(self, at: float) -> Iterator[None]:
        """What is changed in here was decided then (`steady`): not if there has been a Safe State since, or a change of
        control. Otherwise each change is decided when it is asked for."""
        before, self._decided_at = self._decided_at, at
        try:
            yield
        finally:
            self._decided_at = before

    def _when_decided(self) -> float:
        return steady() if self._decided_at is None else self._decided_at

    def set(self, output: str, value: object) -> SetResult:
        result = set_from(self._ask("io_set", output=output, value=_plain(value),
                                    decided_at=self._when_decided())["result"])
        self._is_told(result.serial, f"{output} was set")
        return result

    def _is_told(self, serial: int, what: str) -> None:
        try:
            self._ask("io_told", serial=serial)
        except (ServiceGone, ScopeTimeout) as exc:
            # The program must not hear that this failed: it did not. That the connection is gone, its next call says.
            self._remote.abort()
            log.warning("%s: %s, and then the connection to the service was lost (%s): everything is made safe",
                        self.instrument_id, what, exc)

    def type_line(self, text: str) -> list[str]:
        """What a person has typed for the board, and every line that has come within its `reply_timeout_ms`. Only for the
        MetriDeck window: what such a line does is not in the board's file."""
        head, said = _request(self._remote, "io_line", self._wait_s, {"text": text, "decided_at": self._when_decided()})
        self._is_told(head["serial"], "a line was typed")
        return json.loads(said)

    def registers(self, device: int, table: Table, address: int, count: int) -> list[int]:
        """What stands in a Modbus module at these addresses, also in one that the board's file does not know."""
        return json.loads(_request(self._remote, "io_registers", self._wait_s, {
            "device": device, "table": table, "address": address, "count": count})[1])

    def write_register(self, device: int, table: Table, address: int, words: list[int]) -> None:
        """One coil, or one value in one register or two. Only for the MetriDeck window, as `type_line`."""
        head = self._ask("io_write_register", device=device, table=table, address=address, words=words,
                         decided_at=self._when_decided())
        self._is_told(head["serial"], "a register was written")

    def run(self, action: str, params: Mapping[str, object]) -> dict[str, str]:
        return self._ask("io_run", action=action, params={name: _plain(value) for name, value in params.items()},
                         decided_at=self._when_decided())["values"]

    def check_timer(self, seconds: float) -> dict[str, Reading]:
        """Silence for so long, and then what every channel reads. Everything is made safe afterwards."""
        more_s = seconds if isinstance(seconds, (int, float)) and 0 < seconds < 1e6 else 0.0
        return readings_from(self._ask("io_check_timer", seconds=seconds, more_s=more_s,
                                       decided_at=self._when_decided())["readings"])

    # ---- making safe ------------------------------------------------------------------------------------------
    def all_safe(self, *, unless_another: bool = False) -> list[SafeStateResult]:
        """If another program is in control, that is a Safe State, or `unless_another`: nothing at all."""
        return list(results_from(self._ask("io_all_safe", unless_another=unless_another)["results"]))

    def safe_state(self) -> IoStop:
        """Everything safe, and locked until `rearm`. It does not wait for anything else this program is doing: it goes on
        a connection of its own, or on this one if there is none to be had."""
        outputs = [o.channel for o in self.first_view.outputs]
        try:
            remote = _open(self._hello, urgent=True)
        except DsoError as exc:
            log.info("%s: Safe State on the connection in use, as there is no other: %s", self.instrument_id, exc)
            return stop_from(self._ask("io_safe_state").get("result"), outputs)
        try:
            return stop_from(_request(remote, "io_safe_state", self._wait_s, {})[0].get("result"), outputs)
        finally:
            remote.close(total_s=1.0)

    def rearm(self, revision: int) -> None:
        self._ask("io_rearm", revision=int(revision))

    # ---- the end ----------------------------------------------------------------------------------------------
    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        """Says what was made safe because of that: nothing, if the program ended well (`clean`) and knows of everything it
        has set. It ends once; whoever closes again gets the same answer."""
        def end() -> list[SafeStateResult]:
            try:
                return list(results_from(self._ask("io_end", clean=bool(clean))["results"]))
            finally:
                self._remote.close(total_s=1.0)
        return self._end.once(end)

    def let_go(self) -> None:
        """Ends like `close`, and the port is free at once. Refused, and nothing ends, while an output is not at its safe
        value or another program uses the board."""
        self._ask("io_let_go")
        self._end.dropped()
        self._remote.close(total_s=1.0)

    def abort(self) -> None:
        """As if the program had crashed: the service makes the board safe."""
        self._end.dropped()
        self._remote.abort()

    def __enter__(self) -> IoClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None and self._end.asked:
            return
        for r in self.close(clean=exc_type is None):
            if r.outcome == "failed":
                log.warning("%s: %s %s", self.instrument_id, r.channel, r.detail)


def _open(hello: dict[str, Any], *, urgent: bool = False, keep_outputs_on: bool = False, only_looks: bool = False,
          **give_up: Any) -> RemoteTransport:
    remote = RemoteTransport.connect(hello["ep"], name=hello["name"], kind=hello["kind"], share=True, protocol=2,
                                     instrument=hello["instrument"], expect=hello["expect"],
                                     keep_outputs_on=keep_outputs_on, extra={"aux_io": IO_VERSION, "io_urgent": urgent,
                                                                             "io_looks": only_looks},
                                     hello_deadline_s=_WAIT_S, **give_up)
    if CAPABILITY not in remote.features:
        remote.close(total_s=1.0)
        raise DsoError(f"the running MetriDeck service does not offer {CAPABILITY}: it is older than this program. Stop it "
                       "(metrideck service --stop) and try again.")
    return remote


def _plain(value: object) -> object:
    """Numbers of every kind (`Decimal`, those of numpy) can be sent."""
    if isinstance(value, (str, int, float)):
        return value
    try:
        return float(value)                                     # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"{value!r} is neither a number nor a word") from None


def _request(remote: RemoteTransport, op: str, wait_s: float, fields: dict[str, Any]) -> tuple[dict, bytes]:
    try:
        return remote._request({"op": op, **fields}, waits=True, total_s=wait_s)
    except DsoError as exc:
        if getattr(exc, "value_error", False):
            raise ValueError(str(exc)) from None
        raise
