"""What the I/O tab wants from a board, off the window's thread.

Two connections to the service, each with a thread of its own:

* one only looks, five times a second (`watch`), and never waits for the board;
* one makes changes, one after the other (`ask`). It is there only while the window has control: opened with the first
  change, and ended once every output is at its safe value, so that a script can have the board. If the window crashes, the
  service sees that this connection is gone, and makes the board safe.

"All safe" waits for neither: it has a connection and a thread of its own (`make_safe`). And one more thread looks at the
board's description file: a disk that hangs must not hold up what the window shows of the board."""
from __future__ import annotations

import contextlib
import itertools
import logging
import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from PySide6.QtCore import QObject, Signal

from ..auxio.address import Table
from ..auxio.client import IoClient
from ..auxio.contact import steady
from ..auxio.driver import IoDriver
from ..auxio.files import as_it_is_now, file_has_changed, file_is_gone
from ..auxio.profile import IoProfile
from ..auxio.types import OutputView
from ..drivers.protocols import SafeStateResult
from ..errors import ControlDenied, DsoError, ServiceGone, UncertainExecution
from ..instruments.registry import InstrumentConfig
from ..service import launch

log = logging.getLogger("metrideck.desk")

NAME = "MetriDeck"                      # who the window is said to be
LINE, REGISTER = "the line", "the register"     # what `type_line` and `write_register` are called in `Done.what`
NO_SERVICE = "The MetriDeck service is not running or cannot be reached. The board is connected again as soon as it can be."
_EVERY_S = 0.2                          # so often it looks
_AGAIN_S = 1.0                          # ... it tries to connect again, and sees whether it can let go of the board
_FILE_S = 1.0                           # ... it looks at the description file


@dataclass(frozen=True)
class Done:
    """What became of something that was asked for. `held`: it was refused because another program controls the board.
    `uncertain`: it may have been done all the same."""

    number: int
    what: str
    result: Any = None
    error: str = ""
    held: bool = False
    uncertain: bool = False


@dataclass(frozen=True)
class _Job:
    number: int
    what: str
    do: Callable[[int], Any]            # (it gets the number)


def connect(config: InstrumentConfig, *, start: bool, name: str = NAME, cancel: threading.Event | None = None,
            on_socket: Callable[[socket.socket], None] | None = None) -> IoClient:
    """`start`: start the service if none runs. `cancel`, `on_socket`: to give it up."""
    give_up = {"cancel": cancel, "on_socket": on_socket} if cancel is not None else {}
    if start:
        launch.ensure_service(**give_up)
    found = launch.service_entry(config.id, model=config.model, endpoint=config.endpoint, **give_up)
    if found is None:
        raise DsoError(NO_SERVICE if launch.find_service() is None else
                       f"the running MetriDeck service does not have {config.id!r}: it may have been added after the service "
                       "started (metrideck service --stop, then try again)")
    return IoClient.connect(found[0], config.id, name=name, kind="gui",
                            expect={"model": config.model, "endpoint": config.endpoint}, **give_up)


