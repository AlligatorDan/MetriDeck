"""FlukeWorker: one Fluke panel's meter, on its own QThread.

The pattern is `ScopeWorker`'s: every slot runs on the worker thread (call them through queued signals) and
every result comes back as a signal, because nothing in the desk may wait for a meter - its screen takes
about 20 s to transfer and a deep capture longer than that. The meter is reached only through the service,
as a `share` client, so another program's command always fits between ours, and with the port the registry
has for this instrument, so a panel can never work on a meter it does not show.
"""
from __future__ import annotations

import logging
import socket
import threading
from typing import Callable

from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, QTimer, Signal, SignalInstance, Slot

from ..errors import DsoError, FlukeRejected, Preempted, ScopeBusy
from ..instruments.fluke import Fluke123
from ..instruments.registry import load_instruments
from .worker import Cancelled, ScopeWorker, is_outage

log = logging.getLogger("freescope.desk")

POLL_MIN_MS = 50                     # a readings poll may not spin

# A meter's slot says this when the service it belongs to is going away (`service/slots.py`). Like the shared
# outage rule of `ScopeWorker`, it means: the connection is finished, the next call makes a new one.
SLOT_STOPPING = "the FreeScope service is stopping"

# What the meter wants before it will give up a waveform, which its acknowledge alone does not say. It is
# the one refusal a panel can do something about without reading the manual.
WAVEFORM_HINT = ". Enable the Channel A voltage waveform and use a timebase outside Roll mode."


# Record-only keys kept in saved capture metadata, never shown in the live panel's Settings table.
_RECORD_ONLY_KEYS = frozenset({
    "Instrument", "Fluke identity", "Serial port",
    "Fluke first sample (s from trigger)", "Fluke waveform clock",
    "Channel 1 label", "Channel 2 label",
})


def _panel_settings(settings: dict) -> dict[str, str]:
    """Extract the meter's decoded settings from a capture's combined settings dict."""
    return {str(k): str(v) for k, v in settings.items()
            if k not in _RECORD_ONLY_KEYS and not str(k).startswith(":")}


def _waveform_input(command: str) -> str | None:
    parts = command.split()
    if len(parts) == 2 and parts[0] == "QW":
        if parts[1] in ("10", "11"):
            return "A"
        if parts[1] in ("20", "21"):
            return "B"
    return None


def _explain(e: Exception) -> str:
    """Plain sentence first when the meter refuses a waveform query, keeping the meter's own words."""
    if isinstance(e, FlukeRejected) and e.command.startswith("QW") and e.ack == 2:
        letter = _waveform_input(e.command)
        if letter is not None:
            return (f"The meter refused to send input {letter}'s waveform. Check that {letter} is on and "
                    f"showing a voltage waveform, and that the timebase is not in Roll mode. ({e})")
        return (f"The meter refused to send the waveform. Check that the input is on and "
                f"showing a voltage waveform, and that the timebase is not in Roll mode. ({e})")
    return str(e)


