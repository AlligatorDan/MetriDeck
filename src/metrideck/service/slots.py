"""One configured meter, supply, load or LAN scope in the service: its own lock, I/O mutex and link.

Lock order, never taken the other way round: `ScopeService._state` -> `InstrumentSlot.state_lock` ->
`ScopeService._pub_lock`. `io` guards the link and is never held while taking any of those three, so a
screen transfer of 20 s blocks neither `status` nor discovery nor events: what is learnt about the link under
`io` goes into the `state_lock` fields after `io` has been released.

`_in_use` is held for the whole of an op (the check of the lock, opening the port, the transaction) and while
the link is closed. A hand-over of the lock waits for it, so no override or drop interrupts an op, and the
state changes are made one at a time. It is not an I/O mutex: the state is published while it is held.
Nothing that holds one of the three locks above may wait for it.

A power supply or electronic load has an output engine instead (`metrideck.outputs`), and an I/O board a controller
(`metrideck.auxio`): it does all of that instrument's I/O on its own thread and makes every decision, so the slot only
counts the sessions that use it.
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
from .bench import LastSeen
from .broker import Broker, ClientInfo

log = logging.getLogger("metrideck.service")

FLUKE_IDLE_CLOSE_S = 30.0      # with no holder and no waiter for this long, the port is closed (at 1200 baud)

T = TypeVar("T")
State = Literal["closed", "open", "error"]
_UNRESTORED = "closed, but could not confirm the meter is back at 1200 baud"
_KEEP = object()                # `_set_state`: leave `unrestored` as it is


def _joined(error: str | None, unrestored: str | None) -> str | None:
    """The slot's error text: `error`, and that the meter may have been left at another speed."""
    if unrestored is None:
        return error
    note = f"{_UNRESTORED}: {unrestored}"
    return note if error is None else f"{error}; {note}"


