"""One configured meter, supply, load or LAN scope in the service: its own lock, I/O mutex and link.

Lock order, never taken the other way round: `ScopeService._state` -> `InstrumentSlot.state_lock` ->
`ScopeService._pub_lock`. `io` guards the link and is never held while taking any of those three, so a
screen transfer of 20 s blocks neither `status` nor discovery nor events: what is learnt about the link under
`io` goes into the `state_lock` fields after `io` has been released.

`_in_use` is held for the whole of an op (the check of the lock, opening the port, the transaction) and while
the link is closed. A hand-over of the lock waits for it, so no override or drop interrupts an op, and the
state changes are made one at a time. It is not an I/O mutex: the state is published while it is held.
Nothing that holds one of the three locks above may wait for it.

A power supply or electronic load is also *controlled* by one client at a time (`take_control`). The broker's lock
is for one transaction or one job; control lasts from a client's first change until it ends. Everybody may read,
and switch off. Switching off ends the control of whoever had it, so nothing that was decided before the OFF can
follow it: that one rule stands in for comparing who did what when.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from ..errors import ControlEnded, DsoError, NotInControl
from ..instruments.fluke.link import FlukeLink
from ..instruments.registry import InstrumentConfig
from .broker import Broker, ClientInfo

log = logging.getLogger("metrideck.service")

FLUKE_IDLE_CLOSE_S = 30.0      # with no holder and no waiter for this long, the port is closed (at 1200 baud)

T = TypeVar("T")
State = Literal["closed", "open", "error"]
_UNRESTORED = "closed, but could not confirm the meter is back at 1200 baud"
_KEEP = object()                # `_set_state`: leave `unrestored` as it is
_LEAVING_WAIT_S = 30.0          # control of a client that is gone: until its outputs have been switched off
_SAME_PROGRAM_WAIT_S = 1.0      # a program that connects again may be here before its old connection is gone


def _joined(error: str | None, unrestored: str | None) -> str | None:
    """The slot's error text: `error`, and that the meter may have been left at another speed."""
    if unrestored is None:
        return error
    note = f"{_UNRESTORED}: {unrestored}"
    return note if error is None else f"{error}; {note}"


@dataclass
class _Output:
    """An output that may be on. `owner` switched it on last and answers for it (None: nobody does any more).
    `off_asked`: it was told to go off since, and has not said that it did."""

    owner: ClientInfo | None
    off_asked: bool = False