class FlukeWorker(QObject):
    """The meter of one instrument id. `connect` is how it is reached (`Fluke123.connect`, or a test's own)."""

    busy = Signal(bool)
    failed = Signal(str)
    identity = Signal(str)
    settings = Signal(dict)                  # the meter's settings, as its panel shows them
    setup_block = Signal(object)             # the raw setup block (Plan 1 `SetupBlock`)
    readings = Signal(dict)
    clock = Signal(object)                   # the meter's own clock, as a datetime
    captured = Signal(object, dict, object)  # Capture, the settings at that moment, the caller's tag
    capture_skipped = Signal(object, str)    # the tag, and why the meter was not free in time
    capture_failed = Signal(object, str)     # the tag, and what the meter said when it refused the capture
    screenshot_saved = Signal(str)
    setup_saved = Signal(str)
    done = Signal(str)                       # one action the panel asked for is finished
    released = Signal()                      # a meter taken by override() was let go again

    ACTIONS = ("auto_set", "default_setup", "reset", "arm", "force_trigger", "clear_memory", "power_off")

    def __init__(self, instrument_id: str, *, connect: Callable[..., Fluke123] = Fluke123.connect) -> None:
        super().__init__()
        self.instrument_id = instrument_id
        self.qthread: QThread | None = None
        self._connect = connect
        self._meter: Fluke123 | None = None
        self._cancel = threading.Event()     # the connect's cancel token: set by shutdown()
        self._stopping = threading.Event()   # run nothing more
        self._sockets: list[socket.socket] = []
        self._socket_lock = threading.Lock()  # shutdown() closes these from the GUI thread
        self._cleaned = False
        self._job_seq = 0
        self._outage: str | None = None      # reported once: the service or the meter link is gone
        self._override_held = False
        self._override_job = 0               # the action that took the meter; the next one lets it go
        self._override_timer: QTimer | None = None
        self._poll_timer: QTimer | None = None

    # ---- thread ----------------------------------------------------------------------
    def start(self) -> "FlukeWorker":
        self.qthread = QThread()
        self.qthread.setObjectName(f"fluke-worker-{self.instrument_id}")
        self.moveToThread(self.qthread)
        self.qthread.started.connect(self._on_started)
        self.qthread.start()
        return self

    @Slot()
    def _on_started(self) -> None:
        self._override_timer = QTimer(self)
        self._override_timer.setSingleShot(True)
        self._override_timer.timeout.connect(self._release_override)
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_tick)

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        """Stop accepting work, cut short whatever is running and end the thread; returns whether the
        thread stopped. Called from the GUI thread, which must never wait for a meter: a screen transfer
        takes 20 s, so a blocked call is aborted instead. The window that gets False keeps itself open
        (hidden) and tries again until it is True."""
        self._stopping.set()                # from here on `_emit` drops every result
        t = self.qthread
        if t is None or not t.isRunning():
            self._cleanup()
            return True
        if QThread.currentThread() is t:
            self._cleanup()
            t.quit()
            return True
        # Cut the connection whatever is running, without asking the worker thread: a blocked call need not
        # belong to a job at all - `_release_override()` waits for the meter off the override timer, and a
        # connect in progress is not one either - and `abort()`/`close()` do nothing when the link is idle.
        self._abort()
        QMetaObject.invokeMethod(self, "_finish", Qt.QueuedConnection)
        return t.wait(int(timeout_s * 1000))

    def _abort(self) -> None:
        """Cut the meter off from the GUI thread. `cancel` makes a connect that has not reached a socket yet
        refuse to start the next stage; every socket of this worker - discovery, the protocol-2 probe and
        `hello` - is closed, which is also how a connect that is half way through notices it; and an
        established link is closed without a `bye`, so the service finishes the transaction itself."""
        self._cancel.set()
        with self._socket_lock:
            socks, self._sockets = self._sockets, []
        for sock in socks:
            for step in (lambda s=sock: s.shutdown(socket.SHUT_RDWR), lambda s=sock: s.close()):
                try:
                    step()
                except OSError:
                    pass
        meter = self._meter
        if meter is not None:
            meter.abort()

    @Slot()
    def _finish(self) -> None:
        self._cleanup()
        self.thread().quit()

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if QThread.currentThread() is self.thread():
            for timer in (self._poll_timer, self._override_timer):
                if timer is not None:
                    timer.stop()
        self._override_held = False
        meter, self._meter = self._meter, None
        if meter is not None:
            try:
                meter.close()               # lets go of the meter as well
            except Exception:  # noqa: BLE001 - closing anyway
                pass

    # ---- the meter --------------------------------------------------------------------
    def _ensure(self) -> Fluke123:
        """The meter, connected on first use and again after a lost connection. Nothing here is sent to it:
        a connection only says who we are and which instrument we want."""
        if self._stopping.is_set():
            raise Cancelled()               # shut down: open no connection any more
        if self._meter is not None:
            return self._meter
        self._meter = self._connect(
            self.instrument_id, name="FreeScope", kind="gui", share=True,
            expect_port=self._configured_port(), cancel=self._cancel,
            on_socket=self._track, on_wait=self._waiting)
        return self._meter

    def _configured_port(self) -> str | None:
        """The serial port this program's instrument list has for the meter. The service refuses a hello
        whose port is not the one its slot has, so no command of this panel can reach another meter."""
        for config in load_instruments():
            if config.id == self.instrument_id:
                return config.port
        return None                         # removed from the list while the panel was open: its own slot decides

    def _track(self, sock: socket.socket) -> None:
        """Every socket of a connect, so `shutdown()` can close one that is still in progress."""
        with self._socket_lock:
            self._sockets.append(sock)

    def _waiting(self, holder: dict | None) -> None:
        """The service says another program is working with this meter and we are queued behind it."""
        if holder is None:
            log.warning("%s: waiting for the meter to come free…", self.instrument_id)
            return
        log.warning("%s: waiting for %s (PID %s) to finish with the meter…", self.instrument_id,
                    holder.get("name", "?"), holder.get("pid", "?"))

    def _drop(self) -> None:
        """The connection is gone (service stopped, or our hold was taken): the next call connects again."""
        self._override_held = False
        if self._override_timer is not None:
            self._override_timer.stop()
        meter, self._meter = self._meter, None
        if meter is not None:
            try:
                meter.close()
            except Exception:  # noqa: BLE001 - it is already gone
                pass

    # ---- results --------------------------------------------------------------------------
    def _emit(self, signal: SignalInstance, *args: object) -> None:
        """One result for the panel, dropped once `shutdown()` has begun: a call that was cut short, or one
        that answers anyway after the window started closing, must not reach a panel that is going away."""
        if self._stopping.is_set():
            return
        signal.emit(*args)

    # ---- running a job ----------------------------------------------------------------
    def _run(self, fn: Callable[[], object], *, name: str = "", busy: bool = True) -> object:
        """Run `fn` on this thread, turning every error into `failed`. A meter being busy or refusing one
        command never ends the thread: the panel stays open and the next action works."""
        if self._cleaned or self._stopping.is_set():
            return None
        self._job_seq += 1
        job = self._job_seq
        if busy:
            self._emit(self.busy, True)
        try:
            result = fn()
            self._outage = None
            if name:
                self._emit(self.done, name)
            return result
        except Exception as e:  # noqa: BLE001 - the worker thread must survive anything
            self._failure(e)
            return None
        finally:
            if busy:
                self._emit(self.busy, False)
            # an override is for one action: this job was the action it was granted for, or the next one
            if self._override_held and job != self._override_job:
                self._release_override()

    def _failure(self, e: Exception) -> None:
        if isinstance(e, Cancelled) or self._stopping.is_set():
            return                          # the worker is closing: nothing to report, and no retry
        if isinstance(e, Preempted):        # another FreeScope took the meter for good
            self._drop()
            self._emit(self.failed, str(e))
            return
        if is_outage(e) or str(e).startswith(SLOT_STOPPING):
            self._drop()                    # the next call reconnects to the service
            if self._outage is None:
                self._outage = str(e)
                self._emit(self.failed, str(e))
            return
        if isinstance(e, (DsoError, ValueError, TypeError)):
            self._emit(self.failed, _explain(e))
            return
        log.exception("fluke worker job failed")
        self._emit(self.failed, f"{type(e).__name__}: {e}")

    # ---- what the panel asks for -------------------------------------------------------
    @Slot()
    def refresh(self) -> None:
        """Read what the panel shows: what meter this is, its settings, its numbers and its own clock. The
        clock belongs here too: without it the panel's clock label stays "not read yet" on a meter that is
        answering perfectly, and its "Sync meter clock" bar never appears."""
        def act() -> None:
            meter = self._ensure()
            self._emit(self.identity, meter.identity)
            self._emit(self.settings, meter.settings())
            self._emit(self.readings, meter.readings())
            self._emit(self.clock, meter.clock())
        self._run(act, name="refresh")

    @Slot()
    def read_setup(self) -> None:
        """The meter's whole setup, as the block that `load_setup` writes back."""
        def act() -> None:
            self._emit(self.setup_block, self._ensure().setup())
        self._run(act, name="read_setup")

    @Slot(str, bool, object, object)
    def capture(self, channels: str, minmax: bool, tag: object = None,
                hold_wait_s: float | None = None) -> None:
        """The traces of `channels` ("A", "B" or "AB"; `minmax` the min/max pairs of a deep record).

        With `hold_wait_s` the whole capture is one hold of the meter: if it is not free within that time
        nothing is asked of it and the request is answered with `capture_skipped` - it is not started later,
        when the meter happens to come free."""
        def act() -> None:
            wait_s = None if hold_wait_s is None else float(hold_wait_s)
            try:
                # connecting is part of the capture: a link that cannot be made answers the request too,
                # even when the outage behind it has already been reported and is not said again
                meter = self._ensure()
                with meter.hold(wait_s=wait_s):
                    capture, settings = meter.capture(channels, minmax=bool(minmax))
            except ScopeBusy as e:
                self._emit(self.capture_skipped, tag, str(e))
                return
            except Cancelled:
                raise                          # the worker is closing: its panel already knows
            except Exception as e:             # the meter refused: a tagged request hears what it refused,
                if tag is not None:            # the Capture all cannot wait on a bare `failed`
                    self._emit(self.capture_failed, tag, _explain(e))
                raise
            self._emit(self.captured, capture, settings, tag)
            panel_settings = _panel_settings(settings)
            if panel_settings:
                self._emit(self.settings, panel_settings)    # decoded meter settings from the same hold
        self._run(act, name="capture")

    @Slot(str)
    def run_action(self, name: str) -> None:
        """One of the meter's own actions (the panel offers them as buttons)."""
        if self._stopping.is_set():
            return
        if name not in self.ACTIONS:
            self._emit(self.failed, f"{name} is not an action the meter panel offers")
            return

        def act() -> None:
            getattr(self._ensure(), name)()
        self._run(act, name=name)

    @Slot(bool)
    def set_keypad(self, locked: bool) -> None:
        """Lock or unlock the meter's front-panel keys. Its own buttons are what a locked panel gives back
        to the person standing at it; FreeScope keeps talking to it either way."""
        def act() -> None:
            self._ensure().keypad(bool(locked))
        self._run(act, name="keypad")

    @Slot(int)
    def store_setup(self, register: int) -> None:
        def act() -> None:
            self._ensure().store_setup(int(register))
        self._run(act, name="store_setup")

    @Slot(int)
    def recall_setup(self, register: int) -> None:
        def act() -> None:
            self._ensure().recall_setup(int(register))
        self._run(act, name="recall_setup")

    @Slot(str)
    def save_setup(self, path: str) -> None:
        def act() -> None:
            self._emit(self.setup_saved, str(self._ensure().save_setup(path)))
        self._run(act, name="save_setup")

    @Slot(str)
    def load_setup(self, path: str) -> None:
        """Program a setup block saved by `save_setup` into the meter."""
        def act() -> None:
            self._ensure().load_setup(path)
        self._run(act, name="load_setup")

    @Slot(str)
    def save_screenshot(self, path: str) -> None:
        def act() -> None:
            self._emit(self.screenshot_saved, str(self._ensure().save_screenshot(path)))
        self._run(act, name="save_screenshot")

    @Slot()
    def sync_clock(self) -> None:
        """Set the meter's clock from this PC and read it back: the panel shows what the meter says now."""
        def act() -> None:
            meter = self._ensure()
            meter.sync_clock()
            self._emit(self.clock, meter.clock())
        self._run(act, name="sync_clock")

    @Slot(float)
    def poll_readings(self, interval_s: float) -> None:
        """Emit the numbers every `interval_s` until `stop_polling()`. Each read takes its own turn at the
        meter, so another program's command always fits in, and a poll never says "busy"."""
        if self._poll_timer is not None:
            self._poll_timer.start(max(POLL_MIN_MS, int(float(interval_s) * 1000)))

    @Slot()
    def stop_polling(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()

    @Slot()
    def _poll_tick(self) -> None:
        def act() -> None:
            self._emit(self.readings, self._ensure().readings())
        self._run(act, busy=False)

    # ---- the meter another program is holding -------------------------------------------
    @Slot()
    def ask_release(self) -> None:
        """Ask the meter's holder to let go. Needs no access to the meter, so it works while it is held."""
        def act() -> None:
            if not self._ensure().ask_release():
                log.info("%s: its holder does not listen for a release request", self.instrument_id)
        self._run(act, name="ask_release")

    @Slot()
    def override(self) -> None:
        """Take the meter from whoever holds it (the desk's Override). It never queues for the meter and
        reads nothing from it, so it works on a worker that has never connected."""
        def act() -> None:
            revoked = self._ensure().override()
            self._override_held = True
            self._override_job = self._job_seq
            if revoked is not None:
                log.info("%s: override took the meter from %s (PID %s)", self.instrument_id,
                         revoked.get("name", "?"), revoked.get("pid", "?"))
            if self._override_timer is not None:      # the same hold FreeScope keeps the scope for
                self._override_timer.start(int(ScopeWorker.OVERRIDE_KEEP_S * 1000))
        self._run(act, name="override")

    @Slot()
    def _release_override(self) -> None:
        """Let go of a meter taken by `override()`: its action is over, or `OVERRIDE_KEEP_S` has passed.
        Nothing when the worker is closing: `shutdown()` has already cut the link, and `_cleanup` lets go of
        the meter, so the blocking call here must not be made then."""
        if self._stopping.is_set() or not self._override_held:
            return
        self._override_held = False
        if self._override_timer is not None:
            self._override_timer.stop()
        meter = self._meter
        if meter is not None:
            try:
                meter.release()
            except Exception:  # noqa: BLE001 - the connection going with it is just as good
                pass
        self._emit(self.released)
