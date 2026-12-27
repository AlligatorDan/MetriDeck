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
from functools import partial
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QMetaObject, QThread, Qt, Signal, Slot

from ..datalog.definition import LogDefinition
from ..datalog.runner import LogRunner, Waveform, header_units, pc_now, with_the_names_known
from ..datalog.sources import (FlukeSource, HantekSource, IoSource, OpenLcrSource, ScpiProfileSource,
                               ScpiScopeSource)
from ..datalog.writer import CsvLogWriter
from ..drivers.loader import REGISTRY
from ..errors import DsoError
from ..instruments.fluke.f123 import Fluke123
from ..instruments.fluke.profiles import PROFILES
from ..instruments.models import get_model
from ..instruments.openlcr import OpenLCR
from ..instruments.registry import HANTEK, InstrumentConfig, find_instrument, load_instruments
from ..instruments.scpi_scopes import ScpiScopeBase
from ..scope import Scope
from ..service.protocol import is_cancelled
from . import io_worker
from .library import Library

log = logging.getLogger("metrideck.desk")

CLIENT = "MetriDeck log"            # what the service's status calls this client
MAX_NOTICES = 100                   # the most a delivery may carry: the rest is counted, not kept
WAVEFORM_NAME = "log row {row} {instrument}"
_STARTUP_ENDING = "failed to start"  # the log's own ending for a run that never reached a row: not a reason
                                     # to show instead of the failure that is being reported


@dataclass(frozen=True)
class LogState:
    """What the Log tab shows: the newest row, the notices it has not seen yet, and how many it missed."""

    rows: int
    row: dict | None                # the newest committed row: {"row", "time", "elapsed_s", "values", "words"}; the
                                    # words are the names of the values that have some
    notices: tuple[str, ...]        # oldest first, at most MAX_NOTICES of them
    dropped: int                    # notices that fell out of the queue since the view last looked
    notice_events: int              # notices this log has published in all: what the view missed is this
                                    # minus what it is holding
    elapsed_s: float
    finished: str | None            # why the log ended (None while it runs)


