"""The Log tab's worker: one log's `LogRunner`, on its own thread, with a Stop that answers at once.

Three things shape this file:

* **One stop token.** `start_log` makes the log's `threading.Event` before anything is opened; the
  connects cancel on it and the runner stops on it. `stop_log()` is called straight from the GUI thread
  and only sets it and closes the sockets tracked during a connect - so it works while the instruments
  are still being connected, when there is no row to interrupt and the worker thread is busy inside a
  `hello` that no amount of asking would release.
* **The thread is the log's.** `LogRunner.run()` occupies the worker's thread for the whole log, by
  design: the row cadence is the runner's own, and a GUI that stops painting must not slow it. Every way
  out - the row limit, a Stop, a startup failure, a write error - closes the connections and then emits
  exactly one `finished(reason)`.
* **Deliveries bounded by data, not by rate.** The worker keeps the newest row and at most
  `MAX_NOTICES` notices, plus a count of what it dropped, and wakes the GUI only when no wake-up is
  already outstanding. However long the GUI stalls - a modal dialog, a huge plot, a swapped-out laptop -
  at most one wake-up sits in its queue and what it finds there is one row and a hundred notices.
"""
from __future__ import annotations

import contextlib
import logging
import socket
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QMetaObject, QThread, Qt, Signal, Slot

from ..datalog.definition import LogDefinition
from ..datalog.runner import LogRunner, header_units, pc_now
from ..datalog.sources import FlukeSource, HantekSource
from ..datalog.writer import CsvLogWriter
from ..errors import DsoError
from ..instruments.fluke.f123 import Fluke123
from ..instruments.registry import HANTEK, load_instruments
from ..scope import Scope
from .library import Library

log = logging.getLogger("freescope.desk")

CLIENT = "FreeScope log"            # what the service's status calls this client
MAX_NOTICES = 100                   # the most a delivery may carry: the rest is counted, not kept
WAVEFORM_NAME = "log row {row} {instrument}"


@dataclass(frozen=True)
class LogState:
    """What the Log tab shows: the newest row, the notices it has not seen yet, and how many it missed."""

    rows: int
    row: dict | None                # the newest committed row: {"row", "time", "elapsed_s", "values"}
    notices: tuple[str, ...]        # oldest first, at most MAX_NOTICES of them
    dropped: int                    # notices this log published that the view never saw
    notice_events: int              # notices published in all: `dropped` + the ones handed over
    elapsed_s: float
    finished: str | None            # why the log ended (None while it runs)