class BoardWorker(QObject):
    """All calls return at once, except `shutdown`. The signals come from other threads."""

    described = Signal(object)          # connected: the `IoProfile` that is in force
    seen = Signal(object)               # `Watched`
    failed = Signal(str)                # it cannot be looked at: why, once
    done = Signal(object)               # `Done`
    control = Signal(bool)              # the window controls the board now, or not any more
    file_gone = Signal(bool)            # it was deleted, moved or renamed (or is back)
    file_changed = Signal(bool)         # its description file says something else than what is in force, or not any more

    def __init__(self, config: InstrumentConfig, *, connect: Callable[..., IoClient] = connect) -> None:
        super().__init__()
        self.config = config
        self._connect = partial(connect, config)
        self._cond = threading.Condition()              # guards what follows; notified whenever something of it changes
        self._watching = self._disconnected = self._stopping = False
        self._may_start = False                         # the next attempt may start a service
        self._said = ""                                 # why it cannot be looked at, as whoever looks now has been told
        self._jobs: deque[_Job] = deque()
        self._busy = self._fenced = False               # with one of them; MetriDeck is closing
        self._has_control = False
        self._numbers = itertools.count(1)
        self._made_safe = 0                             # the number of the last "All safe"
        self._profile: IoProfile | None = None          # what is in force
        self._look: IoClient | None = None
        self._has_said, self._incarnation = 0, ""       # the last message that was passed on, and of which service that is
        self._looking = threading.Lock()                # a question of that connection is under way
        self._changes: IoClient | None = None           # only its own thread uses it
        self._threads = [threading.Thread(target=self._keep_looking, name=f"{config.id}-looks", daemon=True),
                         threading.Thread(target=self._keep_changing, name=f"{config.id}-changes", daemon=True),
                         threading.Thread(target=self._keep_an_eye_on_the_file, name=f"{config.id}-file", daemon=True)]

    # ---- what the page asks for --------------------------------------------------------------------------------
    def start(self) -> BoardWorker:
        for thread in self._threads:
            thread.start()
        return self

    def watch(self, on: bool) -> None:
        """Look at the board, or not any more. While something is on, the connection that makes changes stays."""
        with self._cond:
            self._may_start = bool(on) and (self._may_start or not self._watching)
            self._watching, self._said = bool(on), ""
            self._cond.notify_all()

    def ask(self, what: str, fn: Callable[[IoDriver], Any]) -> int:
        """`fn` with the board, after what was asked for before. The number comes back in `done`."""
        return self._add_change(what, lambda client: fn(
            IoDriver(client.profile, client, instrument_id=self.config.id, where=self.config.endpoint)))

    def type_line(self, text: str) -> int:
        """A line that a person has typed, sent once. (What comes back is among the messages.)"""
        return self._add_change(LINE, lambda client: client.type_line(text))

    def write_register(self, device: int, table: Table, address: int, words: list[int]) -> int:
        return self._add_change(REGISTER, lambda client: client.write_register(device, table, address, words))

    def read_registers(self, device: int, table: Table, address: int, count: int) -> int:
        """No change: it needs no control, and an "All safe" since that click does not matter."""
        return self._add("the registers", lambda _number: self._connected().registers(device, table, address, count))

    def _add_change(self, what: str, do: Callable[[IoClient], Any]) -> int:
        clicked = steady()
        return self._add(what, lambda number: self._change(number, do, clicked))

    def let_go(self) -> int:
        """Close the port at once, until `connect_again`. Refused while something is not at its safe value, or another
        program uses the board."""
        return self._add("Disconnect", self._disconnect)

    def use_new_file(self) -> int:
        """Check its description file as it is now, and connect anew with it. Refused, and nothing has changed, if there is a
        mistake in it, while something is not at its safe value, and while another program uses the board."""
        return self._add("the new file", self._use_new_file)

    def connect_again(self) -> None:
        with self._cond:
            self._disconnected, self._may_start, self._said = False, self._look is None, ""
            self._cond.notify_all()

    def make_safe(self, *, lock: bool) -> int:
        """Every output to its safe value, whatever else is going on. What was asked for before, and has not been done yet,
        is not done any more. `lock`: a Safe State of this board. (Not a daemon: the program does not end before it is
        through.)"""
        with self._cond:
            number = self._made_safe = next(self._numbers)
            thread = threading.Thread(target=self._make_safe, args=(number, lock), name=f"{self.config.id}-all-safe")
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()
        return number

    def in_control(self) -> bool:
        return self._has_control

    # ---- when the window closes --------------------------------------------------------------------------------
    def fence(self, on: bool) -> None:
        """MetriDeck is closing: what was asked for and has not begun is not done, and neither is anything new. (Or it is
        not closing after all.)"""
        with self._cond:
            self._fenced = bool(on)

    def wait_until_idle(self) -> None:
        """Until nothing is under way any more. (For a thread of its own.)"""
        with self._cond:
            self._cond.wait_for(lambda: not self._jobs and not self._busy or self._stopping)
            all_safe = [t for t in self._threads if not t.daemon]
        for thread in all_safe:
            thread.join()

    def everything_safe(self) -> list[SafeStateResult]:
        """Every output to its safe value, now, on the caller's thread. Nothing if another program controls the board by
        now: then "All safe" would be a Safe State, which takes it away from that one."""
        client = self._connect(start=True)
        try:
            return client.all_safe(unless_another=True)
        finally:
            _close(client)

    def shutdown(self, timeout_s: float = 2.0) -> bool:
        """End both connections; what is on stays on. False: a change is still under way, ask again."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            look, until = self._look, time.monotonic() + timeout_s
        if look is not None:
            look.abort()                                # (it controls nothing)
        for thread in self._threads:
            if thread.ident is not None:
                thread.join(max(0.0, until - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads)

    # ---- looking -----------------------------------------------------------------------------------------------
    def _is_to_look(self) -> bool:
        return self._watching and not self._disconnected and not self._stopping

    def _keep_looking(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._is_to_look() or self._stopping)
                if self._stopping:
                    return
                start, self._may_start = self._may_start, False
            try:
                client, self._said = self._connect(start=start), ""
                self._look_on(client)
            except Exception as exc:  # noqa: BLE001 - it is said, and tried again
                with self._cond:
                    why = _words(exc)
                    is_news = self._is_to_look() and why != self._said
                    if is_news:
                        self._said = why
                if is_news:
                    self._say(self.failed, why)
                with self._cond:
                    self._cond.wait_for(lambda: not self._is_to_look() or self._may_start, _AGAIN_S)

    def _look_on(self, client: IoClient) -> None:
        """Until nobody looks any more, or it cannot be looked at."""
        with self._cond:
            self._look, self._profile = client, client.profile
            self._cond.notify_all()
        try:
            self._say(self.described, client.profile)
            while True:
                with self._looking:
                    if not self._is_to_look() or self._look is not client:      # (or it is to be connected anew)
                        return
                    got = client.watch(self._has_said)
                    if got.view.incarnation != self._incarnation:               # (its messages are numbered from 1 again)
                        self._incarnation = got.view.incarnation
                        got = client.watch(0)
                self._has_said = got.messages[-1].number if got.messages else self._has_said
                self._say(self.seen, got)
                with self._cond:
                    self._cond.wait_for(lambda: not self._is_to_look() or self._look is not client, _EVERY_S)
        except ServiceGone as exc:
            raise DsoError(NO_SERVICE) from exc
        finally:
            self._look = None
            _close(client)

    # ---- its description file ----------------------------------------------------------------------------------
    def _keep_an_eye_on_the_file(self) -> None:
        said = gone_said = False
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._is_to_look() and self._profile is not None or self._stopping)
                if self._stopping:
                    return
                profile = self._profile
            now, gone = file_has_changed(profile), file_is_gone(profile)
            with self._cond:
                is_news = now != said and profile is self._profile
                gone_is_news = gone != gone_said and profile is self._profile
            if gone_is_news:
                gone_said = gone
                self._say(self.file_gone, gone)
            if is_news:
                said = now
                self._say(self.file_changed, now)
            with self._cond:
                self._cond.wait_for(lambda p=profile: self._stopping or self._profile is not p, _FILE_S)

    def _use_new_file(self, _number: int) -> None:
        if self._look is None or self._profile is None:
            raise DsoError(f"{self.config.id} is not connected: its file is read once it is")
        if file_is_gone(self._profile):
            raise DsoError(f"There is no new file: {self._profile.source} is gone. What it said before still counts")
        as_it_is_now(self._profile).with_options(self.config.options_dict)
        try:
            self._leave_the_board()
        except DsoError as exc:
            raise DsoError(f"The old file still counts: {str(exc).partition(': ')[2] or exc}") from exc

    # ---- changing ----------------------------------------------------------------------------------------------
    def _add(self, what: str, do: Callable[[int], Any]) -> int:
        with self._cond:
            number = next(self._numbers)
            self._jobs.append(_Job(number, what, do))
            self._cond.notify_all()
        return number

    def _keep_changing(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._jobs or self._stopping, None if self._changes is None else _AGAIN_S)
                if self._stopping:
                    break
                job = self._jobs.popleft() if self._jobs else None
                self._busy = job is not None
            if job is not None:
                self._carry_out(job)
            self._see_whether_control_is_needed()
            with self._cond:
                self._busy = False
                self._cond.notify_all()
        self._end_control()                             # (what is on stays on: somebody has been asked)

    def _carry_out(self, job: _Job) -> None:
        try:
            if self._fenced:
                raise DsoError("not done: MetriDeck is closing")
            done = Done(job.number, job.what, job.do(job.number))
        except Exception as exc:  # noqa: BLE001 - it is said
            done = Done(job.number, job.what, None, _words(exc),
                        held=isinstance(exc, ControlDenied) and self._another_program_has_it(),
                        uncertain=isinstance(exc, UncertainExecution))
        self._say(self.done, done)

    def _connected(self) -> IoClient:
        if self._disconnected:
            raise DsoError(f"not done: {self.config.id} is disconnected")
        self._see_whether_control_is_needed(for_a_change=True)
        if self._changes is None:
            self._changes = self._connect(start=True)
        return self._changes

    def _change(self, number: int, do: Callable[[IoClient], Any], clicked: float) -> Any:
        client = self._connected()
        if number < self._made_safe:                    # (from here on the service sees to that)
            raise DsoError("not done: everything was made safe after that click")
        with client.decided(clicked):
            return do(client)

    def _see_whether_control_is_needed(self, *, for_a_change: bool = False) -> None:
        """Let go of the board once everything is safe and nothing more is to be done; and if control was taken away, for
        it does not come back to this connection."""
        client, has_it = self._changes, False
        if client is None:
            return
        try:
            view = client.view()
            has_it = view.controller == client.session
            with self._cond:
                more = for_a_change or bool(self._jobs)
            if not has_it or not more and all(map(_is_safe, view.outputs)):
                self._end_control()
                return
        except DsoError as exc:
            log.info("%s: %s", self.config.id, exc)
            self._drop()
            return
        self._tell_control(has_it)

    def _end_control(self) -> None:
        client, self._changes = self._changes, None
        _close(client)
        self._tell_control(False)

    def _drop(self) -> None:
        """That connection is of no use any more. (As far as it controlled anything, the board goes safe.)"""
        client, self._changes = self._changes, None
        if client is not None:
            client.abort()
        self._tell_control(False)

    def _tell_control(self, has_it: bool) -> None:
        if has_it != self._has_control:
            self._has_control = has_it
            self._say(self.control, has_it)

    def _another_program_has_it(self) -> bool:
        try:
            return self._changes is not None and self._changes.view().controller not in (None, self._changes.session)
        except DsoError:
            return False

    def _disconnect(self, _number: int) -> None:
        self._leave_the_board(for_good=True)

    def _leave_the_board(self, *, for_good: bool = False) -> None:
        """End both connections and close the port, now. Unless `for_good`, it is connected again at once. Refused, and
        nothing has ended, while something is not at its safe value or another program uses the board."""
        try:
            if self._changes is not None and all(map(_is_safe, self._changes.view().outputs)):
                self._end_control()
        except ServiceGone:                                 # (then nobody holds the port)
            self._drop()
        with self._looking:
            look = self._look
            if look is not None:
                with contextlib.suppress(ServiceGone):      # (then nobody holds the port)
                    look.let_go()
            with self._cond:
                self._disconnected, self._look = for_good, None
                self._cond.notify_all()

    # ---- all safe ----------------------------------------------------------------------------------------------
    def _make_safe(self, number: int, lock: bool) -> None:
        what = "Safe State" if lock else "All safe"
        try:
            client = self._connect(start=True)
            try:
                results: list[SafeStateResult] = list(client.safe_state().results) if lock else client.all_safe()
            finally:
                _close(client)
            done = Done(number, what, results)
        except Exception as exc:  # noqa: BLE001 - it is said
            done = Done(number, what, None, _words(exc))
        self._say(self.done, done)

    @staticmethod
    def _say(signal: Any, what: Any) -> None:
        with contextlib.suppress(RuntimeError):         # (the window has gone)
            signal.emit(what)


def _is_safe(out: OutputView) -> bool:
    """As far as the board can say. (One that cannot report itself has been told so.)"""
    return out.state == "safe" or out.state == "sent" and out.asked == out.safe


def _close(client: IoClient | None) -> None:
    if client is not None:
        try:
            client.close()
        except DsoError as exc:                         # (then the service sees that it is gone)
            log.info("%s: %s", client.instrument_id, exc)


def _words(exc: Exception) -> str:
    return str(exc) or type(exc).__name__
