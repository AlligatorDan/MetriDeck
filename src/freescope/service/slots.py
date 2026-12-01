"""One configured Fluke meter in the service: its own lock, I/O mutex and serial link.

Lock order, never taken the other way round: `ScopeService._state` -> `InstrumentSlot.state_lock` ->
`ScopeService._pub_lock`. `io` guards the link and is never held while taking any of those three, so a
screen transfer of 20 s blocks neither `status` nor discovery nor events: what is learnt about the link under
`io` goes into the `state_lock` fields after `io` has been released.

`_in_use` is held for the whole of an op (the check of the lock, opening the port, the transaction) and while
the link is closed. A hand-over of the lock waits for it, so no override or drop interrupts an op, and the
state changes are made one at a time. It is not an I/O mutex: the state is published while it is held.
Nothing that holds one of the three locks above may wait for it.
"""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Literal, TypeVar

from ..errors import DsoError
from ..instruments.fluke.link import FlukeLink
from ..instruments.registry import InstrumentConfig
from .broker import Broker, ClientInfo

log = logging.getLogger("freescope.service")

FLUKE_IDLE_CLOSE_S = 30.0      # with no holder and no waiter for this long, the port is closed (at 1200 baud)

T = TypeVar("T")
State = Literal["closed", "open", "error"]