def _is_question(cmd: str) -> bool:
    """One query and nothing else: whoever may only read can have sent it."""
    return ";" not in cmd and cmd.split()[0].endswith("?")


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
        # A supply or load: the one client that may change it, why others may not any more (who stopped them,
        # and what to say), those that are going, and the outputs that may be on. All under `state_lock`.
        self._control = threading.Condition(self.state_lock)
        self._controller: ClientInfo | None = None
        self._ended_control: dict[ClientInfo, tuple[ClientInfo, str]] = {}
        self._leaving: set[ClientInfo] = set()
        self._outputs: dict[str, _Output] = {}
        # A LAN scope: what to send when a client's lock ends, such as RUN after a capture that stopped it
        self._on_release: dict[ClientInfo, str] = {}
        self._gone = False                      # retired and closed: never opened again; `_in_use` held
        self._timer_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._closer = ClientInfo(id=0, name="MetriDeck service (closing port)", pid=os.getpid(),
                                  kind="client")
        # A protected supply or load (`metrideck.outputs`): its engine does all of its I/O and every decision,
        # and the fields above for control and outputs are not used. `_sessions`: connections using it.
        self.engine = None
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

    # ---- outputs of a power supply or load --------------------------------------------------------
    @property
    def _outputs_profile(self):
        """The profile of a supply or load, else None."""
        from ..drivers.loader import REGISTRY

        registration = REGISTRY.get(self.config.model)
        profile = None if registration is None else registration.profile
        return profile if profile is not None and profile.switches else None

    @property
    def controller(self) -> ClientInfo | None:
        with self.state_lock:
            return self._controller

    def take_control(self, c: ClientInfo, *, again: bool = False) -> None:
        """Make `c` the one client that may change this supply or load, until it ends or gives control back.

        Everybody may read it and switch it off. `again`: a person asked for something new after another client
        had switched it off, which otherwise ends `c`'s control for as long as it is connected."""
        self.broker.check(c)
        if self._outputs_profile is None:
            return
        began = time.monotonic()
        with self._control:
            if again:
                self._ended_control.pop(c, None)
            if self._controller is c:
                return
            while True:
                self._raise_if_ended(c)
                now = self._controller
                if now is None:
                    self._controller = c
                    break
                wait_s = (_LEAVING_WAIT_S if now in self._leaving
                          else _SAME_PROGRAM_WAIT_S if (now.pid, now.name) == (c.pid, c.name) else 0.0)
                left = began + wait_s - time.monotonic()
                if left <= 0:
                    raise NotInControl(f"{self.config.id} is controlled by {_who(now)}. Until that program closes "
                                       "it, others can read it and switch it off, but not change it.")
                self._control.wait(left)
        self._changed()

    def _raise_if_ended(self, c: ClientInfo) -> None:
        """Under `state_lock`."""
        if c in self._ended_control:
            raise ControlEnded(self._ended_control[c][1])

    def _check_control(self, c: ClientInfo) -> None:
        """Once an op has its turn: whoever switched the outputs off while it waited has ended its control."""
        with self.state_lock:
            if self._controller is not c:
                self._raise_if_ended(c)
                raise NotInControl(f"this program does not control {self.config.id} any more")

    def end_control(self, by: ClientInfo, why: str) -> None:
        """`by` switches outputs off: another client that was changing them decided to before it knew."""
        with self._control:
            c = self._controller
            if c is None or c is by:
                return
            self._controller = None
            self._ended_control[c] = (by, f"{why}, which ended this program's control of {self.config.id}. Open it "
                                          "again to go on.")
            self._control.notify_all()
        log.info("%s: %s; %s no longer controls it", self.config.id, why, _who(c))
        self._changed()

    def release_control(self, c: ClientInfo) -> bool:
        """Let others change it, unless something `c` switched on is still on: then it stays in control."""
        with self._control:
            if any(output.owner is c for output in self._outputs.values()):
                return False
            if self._controller is not c:
                return True
            self._controller = None
            self._control.notify_all()
        self._changed()
        return True

    def leaving(self, c: ClientInfo) -> None:
        """Its connection has ended, and what it left on is about to be switched off."""
        with self._control:
            self._leaving.add(c)
            self._control.notify_all()

    def let_go(self, c: ClientInfo) -> None:
        """It is gone. What it left on (after a proper end, on purpose) stays on, and is nobody's."""
        with self._control:
            for ch, output in list(self._outputs.items()):
                if output.owner is c:
                    output.owner = None
                    if not output.off_asked:
                        del self._outputs[ch]
            self._leaving.discard(c)
            self._ended_control.pop(c, None)
            if self._controller is c:
                self._controller = None
            self._control.notify_all()
        self._changed()

    def scpi_write(self, conn, cmd: str, *, started: Callable[[], None] | None = None) -> None:
        """Send a command. A supply or load takes an OFF of its own profile from anybody, and everything else
        from the client in control. Who switched an output on last answers for it."""
        profile = self._outputs_profile
        if profile is None:
            self._admit(conn, lambda: self._open_and_run(conn.client, lambda link: link.write(cmd)), started)
            return
        c, switched = conn.client, profile.switched_by(cmd)
        if switched is not None and not switched[1]:
            self.end_control(c, f"{_who(c)} switched {switched[0]} off")
            self._admit(conn, lambda: self._send_off(profile, switched[0], cmd, c), started)
            return
        self.take_control(c)

        def send() -> None:
            self._check_control(c)
            if self._link is None:
                self._open(c)                   # if this fails, nothing has been sent
            if switched is not None:
                with self.state_lock:           # before it is sent: a write that fails may have arrived
                    self._outputs[switched[0]] = _Output(c)
            self._open_and_run(c, lambda link: link.write(cmd))

        self._admit(conn, send, started)

    def _send_off(self, profile, ch: str, cmd: str, c: ClientInfo) -> None:
        self.end_control(c, f"{_who(c)} switched {ch} off")         # somebody may have taken it meanwhile
        with self.state_lock:
            self._outputs.setdefault(ch, _Output(None)).off_asked = True    # its state query says if that did it
        self._open_and_run(c, lambda link: link.write(cmd))
        if profile.state_spec(ch) is None:
            self._is_off(ch)                    # it has none: this is all there is to know

    def _is_off(self, ch: str) -> None:
        with self.state_lock:
            self._outputs.pop(ch, None)

    def scpi_query(self, conn, cmd: str, fn: Callable[[FlukeLink], T], *,
                   started: Callable[[], None] | None = None) -> T:
        """Run the query `fn`. If its answer says that an output that was told to go off is off, that is done."""
        profile, c = self._outputs_profile, conn.client
        changes = profile is not None and not _is_question(cmd)
        if changes:
            self.take_control(c)

        def ask() -> T:
            if changes:
                self._check_control(c)
            reply = self._open_and_run(c, fn)
            if profile is not None and isinstance(reply, str):
                states = profile.states_reported_by(cmd, reply)
                with self.state_lock:
                    for ch, on in states.items():
                        if not on and ch in self._outputs and self._outputs[ch].off_asked:
                            del self._outputs[ch]
            return reply

        return self._admit(conn, ask, started)

    def safe_state(self, conn, *, on_behalf_of: ClientInfo | None = None,
                   started: Callable[[], None] | None = None) -> list:
        """Switch every output off for `conn`'s client: a `SafeStateResult` for each. It ends the control of
        whoever has it, before and after: nothing that was decided before it was done may follow it.

        `on_behalf_of`: the same program's client that asked, on another connection so as not to wait for
        itself. It knows, so it may go on afterwards."""
        profile, c = self._outputs_profile, conn.client
        if profile is None:
            raise DsoError(f"{self.config.id} is not a power supply or load with a SCPI profile")
        why = f"{_who(c)} asked for a safe state"
        self.end_control(c, why)
        try:
            return self._admit(conn, lambda: self._switch_off(profile, profile.switches, c, why), started)
        finally:
            self.end_control(c, why)
            with self.state_lock:
                if on_behalf_of is not None and self._ended_control.get(on_behalf_of, (None, ""))[0] is c:
                    del self._ended_control[on_behalf_of]

    def switch_off_outputs_of(self, c: ClientInfo | None, *, pending: bool = True) -> list:
        """Switch off what this client (None: any client) left on, unless it asked to keep it on: a
        `SafeStateResult` for each. `pending`: also everything that was told to go off and did not say it did,
        whoever asked. Never raises.

        An output that does not go off stays on the list, and is tried again when the next client ends and when
        the service stops. It needs no lock of the broker's: the client that has it only waits out its own
        transaction."""
        with self._in_use:
            with self.state_lock:
                mine = {ch: output.owner for ch, output in self._outputs.items()
                        if (pending and output.off_asked) or (
                            output.owner is not None and c in (None, output.owner)
                            and (output.off_asked or not output.owner.keep_outputs_on))}
            if not mine:
                return []
            channels = list(mine)
            owner = c or next((o for o in mine.values() if o is not None), self._closer)
            why = f"the service switched off {', '.join(channels)} for {_who(owner)}"
            log.warning("%s: %s", self.config.id, why)
            try:
                return self._switch_off(self._outputs_profile, channels, owner, why)
            except Exception as e:  # noqa: BLE001 - the hand-over it is part of must go on
                log.exception("switching off %s on %s failed", ", ".join(channels), self.config.id)
                from ..drivers.protocols import SafeStateResult

                return [SafeStateResult(ch, "failed", str(e)) for ch in channels]

    def _switch_off(self, profile, channels, c: ClientInfo, why: str) -> list:
        """With `_in_use` held. What did not go off is tried again on a newly opened link, and is then the
        slot's error: whoever looks at the instrument must see it."""
        from ..drivers.protocols import SafeStateResult
        from ..drivers.scpi_profile import ScpiProfileDriver

        self.end_control(c, why)
        with self.state_lock:
            for ch in channels:
                self._outputs.setdefault(ch, _Output(None)).off_asked = True
        done, left = {}, list(channels)
        for _attempt in range(2):
            try:
                if self._link is None:
                    self._open(c)
                with self.io:
                    results, _interrupt = ScpiProfileDriver(profile, self._link).switch_off_channels(left)
                    failed = any(r.outcome == "failed" for r in results)
                    unrestored = self._close_link() if failed or getattr(self._link, "lost", False) else None
                    closed = self._link is None
            except DsoError as e:
                results = [SafeStateResult(ch, "failed", str(e)) for ch in left]
                failed, closed, unrestored = True, False, None
            done.update((r.channel, r) for r in results)
            left = [r.channel for r in results if r.outcome == "failed"]
            for r in results:
                if r.outcome != "failed":
                    self._is_off(r.channel)
            if closed and not failed:
                self._set_state("closed", _joined(None, unrestored), unrestored=unrestored)
            if not left:
                break
        if left:
            why = "; ".join(f"{ch} may still be ON ({done[ch].detail})" for ch in left)
            log.error("%s: %s", self.config.id, why)
            self._set_state("error", why)
        return [done[ch] for ch in channels]

    # ---- what a job leaves to be done -------------------------------------------------------------

    def send_on_release(self, c: ClientInfo, cmd: str | None) -> None:
        """Send `cmd` when the lock that `c` holds ends, however it does: a crash, an override or a release.
        None: there is nothing to do any more."""
        self.broker.check(c)
        if self._outputs_profile is not None:
            raise DsoError(f"{self.config.id} is a power supply or load: only the program in control may change it")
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

    def close_engine(self) -> None:
        """Stop the engine (after what it is doing). Outputs stay as they are; what somebody still answers for
        stays on record for the next engine at this endpoint."""
        if self.engine is not None:
            self.engine.close()

    def close_when_free(self) -> bool:
        """For a retired slot: wait for its holder to let go, then close the link for good (nobody can become
        the holder again, so no op opens it again). False if the service is stopping: its `stop()` closes it.

        Blocks, so never call it with any of the three locks of the module docstring held."""
        if not self.broker.wait_free():
            return False
        if self.engine is not None:
            with self._control:
                while self._sessions and not self.stopping:
                    self._control.wait(1.0)
                if self.stopping:
                    return False
            self.close_engine()
        self.switch_off_outputs_of(None)        # no client can do it any more
        with self._in_use:
            self._gone = True
        self.close()
        return True

    # ---- the broker -------------------------------------------------------------------------------

    def _cleanup(self, c: ClientInfo, abnormal: bool) -> None:
        if self._ended is not None:
            self._ended(c)
        if abnormal:                            # before anybody else is served
            self.leaving(c)
            self.switch_off_outputs_of(c)
            self.let_go(c)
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
        holder, since, waiting = self.broker.holder, self.broker.since, self.broker.waiting
        with self.state_lock:
            controller = self._controller
            return {"id": self.config.id, "model": self.config.model, "port": self.config.port or self.config.address,
                    "state": self.state, "error": self.error, "identity": self.identity,
                    "holder": None if holder is None else holder.public(), "since": since,
                    "controller": None if controller is None else controller.public(),
                    "waiting": [w.public() for w in waiting], "retiring": self.retiring,
                    **({} if self.engine is None else {"outputs": self._outputs_public()})}

    def _outputs_public(self) -> dict:
        from ..outputs.wire import to_wire

        return to_wire(self.engine.view())
