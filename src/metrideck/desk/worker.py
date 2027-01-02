"""ScopeWorker: the only code in MetriDeck that talks to the scope, on its own QThread.

Every slot runs on the worker thread (call them through queued signals); `cancel()`, `request_capture()`
and `shutdown()` may be called directly from any thread. The scope service's event stream arrives on a
foreign thread and is queued onto the worker thread before anything is computed from it. MetriDeck only
ever uses the scope through the service: it never owns USB itself.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from typing import Callable

from PySide6.QtCore import Q_ARG, QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot

from ..errors import DsoError, NoTrigger, Preempted, ScopeBusy, ScopeNotFound
from ..scope import PANEL_KEYS, Scope
from ..service import launch
from ..service.client import RemoteTransport
from ..service.endpoint import Endpoint, read_endpoint, service_dir
from ..service.launch import fetch_status
from ..service.protocol import PROTOCOL
from . import changes as ch
from . import status as st
from .status import StatusView

log = logging.getLogger("metrideck.desk")

LIVE_POINTS = 4000
_OUTAGE = ("lost connection to the scope service", "could not start the scope service",
           "the scope service did not start")


class Cancelled(Exception):
    """Raised from the capture progress callback after cancel(), so the library drains and restores."""


def is_outage(e: BaseException) -> bool:
    """The error says the service or the instrument is gone, not that what we asked was refused."""
    return isinstance(e, ScopeNotFound) or (isinstance(e, DsoError) and str(e).startswith(_OUTAGE))


def runs_on(thread: QThread | None) -> bool:
    """Whether the caller runs on `thread`, the one an object was moved to; None: it was never moved, so it lives on
    the GUI thread.

    Never ask the object itself (`QObject.thread()`). In PySide6 6.10.2 to 6.11.1 (6.12.1 is fine), an object on the
    GUI thread that was asked and is garbage collected later can take Qt's own main thread object with it, and the next
    event loop then crashes the program (tests/desk/test_main_thread_object.py)."""
    return QThread.isMainThread() if thread is None else QThread.currentThread() is thread


class ScopeWorker(QObject):
    status_changed = Signal(object)        # StatusView, the Hantek's place in the service's status
    service_status = Signal(object)        # the service's own status dict, every instrument (None: no service)
    settings_read = Signal(dict)
    diagnostic_error = Signal(str)
    capture_stage = Signal(str)            # fixed, non-sensitive capture phase
    progress = Signal(int, int)            # done bytes, total bytes (at most every PROGRESS_EVERY_S)
    live_frame = Signal(object, dict, int)
    captured = Signal(object, dict, bool)  # Capture, the settings at capture time (same hold), is it a Live frame
    failed = Signal(str)
    meter_failed = Signal(str)             # a frame for the Meters tab's Hantek tiles failed (not sent as `failed`)
    meter_skipped = Signal(int)            # no frame for those tiles at this memory depth (said on every poll)
    settings_failed = Signal(str)          # a settings change was refused (not a capture or Live failure)
    release_asked = Signal(bool)           # ask_release(): was a handler of the holder notified?
    busy = Signal(bool)
    released = Signal()                    # the scope taken by override() was let go
    capture_finished = Signal(bool, str)   # once per capture() call: ok, error text ("" when ok)
    live_state = Signal(bool, str)         # Live on: producing frames, or paused and why; (False, "") when off

    _event = Signal(int, object)           # (subscription generation, service event), from its thread
    _job_done = Signal(int)                # queued to itself: runs after the jobs already waiting
    _capture_request = Signal(object)      # a capture request, queued onto the worker thread

    LIVE_INTERVAL_MS = 500
    POLL_INTERVAL_MS = 2000                # status while not connected (never starts the service)
    PROBE_INTERVAL_S = 5.0                 # Live paused for a scope outage: one quiet reconnect probe this often
    PROGRESS_EVERY_S = 0.2
    OVERRIDE_KEEP_S = 60.0
    # the window is still in sight during these: what is not over by then, it hides for, and asks again every second
    SHUTDOWN_WAIT_MS = 1000                # an idle worker quits at once: this is only the margin
    SHUTDOWN_ABORT_WAIT_MS = 1000          # after the connection was cut (the service drains the transfer)
    SHUTDOWN_AGAIN_WAIT_MS = 100           # once that was in vain: the window asks again every second
    SHUTDOWN_STUCK_WAIT_MS = 500           # a worker that ignores the cut, as it is starting the service, say

    def __init__(self) -> None:
        super().__init__()
        self.me_pid = os.getpid()
        self.qthread: QThread | None = None
        self._scope: Scope | None = None
        self._gen = 0                       # bumped on every (dis)connect: stale events are ignored
        self._view: StatusView | None = None
        self._latest_status: dict | None = None   # the service's own status dict, every instrument
        self._outage: str | None = None     # "service" / "scope": reported, no slot has succeeded since
        self._stopping = threading.Event()  # shutdown(): run nothing more
        self._job_lock = threading.Lock()   # job id/kind/active and the cancel token change together
        self._job_id = 0
        self._job_kind = ""
        self._job_active = False
        self._cancel_token: tuple[int, str] | None = None   # (job id, kind) running when cancel() came
        self._pending_captures = 0          # capture requests queued on this thread, not started yet
        self._cancel_queued = False         # a cancel for a capture that is still queued
        self._live = False
        self._meter_live = False
        self.live_session = 0
        self._live_error: str | None = None
        self._live_shown: tuple[bool, str] = (False, "")
        self._job_error: str | None = None        # message of the last failed job (also when not reported)
        self._capturing = False
        self._override_held = False
        self._cleaned = False
        self._stuck = False                       # `shutdown()` has waited for the thread in vain
        self._others_since: float | None = None   # grant time of another holder seen since we last held
        self._last_read = float("-inf")           # wall time of our latest settings read (inside a hold)
        self._last_settings: dict | None = None
        self._settings_stale = True               # Live re-reads only after a connect, hand-over or apply
        self._probe_at: float | None = None       # monotonic time of the next reconnect probe (Live, scope down)
        self._live_timer: QTimer | None = None
        self._override_timer: QTimer | None = None
        self._poll_timer: QTimer | None = None
        self._event.connect(self._on_event, Qt.QueuedConnection)
        self._job_done.connect(self._clear_cancel, Qt.QueuedConnection)
        self._capture_request.connect(self.capture, Qt.QueuedConnection)

    # ---- thread ----------------------------------------------------------------------
    def start(self) -> "ScopeWorker":
        self.qthread = QThread()
        self.qthread.setObjectName("scope-worker")
        self.moveToThread(self.qthread)
        self.qthread.started.connect(self._on_started)
        self.qthread.start()
        return self

    @Slot()
    def _on_started(self) -> None:
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(self.LIVE_INTERVAL_MS)
        self._live_timer.timeout.connect(self._live_tick)
        self._override_timer = QTimer(self)
        self._override_timer.setSingleShot(True)
        self._override_timer.timeout.connect(self._release_override)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(self.POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()
        if self._live or self._meter_live:
            self._live_timer.start()
        self._poll()

    @Slot()
    def shutdown(self) -> bool:
        """Stop Live, release an override, close the connection and end the thread. Safe to call twice,
        from any thread; from another thread it waits for the worker thread to finish. False: it has not, and it
        must not outlive the window. Ask again later, which does not wait as long.

        The caller (the window) must never wait for a slow scope operation: a settings read takes ~25 s on
        the real scope and a deep transfer minutes. A running job is therefore cut like a capture: the
        connection is closed, the service finishes the abandoned transfer itself and the job fails at once.
        """
        self._stopping.set()                # read before `_capturing` (the worker sets them the other way)
        t = self.qthread
        if t is None or not t.isRunning():
            self._cleanup()
            return True
        if QThread.currentThread() is t:
            self._cleanup()
            t.quit()
            return True
        if self._stuck:
            return t.wait(self.SHUTDOWN_AGAIN_WAIT_MS)
        QMetaObject.invokeMethod(self, "_finish", Qt.QueuedConnection)
        if self._job_running():
            # never make the window wait for a (deep) transfer or a slow read: cut the connection now,
            # the service finishes the abandoned transfer itself when a client disconnects
            self._abort_transport()
            if not t.wait(self.SHUTDOWN_ABORT_WAIT_MS):
                # the worker is not talking to the scope (it may be starting the service): give it time
                log.warning("the scope worker did not stop after the connection was cut")
                if not t.wait(self.SHUTDOWN_STUCK_WAIT_MS):
                    log.warning("the scope worker thread did not stop")
                    self._stuck = True
            return not self._stuck
        if not t.wait(self.SHUTDOWN_WAIT_MS):
            log.warning("scope worker still busy after %d ms: closing its service connection",
                        self.SHUTDOWN_WAIT_MS)
            self._abort_transport()
            if not t.wait(self.SHUTDOWN_ABORT_WAIT_MS):
                log.warning("the scope worker thread did not stop")
                self._stuck = True
        return not self._stuck

    def _job_running(self) -> bool:
        """A job (a capture, a settings read, a change) is running on the worker thread."""
        with self._job_lock:
            return self._job_active or self._capturing

    def _abort_transport(self) -> None:
        sock = getattr(getattr(self._scope, "transport", None), "_sock", None)
        if sock is None:
            return
        for step in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                step()
            except OSError:
                pass

    @Slot()
    def _finish(self) -> None:
        self._cleanup()
        if self.qthread is not None:
            self.qthread.quit()

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._live = False
        self._meter_live = False
        if runs_on(self.qthread):
            for timer in (self._live_timer, self._override_timer, self._poll_timer):
                if timer is not None:
                    timer.stop()
        scope, self._scope = self._scope, None
        self._gen += 1
        if scope is not None:
            if self._override_held:
                try:
                    scope.transport.release()
                except Exception:  # noqa: BLE001 - closing anyway
                    pass
            try:
                scope.close()              # also ends the event subscription
            except Exception:  # noqa: BLE001
                pass
        self._override_held = False

    # ---- connection and status ---------------------------------------------------------
    def _ensure(self, ep: Endpoint | None = None) -> Scope:
        """The connection, made if needed. `ep`: connect to that running service only (never start one)."""
        if self._stopping.is_set():
            raise Cancelled()      # shut down: do not start a service or open a connection any more
        if self._scope is not None and self._view is not None and self._view.reason == st.SCOPE_DOWN:
            # the service lost USB (maybe through another client): start afresh, so the service reopens it
            self._drop()
        if self._scope is not None:
            return self._scope
        # not Scope.open: it falls back to opening USB directly, which MetriDeck must never do
        given = ep
        for attempt in range(1 if given is not None else 2):
            if given is None:
                try:
                    ep = launch.ensure_service()
                except (DsoError, OSError) as e:
                    log.warning("could not start the scope service: %s", e)
                    raise DsoError("could not start the scope service") from e
            try:
                # protocol 2: the status and the events then cover every instrument. A service that speaks
                # an older one answers its own way (the hello negotiates it), so this never needs a fallback.
                transport = RemoteTransport.connect(ep, name="MetriDeck", kind="gui", wait_s=5,
                                                    pid=self.me_pid, protocol=PROTOCOL)
                break
            except DsoError as e:       # the service may have idle-stopped since it was found: once more
                if given is None and attempt == 0 and str(e).startswith("lost connection to the scope service"):
                    continue
                raise
        scope = Scope(transport)
        try:
            self._gen += 1
            gen = self._gen
            scope.transport.subscribe(lambda ev: self._event.emit(gen, ev))
        except BaseException:
            try:
                scope.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        self._scope = scope
        self._settings_stale = True
        try:
            self._publish_status(scope.transport.status())   # every instrument, not only the Hantek's view
        except BaseException:  # noqa: BLE001 - the events and the next poll bring the status as well
            pass
        return scope

    @property
    def last_view(self) -> StatusView | None:
        """The most recent status view (the window reads it once after connecting its slots)."""
        return self._view

    @property
    def last_service_status(self) -> dict | None:
        """The most recent status dict from the service: `instruments` for every meter as well (None: no
        service, or one too old to say). Read it once, then follow `service_status`."""
        return self._latest_status

    def _publish_status(self, status: dict | None) -> None:
        """The service's own status, whenever it changes: a meter being taken changes no `StatusView`, and
        the instrument list and the meter panels still have to show it."""
        if status == self._latest_status:
            return
        self._latest_status = status
        self.service_status.emit(status)

    def _set_view(self, view: StatusView) -> None:
        if view != self._view:
            self._view = view
            self.status_changed.emit(view)

    def _fresh_view(self, scope: Scope) -> StatusView:
        self._set_view(st.view(scope.transport.status(), self.me_pid))
        return self._view

    @staticmethod
    def _service_endpoint(protocol: int = 1) -> tuple[Endpoint | None, dict | None]:
        """(endpoint, status) of the running service, or (None, None). Never starts it."""
        try:
            ep = read_endpoint(service_dir())
            status = fetch_status(ep, protocol=protocol) if ep is not None else None
        except Exception:  # noqa: BLE001 - no service is a status, not an error
            return None, None
        return (ep, status) if status is not None else (None, None)

    @Slot()
    def _poll(self) -> None:
        if self._cleaned:
            return
        if self._scope is not None:
            # connected: the event stream carries the status, but a quiet read every 2 s keeps it true
            try:
                self._publish_status(self._scope.transport.status())
            except BaseException:  # noqa: BLE001 - a lost connection reports itself
                pass
            return
        _, status = self._service_endpoint(protocol=PROTOCOL)
        self._set_view(st.view(status, self.me_pid))
        self._publish_status(status)
        if status is not None and self._outage == "service":
            self._outage = None         # the service is back: Live may reconnect
                                        # (a "scope" outage waits for the user: it would repeat)

    @Slot(int, object)
    def _on_event(self, gen: int, ev: dict) -> None:
        if gen != self._gen or self._cleaned:
            return
        kind = ev.get("event")
        if kind == "status":
            self._publish_status(ev.get("status"))
            view = st.view(ev.get("status"), self.me_pid)
            self._set_view(view)
            self._track_holder(view.holder)
        elif kind == "closed":
            self._lost("lost connection to the scope service", "service")

    def _track_holder(self, holder: dict | None) -> None:
        """After someone else held the scope, report fresh settings once MetriDeck holds it again."""
        if holder is None:
            return
        if not st.is_me(holder, self.me_pid):
            since = holder.get("since") or time.time()
            self._others_since = max(self._others_since or since, since)
            self._settings_stale = True
            return
        if self._others_since is None:
            return
        others, self._others_since = self._others_since, None
        locked = self._view is not None and self._view.settings_locked_by
        if self._last_settings is not None and (self._last_read > others or locked):
            # already read since the other let go, or a share client keeps using the scope (the next
            # explicit capture re-reads instead): keep what the panel already shows and its real timestamp
            return
        self._run(self._read, busy=False, quiet=True)    # in the background: never a message

    def _drop(self) -> None:
        scope, self._scope = self._scope, None
        self._gen += 1
        if self._override_held:             # the service ends our lock with the connection
            self._override_held = False
            if self._override_timer is not None:
                self._override_timer.stop()
            self.released.emit()
        if scope is not None:
            try:
                scope.close()
            except Exception:  # noqa: BLE001
                pass

    def _lost(self, msg: str, kind: str, quiet: bool = False) -> None:
        """Connection or scope gone: drop it (the next slot reconnects) and say so once per outage."""
        self._drop()
        down = None if kind == "service" else {"usb": "error", "holder": None, "clients": []}
        self._set_view(st.view(down, self.me_pid))
        if quiet or self._stopping.is_set() or self._outage is not None:
            return
        self._outage = kind
        self.diagnostic_error.emit("scope missing" if kind == "scope" else "service unavailable")
        self.failed.emit(msg)

    # ---- running a job ---------------------------------------------------------------
    def _run(self, fn: Callable[[], object], *, busy: bool = True, live: bool = False, quiet: bool = False,
             kind: str = "job"):
        """Run `fn` on this thread, turning every error into `failed` (`meter_failed` for a Meters poll). Returns
        its result (None on error)."""
        if self._cleaned or self._stopping.is_set():
            return None
        with self._job_lock:
            self._job_id += 1
            self._job_kind = "live" if live else kind
            self._job_active = True
            job = self._job_id
        if busy:
            self.busy.emit(True)
        self._job_error = None
        try:
            result = fn()
            self._outage = None
            if live:
                self._live_error = None
            return result
        except Exception as e:  # noqa: BLE001 - the worker thread must survive anything
            self._failure(e, live, quiet)
            return None
        finally:
            with self._job_lock:
                self._job_active = False
            if busy:
                self.busy.emit(False)
            # runs after every job already queued behind this one: a cancel() meant for the capture
            # waiting behind this job is not lost, and it can't reach a capture queued later
            self._job_done.emit(job)

    def _failure(self, e: Exception, live: bool, quiet: bool) -> None:
        if isinstance(e, Preempted):        # taken over for good: this client is finished
            self._drop()
            msg = str(e)
        elif is_outage(e):
            self._job_error = str(e)
            self._lost(str(e), "scope" if isinstance(e, ScopeNotFound) else "service", quiet)
            if live:
                self._set_live_state(False, st.SCOPE_DOWN if isinstance(e, ScopeNotFound) else st.SERVICE_DOWN)
            return
        elif isinstance(e, Cancelled):
            msg = "cancelled"
        elif live and isinstance(e, ScopeBusy):
            self._set_live_state(False, "waiting for the scope")
            return                          # Live just waits for its turn
        elif isinstance(e, (DsoError, ValueError, TypeError)):
            msg = str(e)
        else:
            log.exception("scope worker job failed")
            msg = f"{type(e).__name__}: {e}"
        self._job_error = msg
        if live:
            self._set_live_state(False, msg)
        if quiet or self._stopping.is_set():
            return
        if live:
            if msg == self._live_error:     # Live repeats every 500 ms: report a problem once
                return
            self._live_error = msg
        category = ("cancelled" if isinstance(e, Cancelled) else
                    "trigger" if isinstance(e, NoTrigger) else
                    "busy" if isinstance(e, ScopeBusy) else "other")
        self.diagnostic_error.emit(category)
        if live and self._meter_live:
            # the Meters tab polls the scope for its Hantek tiles (only while it is shown): it says so there, named
            # as the Hantek's, and a Waveforms settings read waiting behind this poll does not take it as its own
            self.meter_failed.emit(msg)
        else:
            self.failed.emit(msg)

    @Slot(int)
    def _clear_cancel(self, job: int) -> None:
        with self._job_lock:
            if self._cancel_token is not None and self._cancel_token[0] <= job:
                self._cancel_token = None

    def _cancelled(self, job: int) -> bool:
        """cancel() came during this capture, or during the non-capture job just before it."""
        if self._stopping.is_set():
            return True
        with self._job_lock:
            tok = self._cancel_token
        return tok is not None and (tok[0] == job or (tok[0] == job - 1 and tok[1] != "capture"))

    def _use_up_cancel(self, job: int) -> None:
        with self._job_lock:
            if self._cancel_token is not None and self._cancel_token[0] >= job - 1:
                self._cancel_token = None

    def _after_action(self) -> None:
        """A completed action ends an override's hold."""
        if self._override_held:
            self._release_override()

    def _settings(self, scope: Scope) -> dict:
        """A fresh settings read; it is always shown (once per read), also when the worker did it by itself."""
        self._last_read = time.time()
        self._last_settings = scope.settings(PANEL_KEYS)
        self._settings_stale = False
        self.settings_read.emit(self._last_settings)
        return self._last_settings

    def _read(self) -> bool:
        scope = self._ensure()
        with scope.transport.hold():
            self._settings(scope)
        return True

    # ---- slots -------------------------------------------------------------------------
    @Slot()
    def read_settings(self) -> None:
        if self._run(self._read):
            self._after_action()

    @Slot(object)
    def apply_settings(self, changes: dict) -> None:
        if self._run(lambda: self._apply(changes), kind="apply"):
            self._after_action()
        elif not self._stopping.is_set() and self._job_error:
            # the change was refused: the panel says so where the change was made (a capture or Live
            # failure must not be reported as a rejected change)
            self.settings_failed.emit(self._job_error)

    def _apply(self, changes: dict) -> bool:
        ch.validate(changes)
        scope = self._ensure()
        if self._stopping.is_set():
            return False
        with scope.transport.hold():
            locked = self._fresh_view(scope).settings_locked_by
            if locked:
                raise DsoError(f"settings locked by {locked}")
            self._settings_stale = True
            error = None
            try:
                for key, values in changes.items():
                    ch.apply_group(scope, key, values)
            except BaseException as e:
                error = e
                raise
            finally:                        # also after a partial failure: show what the scope has now
                try:
                    self._settings(scope)
                except Exception as e:  # noqa: BLE001
                    if error is None:
                        raise
                    log.warning("could not re-read the settings after a failed change: %s", e)
        return True

    @Slot(object)
    def request_capture(self, points: int | None = None) -> None:
        """Queue a capture on the worker thread. The GUI calls this directly (not through a signal) so
        the worker knows the request is waiting: a cancel that arrives before the capture starts reaches
        it instead of being dropped."""
        with self._job_lock:
            self._pending_captures += 1
        self._capture_request.emit(points)

    @Slot(object)
    def capture(self, points: int | None = None) -> None:
        """An explicit capture: `captured` (on success) and then `capture_finished`, exactly once, whatever
        happens - also when the failure itself is not reported again (a repeated outage)."""
        self._job_error = None
        ok = False
        with self._job_lock:
            self._pending_captures = max(0, self._pending_captures - 1)
            cancelled = self._cancel_queued     # a cancel that arrived while this capture was queued
            self._cancel_queued = False
        try:
            ok = bool(self._run(lambda: self._capture(points, cancelled=cancelled), kind="capture"))
            if ok:
                self._after_action()
        finally:
            self.capture_finished.emit(ok, "" if ok else (self._job_error or "cancelled"))

    def _capture(self, points: int | None, live: bool = False, cancelled: bool = False) -> bool:
        job = self._job_id
        live_session = self.live_session
        try:
            if not live and (cancelled or self._cancelled(job)):
                raise Cancelled()           # cancelled while it waited in the queue
            if not live:
                self.capture_stage.emit("connecting")
            scope = self._ensure()
            view = self._fresh_view(scope)
            if not live:
                self.capture_stage.emit("busy")
            if live and not view.can_use_scope:
                self._set_live_state(False, view.reason or view.text)
                return False
            self._capturing = True          # set before the check, so shutdown() sees one or the other
            if self._stopping.is_set():
                raise Cancelled()           # shut down while connecting: start no transfer
            def check_cancel():
                if self._stopping.is_set() or (not live and self._cancelled(job)):
                    raise Cancelled()

            with scope.transport.hold():
                check_cancel()
                depth = scope._depth() if (live or view.settings_locked_by) else None
                if live and self._live and depth != LIVE_POINTS:
                    self._set_live_state(False, f"memory depth is {depth} points, Live needs {LIVE_POINTS}")
                    if self._meter_live:
                        self.meter_skipped.emit(depth)
                    return False            # someone set another depth: Live waits
                if live and not self._live and depth is not None and depth > 40_000:
                    self.meter_skipped.emit(depth)
                    return False            # meter watch-deck polling never stalls on deep memory captures
                if view.settings_locked_by:
                    points = depth          # settings are locked: capture at the current depth
                # Keep the last panel readings for reference. A service hold prevents other clients from
                # changing them during a read, but cannot establish what the front panel or a frozen frame used.
                # Live never re-reads while a share client keeps the settings locked.
                reuse = self._last_settings is not None and (
                    not self._settings_stale or (live and view.settings_locked_by is not None))
                if not live and not reuse:
                    self.capture_stage.emit("settings")
                settings = self._last_settings if reuse else self._settings(scope)
                check_cancel()
                if not live:
                    self.capture_stage.emit("trigger")
                cap = scope.capture(points=points, progress=self._progress(job, live), check_cancel=check_cancel)
        finally:
            self._capturing = False
            if not live:
                self._use_up_cancel(job)    # a cancel is used up by the capture it was meant for
        if live and self._live:
            self._set_live_state(True, "")
            self.live_frame.emit(cap, settings, live_session)
        self.captured.emit(cap, settings, live)
        return True

    def _progress(self, job: int, live: bool) -> Callable[[int, int], None]:
        last = [float("-inf")]

        def report(done: int, total: int) -> None:
            if self._stopping.is_set() or (not live and self._cancelled(job)):
                raise Cancelled()
            now = time.monotonic()
            if not live and (done >= total or now - last[0] >= self.PROGRESS_EVERY_S):
                last[0] = now
                self.progress.emit(done, total)
        return report

    def cancel(self) -> None:
        """Abort the running capture, or the next one already queued behind the running job.

        Thread-safe: call it directly, not through a queued signal. Ignored while the worker is idle and
        no capture is waiting, and one that lands after a capture's transfer never reaches the next capture."""
        with self._job_lock:
            if self._job_active:
                self._cancel_token = (self._job_id, self._job_kind)
                if self._pending_captures and self._job_kind != "capture":
                    # also covers a capture queued behind two or more non-capture jobs
                    self._cancel_queued = True
            elif self._pending_captures:
                # the capture is still queued in this thread's event queue (the worker is idle): it is
                # cancelled when it starts, instead of running to the end and being saved
                self._cancel_queued = True

    def _set_live_state(self, running: bool, reason: str) -> None:
        state = (running, "" if running else reason) if self._live else (False, "")
        if state != self._live_shown:
            self._live_shown = state
            self.live_state.emit(*state)

    @Slot(bool, int)
    def set_live_session(self, on: bool, session: int) -> None:
        self.live_session = session
        self.set_live(on)

    @Slot(bool)
    def set_live(self, on: bool) -> None:
        was_streaming = self._live or self._meter_live
        self._live = bool(on)
        self._live_error = None
        self._probe_at = None
        if not self._live:
            self._set_live_state(False, "")
        self._sync_live_timer(was_streaming)

    @Slot(bool)
    def set_meter_live(self, on: bool) -> None:
        """Start/stop scope polling for Meters watch-deck Hantek tiles independently of Waveforms Live."""
        if not runs_on(self.qthread):
            QMetaObject.invokeMethod(self, "set_meter_live", Qt.QueuedConnection, Q_ARG(bool, bool(on)))
            return
        was_streaming = self._live or self._meter_live
        if on and not self._meter_live:
            self._live_error = None         # Meters polling starts again: a problem still there is said again
        self._meter_live = bool(on)
        self._probe_at = None
        self._sync_live_timer(was_streaming, immediate=True)

    def _sync_live_timer(self, was_streaming: bool, *, immediate: bool = False) -> None:
        streaming = self._live or self._meter_live
        if self._live_timer is not None:
            if streaming:
                self._live_timer.start()
                if immediate and not was_streaming:
                    QTimer.singleShot(0, self._live_tick)
            else:
                self._live_timer.stop()

    @Slot()
    def _live_tick(self) -> None:
        if not (self._live or self._meter_live) or self._capturing or self._cleaned:
            return
        if self._scope is None and self._outage is not None:
            # reported outage: the next user action (or the service coming back) ends it
            if self._outage == "scope" and self._probe_scope():
                return
            if self._outage != "scope":
                self._probe_at = None
            self._set_live_state(False, st.SCOPE_DOWN if self._outage == "scope" else st.SERVICE_DOWN)
            return
        if self._view is not None and self._view.reason == st.SCOPE_DOWN:
            # USB failed (maybe for another program): Live waits for the scope to come back rather than
            # reconnecting every tick; a Capture click reconnects at once, and a quiet probe every few seconds
            if self._probe_scope():
                return
            self._set_live_state(False, st.SERVICE_DOWN if self._outage == "service" else st.SCOPE_DOWN)
            return
        self._probe_at = None
        if self._run(lambda: self._capture(None, live=True), busy=False, live=True):
            self._after_action()

    def _probe_scope(self) -> bool:
        """Live is paused because the scope is not connected: at most every PROBE_INTERVAL_S try one cheap
        query through a fresh connection (only an operation makes the service reopen USB). Failures are quiet.
        True when the scope answered: Live resumes with its next tick.

        No probe while an override hold is active (dropping the connection would end it), and none that
        could start the service: if the user stopped it, this is a service outage until it is back."""
        if self._override_held:
            return False
        now = time.monotonic()
        if self._probe_at is None:
            self._probe_at = now + self.PROBE_INTERVAL_S
            return False
        if now < self._probe_at:
            return False
        self._probe_at = now + self.PROBE_INTERVAL_S
        ep, status = self._service_endpoint()
        if status is None:
            if self._scope is not None:
                self._drop()
            self._outage = "service"        # _poll clears it when the service is back
            self._probe_at = None
            self._set_view(st.view(None, self.me_pid))
            return False

        def probe() -> bool:
            if self._scope is not None:
                self._drop()                # a fresh connection, so the service reopens USB
            scope = self._ensure(ep)        # that service only: one stopped since the check stays stopped
            scope.transport.query("*IDN?")
            self._fresh_view(scope)
            return True
        if not self._run(probe, busy=False, live=True, quiet=True):
            if self._scope is None and self._outage is None and self._view is not None:
                if self._view.reason == st.SCOPE_DOWN:
                    self._outage = "scope"      # still the same outage (quiet): nothing more is announced
                elif self._view.reason == st.SERVICE_DOWN:
                    self._outage = "service"    # service stopped mid-probe: _poll clears it when it is back
                    self._probe_at = None
            return False
        self._probe_at = None
        return True

    @Slot()
    def ask_release(self) -> None:
        def ask() -> None:
            scope = self._ensure()
            self.release_asked.emit(bool(scope.transport.ask_release()))
        self._run(ask, busy=False)

    @Slot()
    def override(self) -> None:
        def take() -> None:
            if self._ensure().transport.override() is not None:
                self._override_held = True
                self._override_timer.start(int(self.OVERRIDE_KEEP_S * 1000))
                # a real hand-over, even if no status event showed the other holder: re-read once we hold
                self._others_since = time.time()
                self._settings_stale = True
        self._run(take)                     # not an action: the hold lasts until the next one (or the timer)

    @Slot()
    def _release_override(self) -> None:
        if not self._override_held:
            return
        self._override_held = False
        if self._override_timer is not None:
            self._override_timer.stop()
        if self._scope is not None:
            try:
                self._scope.transport.release()
            except DsoError as e:
                log.warning("releasing the scope after override failed: %s", e)
        self.released.emit()