class InstrumentSlot:
    """`run` is the slot's equivalent of the service's `_usb_op`. A connection passed to it has `client`
    (its `ClientInfo`) and `implicit` (it holds a lock for the length of one op)."""

    def __init__(self, config: InstrumentConfig, open_link: Callable[[InstrumentConfig], FlukeLink],
                 changed: Callable[[], None], *, acquire: Callable[..., None] | None = None,
                 ended: Callable[[ClientInfo], None] | None = None):
        """`acquire(conn)` queues a connection for the lock (the service's also notices its socket closing);
        `ended(client)` is told when a client's lock ends."""
        self.config = config
        self._open_link = open_link
        self._changed = changed
        self._acquire = acquire or (lambda conn: self.broker.acquire(conn.client, conn.wait_s))
        self._ended = ended
        self.broker = Broker(self._cleanup, self._broker_changed)
        self.io = threading.RLock()             # all meter I/O, and `_link`
        self.state_lock = threading.Lock()      # the fields below
        self.state: State = "closed"
        self.error: str | None = None
        self.identity: str | None = None
        self.retiring = False
        self.stopping = False                   # the service is stopping: no further op is admitted
        self.active_ops = 0                     # admitted and not finished (queued ones included)
        self._in_use = threading.Lock()         # see the module docstring
        self._link: FlukeLink | None = None     # changed with `_in_use` and `io` both held
        self._timer_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._closer = ClientInfo(id=0, name="FreeScope service (closing port)", pid=os.getpid(),
                                  kind="client")

    # ---- ops --------------------------------------------------------------------------------------

    def run(self, conn, fn: Callable[[FlukeLink], T], *, started: Callable[[], None] | None = None,
            powers_off: bool = False) -> T:
        """Run `fn(link)` for `conn`'s client, under its explicit lock or one taken for this op alone.

        `started()` is called once any queueing is over. `powers_off`: `fn` switches the meter off, so the
        link is closed once it has."""
        with self.state_lock:
            if self.stopping:
                raise DsoError("the FreeScope service is stopping")
            self.active_ops += 1
        try:
            c = conn.client
            self.broker.check(c)
            if self.broker.holder is not c:
                if c.lifetime:
                    raise DsoError("lost the instrument lock")
                self._acquire(conn)
                conn.implicit = True
            try:
                if started is not None:
                    started()
                with self._in_use:
                    with self.io:               # a drop or an override may have ended the lock meanwhile
                        self.broker.check(c)
                        if self.broker.holder is not c:
                            conn.implicit = False
                            raise DsoError("lost the instrument lock")
                    if self._link is None:
                        self._open(c)
                    return self._transaction(fn, powers_off)
            finally:
                if conn.implicit:
                    conn.implicit = False
                    self.broker.release(c)
        finally:
            with self.state_lock:
                self.active_ops -= 1
                stopping = self.stopping
            if stopping:
                self._changed()                 # the service tracks which ports it is still waiting for

    def _open(self, c: ClientInfo) -> None:
        """With `_in_use` held. The state says "open" before the first transaction, which may take 20 s."""
        failure: Exception | None = None
        with self.io:
            try:
                self._link = self._open_link(self.config)
                identity = self._link.identity
            except Exception as e:  # noqa: BLE001 - whatever it is, the slot shows it and the next op retries
                failure = e
        if failure is None:
            self._set_state("open", identity=identity)
            log.info("%s open (%s) for %s (PID %s)", self.config.port, self.config.id, c.name, c.pid)
            return
        self._set_state("error", str(failure))
        if isinstance(failure, DsoError):
            raise failure
        raise DsoError(f"could not open {self.config.port}: {failure}") from failure

    def _transaction(self, fn: Callable[[FlukeLink], T], powers_off: bool) -> T:
        """With `_in_use` held and the link open."""
        failure: OSError | None = None
        with self.io:
            try:
                result = fn(self._link)
            except OSError as e:                # the port itself failed (an unplugged adapter): open it anew
                failure = e
                self._close_link()
            else:
                if powers_off:
                    # Sends nothing: the meter was put back to 1200 baud before it was told to switch off.
                    self._close_link()
        if failure is not None:
            self._set_state("error", str(failure))
            raise DsoError(f"lost the Fluke on {self.config.port}: {failure}") from failure
        if powers_off:
            self._set_state("closed")
        return result

    # ---- the link ---------------------------------------------------------------------------------

    def close(self) -> None:
        """Close the link, if open, leaving the meter at 1200 baud. Waits for the op in progress."""
        with self._in_use:
            with self.io:
                if self._link is None:
                    return
                self._close_link()
            self._set_state("closed")

    def _close_link(self) -> None:
        """Under `io`."""
        link, self._link = self._link, None
        try:
            link.close()
        except Exception:  # noqa: BLE001
            log.exception("closing %s failed", self.config.port)

    def _set_state(self, state: State, error: str | None = None, *, identity: str | None = None) -> None:
        """With `_in_use` held, never `io`. `identity` None: the one last read stays."""
        with self.state_lock:
            self.state, self.error = state, error
            if identity is not None:
                self.identity = identity
        self._rearm()
        self._changed()

    # ---- removal ----------------------------------------------------------------------------------

    def retire(self, reason: str) -> bool:
        """The meter was removed or re-pointed: only the holder is served from now on, until it lets go.
        True if there was no holder (see `Broker.retire`): `close_when_free` then waits for no client."""
        with self.state_lock:
            self.retiring = True
        return self.broker.retire(reason)

    def close_when_free(self) -> bool:
        """For a retired slot: wait for its holder to let go, then close the link for good (nobody can become
        the holder again, so no op opens it again). False if the service is stopping: its `stop()` closes it.

        Blocks, so never call it with any of the three locks of the module docstring held."""
        if not self.broker.wait_free():
            return False
        self.close()
        return True

    # ---- the broker -------------------------------------------------------------------------------

    def _cleanup(self, c: ClientInfo, abnormal: bool) -> None:
        if self._ended is not None:
            self._ended(c)
        with self._in_use:  # the meter is not handed over while an op is in progress
            pass            # (the link leaves nothing half-done: each of its calls is a whole transaction)

    def _broker_changed(self) -> None:
        self._rearm()
        self._changed()

    # ---- idle close -------------------------------------------------------------------------------

    def _rearm(self) -> None:
        """The timer runs while the port is open with no holder and no waiter."""
        with self._timer_lock:                  # looking and acting together: the last to look is right
            wanted = self.broker.holder is None and not self.broker.waiting
            if wanted:
                with self.state_lock:
                    wanted = self.state == "open" and not self.stopping
            if not wanted:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
            elif self._timer is None:
                timer = threading.Timer(FLUKE_IDLE_CLOSE_S, lambda: self._idle_fire(timer))
                timer.daemon = True
                self._timer = timer
                timer.start()

    def _idle_fire(self, timer: threading.Timer) -> None:
        with self._timer_lock:
            if self._timer is not timer:
                return                          # cancelled too late: the slot has been used since
            self._timer = None
        self.idle_close()

    def idle_close(self) -> bool:
        """Close the port if nobody holds or waits for the meter; False if somebody does.

        Clients that arrive during the close queue for the lock as usual."""
        if not self.broker.try_reserve(self._closer):
            return False                        # the next free moment starts the timer again
        try:
            self.close()
        finally:
            self.broker.release(self._closer)
        return True

    # ---- the service's views ----------------------------------------------------------------------

    def stop_admitting(self) -> None:
        with self.state_lock:
            self.stopping = True
        self._rearm()

    def busy(self) -> bool:
        """An op is admitted and unfinished, or the port is open."""
        with self.state_lock:
            return self.active_ops > 0 or self.state == "open"

    def public(self) -> dict:
        holder, since, waiting = self.broker.holder, self.broker.since, self.broker.waiting
        with self.state_lock:
            return {"id": self.config.id, "model": self.config.model, "port": self.config.port,
                    "state": self.state, "error": self.error, "identity": self.identity,
                    "holder": None if holder is None else holder.public(), "since": since,
                    "waiting": [w.public() for w in waiting], "retiring": self.retiring}