def _who(c: ClientInfo) -> str:
    return f"{c.name} (PID {c.pid})"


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
        self.unrestored: str | None = None      # the last close could not confirm the meter at 1200 baud
        self.identity: str | None = None
        self.retiring = False
        self.stopping = False                   # the service is stopping: no further op is admitted
        self.active_ops = 0                     # admitted and not finished (queued ones included)
        self._in_use = threading.Lock()         # see the module docstring
        self._link: FlukeLink | None = None     # changed with `_in_use` and `io` both held
        self._control = threading.Condition(self.state_lock)    # `_sessions` below
        # A LAN scope: what to send when a client's lock ends, such as RUN after a capture that stopped it
        self._on_release: dict[ClientInfo, str] = {}
        self._on_leave: dict[ClientInfo, str] = {}      # the same, for when its connection ends
        self._gone = False                      # retired and closed: never opened again; `_in_use` held
        self._timer_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._closer = ClientInfo(id=0, name="MetriDeck service (closing port)", pid=os.getpid(),
                                  kind="client")
        # A supply or load (`metrideck.outputs`): its engine does all of its I/O and makes every decision; the
        # link above is not used. `_sessions`: connections using it.
        self.engine = None
        self.seen = LastSeen()                  # what its engine has shown
        self.board = None                       # the same for an I/O board: its `auxio.controller.IoController`
        self._sessions = 0

    # ---- ops --------------------------------------------------------------------------------------

    def run(self, conn, fn: Callable[[FlukeLink], T], *, started: Callable[[], None] | None = None,
            powers_off: bool = False) -> T:
        """Run `fn(link)` for `conn`'s client, under its explicit lock or one taken for this op alone.

        `started()` is called once any queueing is over. `powers_off`: `fn` switches the meter off, so the
        link is closed once it has."""
        return self._admit(conn, lambda: self._open_and_run(conn.client, fn, powers_off), started)

    def _open_and_run(self, c: ClientInfo, fn: Callable[[FlukeLink], T], powers_off: bool = False) -> T:
        if self._link is None:
            self._open(c)
        return self._transaction(fn, powers_off)

    def _admit(self, conn, body: Callable[[], T], started: Callable[[], None] | None) -> T:
        """Run `body()` with `_in_use` held, once the client has the lock."""
        with self.state_lock:
            if self.stopping:
                raise DsoError("the MetriDeck service is stopping")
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
                    return body()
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
        if self._gone:
            raise DsoError(f"instrument '{self.config.id}' was removed")
        if self.board is not None:
            raise DsoError(f"{self.config.id} is an I/O board: only its controller talks to it")
        failure: Exception | None = None
        with self.io:
            try:
                self._link = self._open_link(self.config)
                raw_identity = self._link.identity
                identity = getattr(raw_identity, "raw", raw_identity)
                if identity is not None and not isinstance(identity, str):
                    identity = str(identity)
            except Exception as e:  # noqa: BLE001 - whatever it is, the slot shows it and the next op retries
                failure = e
        if failure is None:
            self._set_state("open", identity=identity, unrestored=None)
            log.info("%s open (%s) for %s (PID %s)", self.config.endpoint, self.config.id, c.name, c.pid)
            return
        self._set_state("error", str(failure))
        if isinstance(failure, DsoError):
            raise failure
        raise DsoError(f"could not open {self.config.endpoint}: {failure}") from failure

    def _transaction(self, fn: Callable[[FlukeLink], T], powers_off: bool) -> T:
        """With `_in_use` held and the link open.

        The link is closed here if the port itself failed (an unplugged adapter), if it has lost track of the
        meter's speed (a failed baud recovery: the next client could not use it), or if the meter was switched
        off. The next op opens it anew. A failed op's own error is what its client gets."""
        failure: Exception | None = None
        result, unrestored, closed = None, None, False
        with self.io:
            try:
                result = fn(self._link)
            except Exception as e:  # noqa: BLE001 - raised again below
                failure = e
            lost = getattr(self._link, "lost", False)
            if isinstance(failure, OSError) or lost or (powers_off and failure is None):
                # After a power off this sends nothing: the meter was put back to 1200 baud before it was
                # told to switch off.
                unrestored, closed = self._close_link(), True
        if isinstance(failure, OSError):
            self._set_state("error", _joined(str(failure), unrestored), unrestored=unrestored)
            kind = "OpenLCR" if self.config.model == "openlcr" else self.config.model
            raise DsoError(f"lost the {kind} on {self.config.endpoint}: {failure}") from failure
        if closed:
            if lost:
                why = failure if failure is not None else "lost track of the meter's speed"
                self._set_state("error", _joined(f"{why}; the port was closed and will be opened again",
                                                 unrestored), unrestored=unrestored)
            else:
                self._set_state("closed", _joined(None, unrestored), unrestored=unrestored)
        if failure is not None:
            raise failure
        return result

    def scpi_write(self, conn, cmd: str, *, started: Callable[[], None] | None = None) -> None:
        """Send a command (a meter or a LAN scope: a supply or load is switched only by its engine)."""
        self._admit(conn, lambda: self._open_and_run(conn.client, lambda link: link.write(cmd)), started)

    def scpi_query(self, conn, cmd: str, fn: Callable[[FlukeLink], T], *,
                   started: Callable[[], None] | None = None) -> T:
        """Run the query `fn`."""
        return self._admit(conn, lambda: self._open_and_run(conn.client, fn), started)

    # ---- what a job leaves to be done -------------------------------------------------------------

    def send_on_release(self, c: ClientInfo, cmd: str | None) -> None:
        """Send `cmd` when the lock that `c` holds ends, however it does: a crash, an override or a release.
        None: there is nothing to do any more."""
        self.broker.check(c)
        if self.engine is not None:
            raise DsoError(f"{self.config.id} is a power supply or load: it is changed only through its engine")
        if cmd is not None and self.broker.holder is not c:
            raise DsoError(f"hold {self.config.id} first")
        with self.state_lock:
            if cmd is None:
                self._on_release.pop(c, None)
            else:
                self._on_release[c] = cmd

    def keep_promises(self, c: ClientInfo | None = None) -> None:
        """Send what was to be sent once `c` (None: any client) had let go. Never raises."""
        with self.state_lock:
            due = {client: cmd for client, cmd in self._on_release.items() if c in (None, client)}
            for client in due:
                del self._on_release[client]
        for client, cmd in due.items():
            try:
                with self._in_use:
                    self._open_and_run(client, lambda link, cmd=cmd: link.write(cmd))
                log.info("%s: sent %s for %s", self.config.id, cmd, _who(client))
            except Exception as e:  # noqa: BLE001 - the hand-over it is part of must go on
                log.warning("%s: could not send %s for %s: %s", self.config.id, cmd, _who(client), e)

    def send_on_leave(self, c: ClientInfo, cmd: str | None) -> None:
        """Send `cmd` when the connection of `c` ends, however it does. None: there is nothing to do any more.

        Somebody else may hold the instrument then, so this is only for what does not disturb them."""
        self.broker.check(c)
        if self.engine is not None:
            raise DsoError(f"{self.config.id} is a power supply or load: it is changed only through its engine")
        with self.state_lock:
            if cmd is None:
                self._on_leave.pop(c, None)
            else:
                self._on_leave[c] = cmd

    def left(self, c: ClientInfo) -> None:
        """The connection of `c` has ended. Never raises. A closed port is not opened for this."""
        with self.state_lock:
            cmd = self._on_leave.pop(c, None)
        if cmd is None:
            return
        try:
            with self._in_use:
                if self._link is not None:
                    self._open_and_run(c, lambda link: link.write(cmd))
                    log.info("%s: sent %s for %s, which has left", self.config.id, cmd, _who(c))
        except Exception as e:  # noqa: BLE001 - the end of a connection must go on
            log.warning("%s: could not send %s for %s: %s", self.config.id, cmd, _who(c), e)

    # ---- the link ---------------------------------------------------------------------------------

    def close(self) -> None:
        """Close the link, if open, leaving the meter at 1200 baud. Waits for the op in progress."""
        with self._in_use:
            with self.io:
                if self._link is None:
                    return
                unrestored = self._close_link()
            self._set_state("closed", _joined(None, unrestored), unrestored=unrestored)

    def _close_link(self) -> str | None:
        """Under `io`. None, or why the meter may not be back at 1200 baud."""
        link, self._link = self._link, None
        try:
            link.close()
        except Exception as e:  # noqa: BLE001
            log.exception("closing %s failed", self.config.port)
            return str(e)
        why = getattr(link, "unrestored", None)
        if why is not None:
            log.warning("%s on %s: %s: %s", self.config.id, self.config.port, _UNRESTORED, why)
        return why

    def _set_state(self, state: State, error: str | None = None, *, identity: str | None = None,
                   unrestored: str | None | object = _KEEP) -> None:
        """With `_in_use` held, never `io`. `identity` None: the one last read stays."""
        with self.state_lock:
            self.state, self.error = state, error
            if unrestored is not _KEEP:
                self.unrestored = None if unrestored is None else _joined(None, unrestored)
            if identity is not None:
                self.identity = identity
        self._rearm()
        self._changed()

    # ---- removal ----------------------------------------------------------------------------------

    def retire(self, reason: str) -> bool:
        """The meter was removed or re-pointed: only the holder is served from now on, until it lets go.
        True if there was no holder (see `Broker.retire`): `close_when_free` then waits for no client.
        A protected slot serves the sessions it has until they end."""
        with self.state_lock:
            self.retiring = True
            sessions = self._sessions
        return self.broker.retire(reason) and not sessions

    # ---- a protected supply or load ----------------------------------------------------------------
    def attach(self) -> None:
        with self.state_lock:
            self._sessions += 1

    def detach(self) -> None:
        with self._control:
            self._sessions -= 1
            self._control.notify_all()

    def close_engine(self, *, until_stopped: bool = False) -> bool:
        """Stop the engine (after what it is doing). Outputs stay as they are; what somebody still answers for
        stays on record for the next engine at this endpoint. False if it has not stopped after six tries (about
        a minute); `until_stopped`: keep trying, however long that takes, until the service stops."""
        if self.engine is None:
            return True
        tries = 0
        while not self.engine.close():
            tries += 1
            if tries % 6 == 1:
                log.warning("%s: its output engine is still finishing a request", self.config.id)
            if (tries >= 6 and not until_stopped) or (until_stopped and self.stopping):
                log.error("%s: its output engine has not stopped; no other is started for it", self.config.id)
                return False
        return True

    def close_when_free(self) -> bool:
        """For a retired slot: wait for its holder to let go, then close the link for good (nobody can become
        the holder again, so no op opens it again). False if the service is stopping: its `stop()` closes it.

        Blocks, so never call it with any of the three locks of the module docstring held."""
        if not self.broker.wait_free():
            return False
        if self.engine is not None or self.board is not None:
            with self._control:
                while self._sessions and not self.stopping:
                    self._control.wait(1.0)
                if self.stopping:
                    return False
            if not self.close_engine(until_stopped=True):
                return False        # never two engines for one instrument (the service is stopping)
            if self.board is not None:
                from .boards import make_safe_and_close

                make_safe_and_close(self.board, f"{self.config.id} was removed")
        with self._in_use:
            self._gone = True
        self.close()
        return True

    # ---- the broker -------------------------------------------------------------------------------

    def _cleanup(self, c: ClientInfo, abnormal: bool) -> None:
        if self._ended is not None:
            self._ended(c)
        self.keep_promises(c)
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

    def unrestored_report(self) -> str | None:
        """For the shutdown diagnostics: what to say if the meter may have been left at another speed."""
        with self.state_lock:
            return self.unrestored

    def busy(self) -> bool:
        """An op is admitted and unfinished, or the port is open."""
        with self.state_lock:
            return self.active_ops > 0 or self.state == "open"

    def public(self) -> dict:
        if self.board is not None:
            return self._board_public()
        holder, since, waiting = self.broker.holder, self.broker.since, self.broker.waiting
        with self.state_lock:
            return {"id": self.config.id, "model": self.config.model, "port": self.config.port or self.config.address,
                    "state": self.state, "error": self.error, "identity": self.identity,
                    "holder": None if holder is None else holder.public(), "since": since,
                    "waiting": [w.public() for w in waiting], "retiring": self.retiring,
                    **({} if self.engine is None else {"outputs": self._outputs_public()})}

    def _board_public(self) -> dict:
        from ..outputs.wire import to_wire

        view = self.board.view()
        lost = view.contact == "lost"
        return {"id": self.config.id, "model": self.config.model, "port": self.config.endpoint,
                "state": "error" if lost else view.contact, "error": view.note if lost else None, "identity": None,
                "holder": None, "since": None, "waiting": [], "retiring": self.retiring, "io": to_wire(view)}

    def _outputs_public(self) -> dict:
        from ..outputs.wire import to_wire

        return to_wire(self.engine.view())