@contextlib.contextmanager
def open_hantek(*, ident: str, port: str | None, kind: str, share: bool, name: str,
                cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
    """The scope, as a shared client: the log takes it for one row at a time and gives it back.

    `service_only`: a log never holds the scope for itself. A service it cannot reach is the log's ending,
    said in words - not a reason to open USB outside the service, where the row-by-row sharing that lets
    everyone else use the scope stops working."""
    scope = Scope.open(kind=kind, share=share, name=name, cancel=cancel, on_socket=on_socket,
                       service_only=True)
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


@contextlib.contextmanager
def open_openlcr(*, ident: str, port: str | None, kind: str, share: bool, name: str,
                 cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
    """An OpenLCR meter through the service on the port the instrument list names."""
    meter = OpenLCR.connect(ident, kind=kind, share=share, name=name, expect_port=port,
                            cancel=cancel, on_socket=on_socket)
    try:
        yield OpenLcrSource(meter, ident)
    finally:
        meter.close()


@contextlib.contextmanager
def open_board(model: str, *, ident: str, port: str | None, kind: str, share: bool, name: str,
               cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
    """An I/O board. The log only looks: who controls the board, the I/O tab and it do not hinder each other."""
    del kind, share                                 # (always "gui", and always shared)
    client = io_worker.connect(InstrumentConfig(ident, model, port), start=True, name=name, cancel=cancel, on_socket=on_socket)
    with contextlib.closing(IoSource(client, ident)) as source:
        yield source


class LogWorker(QObject):
    """One log at a time: the instruments, the runner and the bounded view of what happened."""

    finished = Signal(str)          # why it ended, once, on every way out
    pending = Signal()              # a wake-up: there is something for the view to take

    def __init__(self, *, library: Library | None = None,
                 connect_hantek: Callable = open_hantek,
                 connect_fluke: Callable = open_fluke,
                 connect_openlcr: Callable = open_openlcr,
                 math_for: Callable[[str], list[dict]] | None = None) -> None:
        super().__init__()
        self.library = library
        self._math_for = math_for                  # an instrument's math setup, saved with its waveforms
        self._connect = {"dso2d15": connect_hantek, "fluke123": connect_fluke, "openlcr": connect_openlcr}
        self.qthread: QThread | None = None
        # the log's one stop token: the connects cancel on it and the runner stops on it
        self.stop_event = threading.Event()
        self._sockets: list[socket.socket] = []
        self._window: object | None = None         # the connect still opening, by its own token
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
        self._names: dict[str, dict[float, str]] = {}   # of a log's columns: what the numbers of named values mean
        self._folder: Path | None = None
        self._csv_path: Path | None = None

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

    @property
    def csv_path(self) -> Path | None:
        """The CSV file path written by the active or most recent log run, if one was created."""
        return self._csv_path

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
        self._csv_path = None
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
        sockets of a connect that has not finished, which is how a blocked `hello` notices. An instrument
        that is already connected is not touched: its own client ends that session.

        Detaching those sockets and shutting them down are one operation, under the lock the connect's
        handover needs: a connector that finishes while Stop has the list cannot have its client's fresh
        connection cut from under it, because the handover simply waits until Stop is done with it."""
        self.stop_event.set()
        with self._socket_lock:
            socks, self._sockets = self._sockets, []
            for sock in socks:
                self._close(sock)

    @staticmethod
    def _close(sock: socket.socket) -> None:
        """One socket, ended: shut down so a blocked read wakes, then closed."""
        for step in (lambda: sock.shutdown(socket.SHUT_RDWR), lambda: sock.close()):
            try:
                step()
            except OSError:
                pass

    def _track(self, window: object, sock: socket.socket) -> None:
        """A socket named by the callback of the connect whose window is open: `stop_log()`'s to close,
        because that connect is blocked on it. Which connect that is, is said by the window the callback
        carries, not by whether some connect happens to be opening: a callback from one that has returned
        - whatever Stop has done since, and however another instrument's window is open now - names a
        socket that belongs to that instrument's client, and is left alone. The window is asked about
        first, before anything is done on Stop's account, and the answer and the list are held under the
        same lock `stop_log()` closes under."""
        with self._socket_lock:
            if self._window is not window:
                return
            if self.stop_event.is_set():
                self._close(sock)
                return
            self._sockets.append(sock)

    @contextlib.contextmanager
    def _tracking(self, window: object):
        """The window in which one connect's sockets are the worker's to close: while its instrument is
        still being opened. Nothing is left in the list on the way out, and the window stops naming that
        connect, so neither a later Stop nor a callback of its own arriving late finds a socket of a connect
        that has already handed over its instrument."""
        with self._socket_lock:
            self._window = window
            self._sockets = []
        try:
            yield
        finally:
            with self._socket_lock:
                self._window = None
                self._sockets = []

    def _open(self, stack: contextlib.ExitStack, connector: Callable, **kw):
        """One instrument, opened for the log and put on its cleanup stack.

        Its sockets are the worker's to close only while the connect is running: once the source is handed
        over, the connection belongs to that instrument's client, and a Stop lets the read in flight finish
        and the client say its own goodbye rather than shutting the connection down under it. The callback
        handed to the connector is stamped with that window, so it can only ever speak for its own connect:
        one arriving late - while another instrument is being opened, or after - registers and closes
        nothing."""
        window = object()                                # this connect, for as long as it is opening
        kw["on_socket"] = _SocketTracker(self, window)
        with self._tracking(window):
            return stack.enter_context(connector(**kw))

    # ---- the run -----------------------------------------------------------------------------------------

    @Slot()
    def _run_log(self) -> None:
        """The log, on this thread: open, run, close, report. One `finished`, whatever happened.

        The completion is a `finally`, and the reason is settled before anything is said about it: a
        callback that raises past the runner (a Ctrl-C of its own, which no `except Exception` catches), or
        a report that cannot be written, must still leave the view told and the window no longer running."""
        definition, folder = self._definition, self._folder
        reason = "stopped"
        writer: CsvLogWriter | None = None
        try:
            try:
                if definition is None or folder is None:
                    raise DsoError("this log was never given a definition and a folder")
                with contextlib.ExitStack() as stack:
                    sources = {}
                    # Each instrument's sockets are the worker's to close only while its connect is running:
                    # `_open` tracks them for that while and hands them back to the client afterwards, so a
                    # Stop during a row lets the read finish and the client say its own goodbye.
                    reading_instruments = self._instruments(definition)
                    for ident, (model, port) in reading_instruments.items():
                        if self.stop_event.is_set():
                            break                       # a Stop is never followed by another instrument's work
                        connector = self._connector(model)
                        if connector is None:
                            raise DsoError(f"{ident} is a {model}: the Log tab cannot log it")
                        sources[ident] = self._open(
                            stack, connector, ident=ident, port=port, kind="gui", share=True, name=CLIENT,
                            cancel=self.stop_event)     # `_open` supplies this connect's own `on_socket`
                    capture_sources = {}
                    for ident, (model, port) in self._capture_instruments(definition, reading_instruments).items():
                        if self.stop_event.is_set():
                            break
                        connector = self._connector(model)
                        if connector is None:
                            raise DsoError(f"{ident} is a {model}: the Log tab cannot capture from it")
                        capture_sources[ident] = self._open(
                            stack, connector, ident=ident, port=port, kind="gui", share=True, name=CLIENT,
                            cancel=self.stop_event)
                    if self.stop_event.is_set():
                        raise _Cancelled()
                    definition = with_the_names_known(definition, sources)      # (before there is a file)
                    self._names = {ref.column: {float(n): word for word, n in source.places(ref.reading).items()}
                                   for ref in definition.readings if isinstance(source := sources[ref.instrument], IoSource)}
                    units = header_units(definition, sources)      # the models' tables: no instrument traffic
                    writer = CsvLogWriter(folder, definition, sources, started=pc_now(), units=units)
                    self._csv_path = writer.csv_path
                    # From here the writer owns open files, so it gets a cleanup owner at once: if anything
                    # between here and the run fails, the log is still finalized. `close` does nothing once the
                    # runner has closed the log itself, so it is never closed twice.
                    stack.callback(writer.close, _STARTUP_ENDING)
                    runner = LogRunner(definition, sources, writer,
                                       save_capture=self._save_waveform(definition, writer, capture_sources),
                                       on_row=self._on_row, on_notice=self._on_notice,
                                       capture_sources=capture_sources or None)
                    runner.stop_event = self.stop_event      # the same token the connects cancelled on
                    reason = runner.run()
            except _Cancelled:
                reason = "stopped"
            except BaseException as e:                # noqa: BLE001 - the log ends, and says why, in the view
                # The reason is settled before anything is said about it, and never from the exception's own
                # words until they have been asked for safely: describing a failure can raise something of its
                # own - even a Ctrl-C - and a log that was never stopped must not be left saying "stopped"
                # because its description went wrong on the way out.
                #
                # `stopped` is the word for a Stop and nothing else: this worker's own (above), or a connect's
                # goodbye to one. A failure that happened to arrive while a Stop was already set is a failure.
                #
                # What the log recorded about itself outranks what the exception looks like from here: the
                # runner closes the three files with its own reason first (a Ctrl-C ends a log as
                # `interrupted`, a failed write as `write error: …`), and a window saying `failed:
                # KeyboardInterrupt` beside a sidecar that says `interrupted` is one ending with two answers.
                described = False                     # True once the reason is this exception's own words
                if _was_stopped(e):
                    reason = "stopped"
                elif writer is not None and writer.stop_reason not in (None, _STARTUP_ENDING):
                    # what this log's own sidecar says it was - kept as published even when it is itself a
                    # failure (`failed: lost connection to …`): the exception is said in the notice instead
                    reason = writer.stop_reason
                else:
                    reason = f"failed: {type(e).__name__}"
                    described = True
                words = _in_words(e)                  # asked once, safely: it can raise nothing itself
                if described:
                    reason = f"failed: {words}"       # one message, for the notice, the warning and the reason
                self._notice(words)
                if writer is None:
                    log.warning("log: could not start: %s", words)
                elif writer.stop_reason is None and writer.ending not in (None, _STARTUP_ENDING):
                    # the run ended one way and its sidecar never got to say so: the files on disk are the
                    # last good ones, and this is the only place that ending is written down at all
                    log.warning("log: ended as %s, which its sidecar never got: %s", writer.ending, words)
                else:
                    log.warning("log: ended as %s: %s", reason, words)
        finally:
            self._finish(reason)                      # after the stack has unwound: closed, and told, once

    def _finish(self, reason: str) -> None:
        """The log is over: its connections are closed (the `ExitStack` unwound), so say so, once."""
        self._logging = False
        with self._lock:
            self._finished = reason
        self.finished.emit(reason)

    def _instruments(self, definition: LogDefinition) -> dict[str, tuple[str, str | None]]:
        """Every instrument the readings name, as the instrument list says it is, or as the running service
        reports it when the list cannot name it - the rule `metrideck log` uses, and the same lookup every
        entry point uses. The scope is always there and never in the file. A meter is reached through the
        service on the port it is configured on, so an instrument that neither the list nor the service has -
        or has without a serial port, or is not one this log can read - is a clear refusal, never a `hello`
        the service cannot check the port of (ruling L3). Nothing is written back: a meter the list refuses to
        hold (a Fluke 190 is `addable=False`) stays out of it."""
        try:
            configured = {config.id: config for config in load_instruments()}
        except Exception as e:                    # noqa: BLE001 - an unreadable list names no meters
            log.warning("log: the instrument list could not be read: %s", e)
            configured = {}
        wanted: dict[str, tuple[str, str | None]] = {}
        for ref in definition.readings:
            ident = ref.instrument
            if ident in wanted:
                continue
            if ident == HANTEK.id:
                wanted[ident] = (HANTEK.model, HANTEK.port)      # always there, never in the file
                continue
            config = configured.get(ident) or find_instrument(ident, configs=list(configured.values()))
            if config is None:
                desc = get_model(ident)
                model = ident if desc is not None and desc.addable else "<model>"
                raise DsoError(f"no instrument named {ident!r} "
                               f"(configured: {', '.join(configured) or 'none'}); "
                               f"metrideck instruments add {model} COMx")
            if self._connector(config.model) is None:
                desc = get_model(config.model)
                shown = desc.display_name if desc is not None else config.model
                raise DsoError(f"the log cannot read {ident} ({shown}): only the Hantek and a Fluke ScopeMeter")
            ep = config.endpoint
            if not ep:
                raise DsoError(f"{ident} has no serial port or address in the instrument list: metrideck "
                               f"instruments add {config.model} COMx")
            wanted[ident] = (config.model, ep)
        return wanted

    def _capture_instruments(self, definition: LogDefinition,
                             reading_instruments: dict[str, tuple[str, str | None]]) -> dict[str, tuple[str, str | None]]:
        """Extra capture-only instruments requested by cross-instrument correlation trigger rules."""
        if not definition.triggers:
            return {}
        try:
            configured = {config.id: config for config in load_instruments()}
        except Exception as e:  # noqa: BLE001
            log.warning("log: the instrument list could not be read: %s", e)
            configured = {}
        has_capturable = any(
            bool((d := get_model(model)) is not None and d.captures)
            for model, _port in reading_instruments.values()
        )
        extra: dict[str, tuple[str, str | None]] = {}
        for rule in definition.triggers:
            if rule.action not in ("capture", "both"):
                continue
            target = rule.capture_instrument
            if target is None:
                if has_capturable:
                    continue
                target = HANTEK.id
            if target in reading_instruments or target in extra:
                continue
            if target == HANTEK.id:
                extra[target] = (HANTEK.model, HANTEK.port)
                continue
            config = configured.get(target) or find_instrument(target, configs=list(configured.values()))
            if config is None:
                desc = get_model(target)
                model = target if desc is not None and desc.addable else "<model>"
                raise DsoError(f"no instrument named {target!r} "
                               f"(configured: {', '.join(configured) or 'none'}); "
                               f"metrideck instruments add {model} COMx")
            model_desc = get_model(config.model)
            if self._connector(config.model) is None or (model_desc is not None and not model_desc.captures):
                shown = model_desc.display_name if model_desc is not None else config.model
                raise DsoError(f"the log cannot capture from {target} ({shown})")
            ep = config.endpoint
            if not ep:
                raise DsoError(f"{target} has no serial port or address in the instrument list")
            extra[target] = (config.model, ep)
        return extra

    def _connector(self, model: str) -> Callable | None:
        """How this log opens that instrument. Every Fluke ScopeMeter shares the Fluke connector; OpenLCR
        uses its own connector; YAML/plugin SCPI profiles use ScpiProfileSource, I/O boards IoSource."""
        if model in self._connect:
            return self._connect[model]
        if model in PROFILES:
            return self._connect["fluke123"]
        registration = REGISTRY.get(model)
        if registration is not None and registration.io is not None:
            return partial(open_board, model)
        if registration is not None:
            @contextlib.contextmanager
            def _open_scpi(*, ident: str, port: str | None, kind: str, share: bool, name: str,
                           cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None):
                del kind, share, name, cancel, on_socket
                cfg = next((c for c in load_instruments() if c.id == ident), None)
                opts = cfg.options_dict if cfg is not None else {}
                use_fake = bool(getattr(self, "demo", False))
                driver = REGISTRY.open_driver(
                    model,
                    port,
                    fake=use_fake,
                    options=opts,
                    instrument_id=ident,
                )
                try:
                    yield ScpiScopeSource(driver, ident) if isinstance(driver, ScpiScopeBase) else ScpiProfileSource(driver, ident)
                finally:
                    driver.close()
            return _open_scpi
        return None

    # ---- what the log says, and how it reaches the view ----------------------------------------------------

    def _save_waveform(self, definition: LogDefinition, writer: CsvLogWriter,
                       capture_sources: dict | None = None):
        """The runner's save callback: the capture goes into the window's Library as part of this log's
        group, which is how the Library can say which log a waveform came from. What the Library could not
        write comes back with it, so the log's journal says what is missing."""
        if self.library is None:
            return None
        instruments = list(dict.fromkeys([*(ref.instrument for ref in definition.readings),
                                          *(capture_sources or ())]))
        group = {"id": writer.csv_path.stem, "started": writer.started.isoformat(timespec="seconds"),
                 "instruments": instruments,
                 # the writer's folder is resolved when the log is opened, so a `--out`-style folder named
                 # relative to some other program's working directory still says where this log really is
                 "log": str(writer.csv_path)}

        def save(capture, settings, instrument: str, row: int, trigger: dict | None = None):
            """One waveform, in the Library as part of this log's group; the runner notes the file, and the
            warning too when the Library had to keep the capture without its metadata."""
            notes = ""
            if isinstance(trigger, dict):
                label = trigger.get("label") or trigger.get("reading") or "trigger"
                rule = trigger.get("rule") or ""
                val = trigger.get("value")
                val_txt = f"value={val:g}" if isinstance(val, (int, float)) else ""
                parts = [p for p in (rule, val_txt) if p]
                notes = f"Correlated trigger: {label}" + (f" ({', '.join(parts)})" if parts else "")
            saved = self.library.save_capture(
                capture, name=f"{definition.name} row {row} {instrument}", notes=notes, settings=settings,
                client=CLIENT, group=group, math=self._math_of(instrument))
            return Waveform(saved.npz, saved.warning)
        return save

    def _math_of(self, instrument: str) -> list[dict] | None:
        """The math setup of the page that instrument belongs to; a log never fails over it."""
        if self._math_for is None:
            return None
        try:
            return self._math_for(instrument)
        except Exception:  # noqa: BLE001
            log.warning("could not read the math channels for %s", instrument, exc_info=True)
            return None

    def _on_row(self, row: dict) -> None:
        """A committed row: the view wants the newest one, and nothing else this row published."""
        values = {ref.column: value for ref, value in row["values"].items()}
        words = {column: self._names[column][value] for column, value in values.items()
                 if value in self._names.get(column, ())}
        with self._lock:
            self._rows += 1
            self._elapsed_s = float(row["elapsed_s"])
            self._row = {"row": row["row"], "time": row["time"], "elapsed_s": row["elapsed_s"],
                         "values": values, "words": words, "events": list(row.get("events", ()))}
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

    def take(self) -> LogState | None:
        """What the view has not seen yet: the newest row, the notices since the last look, and how many
        fell out of the queue between looks. The notices and that count are consumed, and the wake flag is
        cleared in the same locked operation - so a row or notice that arrives while the view is looking
        still gets its own wake-up instead of being cleared away with the flag. None before a log has
        started."""
        if self._definition is None:
            return None
        with self._lock:
            state = LogState(rows=self._rows, row=self._row, notices=tuple(self._notices),
                             dropped=self._dropped, notice_events=self._notice_events,
                             elapsed_s=self._elapsed_s, finished=self._finished)
            self._notices.clear()
            self._dropped = 0
            self._wake = False
        return state

    def snapshot(self) -> LogState | None:
        """What the view shows, taken under the lock and *without consuming anything*: a diagnostic look,
        or a test asking how far a log has got. At most one row and `MAX_NOTICES` notices, however long
        the view has been away. None before a log has started."""
        if self._definition is None:
            return None
        with self._lock:
            return LogState(rows=self._rows, row=self._row, notices=tuple(self._notices),
                            dropped=self._dropped, notice_events=self._notice_events,
                            elapsed_s=self._elapsed_s, finished=self._finished)


class _Cancelled(Exception):
    """The Stop arrived before the log could open its instruments: it is not a failure."""


class _SocketTracker:
    """One connect's `on_socket`, stamped with the window it was made for.

    A connector keeps this callback for as long as its client lives - and a client outlives its connect by
    the whole rest of a log - so the callback cannot be asked which connect it belongs to. It knows, and
    says so to `_track` with every socket, which is what lets the worker refuse a callback that outlived
    its own connect instead of taking over, or shutting down, a connection some client already owns."""

    def __init__(self, worker: LogWorker, window: object) -> None:
        self._worker = worker
        self.window = window                            # which connect this callback speaks for

    def __call__(self, sock: socket.socket) -> None:
        self._worker._track(self.window, sock)


def _was_stopped(e: BaseException) -> bool:
    """Whether this exception is a connect's `DsoError("cancelled")`: a Stop that reached the log while it
    was opening its instruments, which is how the log ends as stopped rather than as a failure. The asking is
    guarded because the rule is in the exception's words, and a failure that cannot be described must never be
    mistaken for a Stop - that is how a log nobody stopped once ended up saying "stopped"."""
    try:
        return is_cancelled(e)
    except BaseException:                             # noqa: BLE001 - a failure with no words to give
        return False


def _in_words(e: BaseException) -> str:
    """A failure in the words the Log tab shows. Some failures cannot be asked for their text; their kind
    is the next best thing, and a log that cannot be described still has to end and say so. Asking is done
    once and can raise nothing itself: a `__str__` that throws - even a KeyboardInterrupt of its own - is
    answered by the kind, not by a second failure on the way to the first one's report."""
    try:
        return str(e) or type(e).__name__
    except BaseException:                             # noqa: BLE001 - a failure with no words to give
        return type(e).__name__


def notice_text(kind: str, event: dict) -> str:
    """One of the log's notices, in the words the Log tab shows - the same shape the CLI prints."""
    where = f"row {event['row']} " if event.get("row") is not None else ""
    what = event.get("reading") or event.get("instrument") or ""
    if kind == "waveform":
        return f"waveform {where}-> {event.get('npz', '')}"
    if kind == "bookmark":
        desc = event.get("label") or event.get("rule") or event.get("reason") or "triggered"
        val = event.get("value")
        detail = f"{desc} (value={val:g})" if isinstance(val, (int, float)) else str(desc)
        return f"bookmark {where}{what}: {detail}"
    if kind == "delay":
        return f"late {where}by {event.get('late_s', 0):.1f} s"
    if kind == "settings_change":
        return f"settings {where}{what}: {', '.join(sorted(event.get('after', {})))}"
    return f"warning {where}{what}: {event.get('reason', 'no reading')}"