@contextlib.contextmanager
def open_hantek(*, ident: str, port: str | None, kind: str, share: bool, name: str,
                cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
    """The scope, as a shared client: the log takes it for one row at a time and gives it back."""
    scope = Scope.open(kind=kind, share=share, name=name, cancel=cancel, on_socket=on_socket)
    try:
        yield HantekSource(scope, ident)
    finally:
        scope.close()


@contextlib.contextmanager
def open_fluke(*, ident: str, port: str | None, kind: str, share: bool, name: str,
               cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
    """A meter, on the port the instrument list gives it (ruling L3): its session ends through its
    client, which is the only way it is left at 1200 baud."""
    meter = Fluke123.connect(ident, kind=kind, share=share, name=name, expect_port=port,
                             cancel=cancel, on_socket=on_socket)
    try:
        yield FlukeSource(meter, ident)
    finally:
        meter.close()                 # through the client: the meter ends at 1200 baud


class LogWorker(QObject):
    """One log at a time: the instruments, the runner and the bounded view of what happened."""

    finished = Signal(str)          # why it ended, once, on every way out
    pending = Signal()              # a wake-up: there is something for the view to take

    def __init__(self, *, library: Library | None = None,
                 connect_hantek: Callable = open_hantek,
                 connect_fluke: Callable = open_fluke) -> None:
        super().__init__()
        self.library = library
        self._connect = {"dso2d15": connect_hantek, "fluke123": connect_fluke}
        self.qthread: QThread | None = None
        # the log's one stop token: the connects cancel on it and the runner stops on it
        self.stop_event = threading.Event()
        self._sockets: list[socket.socket] = []
        self._socket_lock = threading.Lock()
        # what the view has not taken yet, all under `_lock`: one row, and a bounded tail of notices
        self._lock = threading.Lock()
        self._row: dict | None = None
        self._notices: deque[str] = deque()
        self._dropped = 0
        self._notice_events = 0
        self._rows = 0
        self._elapsed_s = 0.0
        self._finished: str | None = None
        self._wake = False                       # a `pending()` the GUI has not answered
        self._logging = False
        self._definition: LogDefinition | None = None
        self._folder: Path | None = None

    # ---- the thread --------------------------------------------------------------------------------------

    def start(self) -> "LogWorker":
        """The thread the log runs on. It is the log's for as long as the log lasts."""
        if self.qthread is None:
            self.qthread = QThread()
            self.qthread.setObjectName("log-worker")
            self.moveToThread(self.qthread)
            self.qthread.start()
        return self

    def is_logging(self) -> bool:
        return self._logging

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        """Stop the log and end the thread; returns whether the thread stopped. The window that gets False
        keeps itself open (hidden) and asks again, exactly as it does for a stubborn meter thread."""
        self.stop_log()
        t = self.qthread
        if t is None or not t.isRunning():
            return True
        if QThread.currentThread() is t:
            t.quit()
            return True
        t.quit()
        return t.wait(int(timeout_s * 1000))

    # ---- starting and stopping ---------------------------------------------------------------------------

    def start_log(self, definition: LogDefinition, folder: str | Path) -> None:
        """Begin a log (from the GUI thread). The stop token is made here, before anything is opened, so
        `stop_log()` can cut short a connect as well as a row; the run is then queued onto this thread."""
        if self._logging:
            raise DsoError("a log is already running")
        self.stop_event = threading.Event()
        self._definition = definition
        self._folder = Path(folder)
        self._logging = True
        with self._lock:
            self._row, self._rows, self._elapsed_s = None, 0, 0.0
            self._notices.clear()
            self._dropped = self._notice_events = 0
            self._finished = None
            self._wake = False
        if self.qthread is None:
            self.start()
        QMetaObject.invokeMethod(self, "_run_log", Qt.QueuedConnection)

    def stop_log(self) -> None:
        """End the log. Safe from any thread and at any moment: it sets the stop token and closes the
        sockets of a connect that has not finished, which is how a blocked `hello` notices."""
        self.stop_event.set()
        with self._socket_lock:
            socks, self._sockets = self._sockets, []
        for sock in socks:
            for step in (lambda s=sock: s.shutdown(socket.SHUT_RDWR), lambda s=sock: s.close()):
                try:
                    step()
                except OSError:
                    pass

    def _track(self, sock: socket.socket) -> None:
        """Every socket of a connect, so `stop_log()` can end one that is still in progress."""
        with self._socket_lock:
            self._sockets.append(sock)

    # ---- the run -----------------------------------------------------------------------------------------

    @Slot()
    def _run_log(self) -> None:
        """The log, on this thread: open, run, close, report. One `finished`, whatever happened."""
        definition, folder = self._definition, self._folder
        reason = "stopped"
        if definition is None or folder is None:
            self._finish("failed to start")
            return
        try:
            with contextlib.ExitStack() as stack:
                sources = {}
                for ident, (model, port) in self._instruments(definition).items():
                    if self.stop_event.is_set():
                        break                       # a Stop is never followed by another instrument's work
                    connector = self._connect.get(model)
                    if connector is None:
                        raise DsoError(f"{ident} is a {model}: the Log tab cannot log it")
                    sources[ident] = stack.enter_context(connector(
                        ident=ident, port=port, kind="gui", share=True, name=CLIENT,
                        cancel=self.stop_event, on_socket=self._track))
                if self.stop_event.is_set():
                    raise _Cancelled()
                units = header_units(definition, sources)      # the models' tables: no instrument traffic
                writer = CsvLogWriter(folder, definition, sources, started=pc_now(), units=units)
                # From here the writer owns open files, so it gets a cleanup owner at once: if anything
                # between here and the run fails, the log is still finalized. `close` does nothing once the
                # runner has closed the log itself, so it is never closed twice.
                stack.callback(writer.close, "failed to start")
                runner = LogRunner(definition, sources, writer,
                                   save_capture=self._save_waveform(definition, writer),
                                   on_row=self._on_row, on_notice=self._on_notice)
                runner.stop_event = self.stop_event      # the same token the connects cancelled on
                reason = runner.run()
        except _Cancelled:
            reason = "stopped"
        except Exception as e:                    # noqa: BLE001 - the log ends, and says why, in the view
            reason = "stopped" if self.stop_event.is_set() else f"failed: {e}"
            self._notice(str(e) or type(e).__name__)
            log.warning("log: could not start: %s", e)
        self._finish(reason)

    def _finish(self, reason: str) -> None:
        """The log is over: its connections are closed (the `ExitStack` unwound), so say so, once."""
        self._logging = False
        with self._lock:
            self._finished = reason
        self.finished.emit(reason)

    def _instruments(self, definition: LogDefinition) -> dict[str, tuple[str, str | None]]:
        """Every instrument the readings name, as its model and the port the instrument list has for it."""
        try:
            registry = {config.id: (config.model, config.port) for config in load_instruments()}
        except Exception as e:                    # noqa: BLE001 - an unreadable list names no meters
            log.warning("log: the instrument list could not be read: %s", e)
            registry = {}
        wanted: dict[str, tuple[str, str | None]] = {}
        for ref in definition.readings:
            if ref.instrument in wanted:
                continue
            model, port = registry.get(ref.instrument, (None, None))
            if model is None:
                model = ref.instrument if ref.instrument in self._connect else (
                    HANTEK.model if ref.instrument == HANTEK.id else None)
                port = port or (HANTEK.port if ref.instrument == HANTEK.id else None)
            if model is None:
                raise DsoError(f"{ref.instrument} is not in the instrument list: "
                               f"freescope-cli instruments add")
            wanted[ref.instrument] = (model, port)
        return wanted

    # ---- what the log says, and how it reaches the view ----------------------------------------------------

    def _save_waveform(self, definition: LogDefinition, writer: CsvLogWriter):
        """The runner's save callback: the capture goes into the window's Library as part of this log's
        group, which is how the Library can say which log a waveform came from."""
        if self.library is None:
            return None
        group = {"id": writer.csv_path.stem, "started": writer.started.isoformat(timespec="seconds"),
                 "instruments": [ref.instrument for ref in definition.readings]}

        def save(capture, settings, instrument: str, row: int):
            """One waveform, in the Library as part of this log's group; the runner notes the file."""
            return self.library.save_capture(
                capture, name=f"{definition.name} row {row} {instrument}", settings=settings,
                client=CLIENT, group=group).npz
        return save

    def _on_row(self, row: dict) -> None:
        """A committed row: the view wants the newest one, and nothing else this row published."""
        values = {ref.column: value for ref, value in row["values"].items()}
        with self._lock:
            self._rows += 1
            self._elapsed_s = float(row["elapsed_s"])
            self._row = {"row": row["row"], "time": row["time"], "elapsed_s": row["elapsed_s"],
                         "values": values}
        self._wakeup()

    def _on_notice(self, kind: str, event: dict) -> None:
        """What the log said about a row, or about an instrument it could not reach."""
        self._notice(notice_text(kind, event))

    def _notice(self, text: str) -> None:
        with self._lock:
            self._notice_events += 1
            if len(self._notices) >= MAX_NOTICES:
                self._notices.popleft()
                self._dropped += 1
            self._notices.append(text)
        self._wakeup()

    def _wakeup(self) -> None:
        """Wake the view, unless a wake-up it has not answered is already on its way."""
        with self._lock:
            if self._wake:
                return
            self._wake = True
        self.pending.emit()

    def drain(self) -> None:
        """The view has taken what was there: another wake-up may now be sent."""
        with self._lock:
            self._wake = False

    def snapshot(self) -> LogState | None:
        """What the view shows, taken under the lock: at most one row and `MAX_NOTICES` notices, however
        long the view has been away. None before a log has started."""
        if self._definition is None:
            return None
        with self._lock:
            return LogState(rows=self._rows, row=self._row, notices=tuple(self._notices),
                            dropped=self._dropped, notice_events=self._notice_events,
                            elapsed_s=self._elapsed_s, finished=self._finished)


class _Cancelled(Exception):
    """The Stop arrived before the log could open its instruments: it is not a failure."""


def notice_text(kind: str, event: dict) -> str:
    """One of the log's notices, in the words the Log tab shows - the same shape the CLI prints."""
    where = f"row {event['row']} " if event.get("row") is not None else ""
    what = event.get("reading") or event.get("instrument") or ""
    if kind == "waveform":
        return f"waveform {where}-> {event.get('npz', '')}"
    if kind == "delay":
        return f"late {where}by {event.get('late_s', 0):.1f} s"
    if kind == "settings_change":
        return f"settings {where}{what}: {', '.join(sorted(event.get('after', {})))}"
    return f"warning {where}{what}: {event.get('reason', 'no reading')}"
