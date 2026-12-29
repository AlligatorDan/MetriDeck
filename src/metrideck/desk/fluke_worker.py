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
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, QTimer, Signal, SignalInstance, Slot

from ..datalog.trend import save_trend_log
from ..errors import DisplayChanged, DsoError, FlukeRejected, Preempted, ProtocolError, RecordingWouldStop, ScopeBusy
from ..instruments.fluke import Fluke123
from ..instruments.fluke.backups import setup_backup_dir
from ..instruments.fluke.profiles import PROFILES
from ..instruments.fluke.scopemeter import PHASE_RECALLED
from ..instruments.fluke.setup_map_123 import active_channels
from ..instruments.fluke.setup_map_199c import AUTO_BLOCKER_MESSAGE, AUTO_OFF_REGISTER_199C
from ..instruments.fluke.writable import SetReadbackError
from ..instruments.models import MODELS
from ..instruments.registry import InstrumentConfig, find_instrument, normalize_port
from .worker import Cancelled, ScopeWorker, is_outage

log = logging.getLogger("metrideck.desk")

POLL_MIN_MS = 50                     # a readings poll may not spin
LIVE_INTERVAL_MS = 150               # delay after a live waveform frame before requesting the next one
LIVE_RETRY_MS = 1500                 # retry delay while live waveform streaming is paused or errored
LIVE_SETUP_REFRESH_S = 5.0           # how often Live re-reads QS (~2.4 s on 190-202) instead of reusing cached setup
# While a readings poll runs, how often a meter whose readings carry no unit of their own re-reads the setup that
# names them (a 123: `QM <no>` is a bare number, and the function - V DC, Hz, duty... - is node 12 / 22 of its
# setup). The first tick of every poll reads it for any model with a decoded setup, so the watch deck knows the
# units and active functions from the start; the repeat catches a function changed on the meter's own keys. A value
# that has more than doubled or halved since may be one of another function: then the setup is read before the value
# is shown, though not more often than every POLL_JUMP_REFRESH_S.
POLL_SETTINGS_REFRESH_S = 5.0
POLL_JUMP_REFRESH_S = 1.0

# What the panel shows instead of readings while a 199C's TrendPlot records: its `QM` would end the recording
# (`FlukeProfile.queries_stop_recording`), so the numbers wait for the recording to stop, or for a download the
# person has said may stop it.
READINGS_PAUSED = "Readings paused: TrendPlot is recording, and reading would stop it"
# What the panel says when the meter moved its displays twice while one Refresh read them (`DisplayChanged`): the
# readings it already shows stay, marked as not this Refresh's, and asking again is the answer.
READINGS_STALE = "The meter's display changed during the read; Refresh again"
# The same for the settings: a 199C's `QS` is a question its recording would stop too (ruling P17), so the settings
# wait while it records, and the panel says so in place of the table.
SETTINGS_PAUSED = "Settings paused: TrendPlot is recording, and reading would stop it"

# A meter's slot says this when the service it belongs to is going away (`service/slots.py`). Like the shared
# outage rule of `ScopeWorker`, it means: the connection is finished, the next call makes a new one.
SLOT_STOPPING = "the MetriDeck service is stopping"

# Record-only keys kept in saved capture metadata, never shown in the live panel's Settings table.
_RECORD_ONLY_KEYS = frozenset({
    "Instrument", "Fluke identity", "Serial port", "Fluke recalled register", "Fluke capture",
    "Fluke setup backup",
    "Fluke first sample (s from trigger)", "Fluke waveform clock",
    "Channel 1 label", "Channel 2 label",
})


def _panel_settings(settings: dict) -> dict[str, str]:
    """Extract the meter's decoded settings from a capture's combined settings dict."""
    return {str(k): str(v) for k, v in settings.items() if not _record_only_key(k)}


def _record_only_key(key: object) -> bool:
    """A capture-settings key the live panel's Settings table never shows: the meter's name and identity,
    its clock and sampling, and the label of any input - a four-input meter labels four of them."""
    name = str(key)
    return (name in _RECORD_ONLY_KEYS or name.startswith(":")
            or (name.startswith("Channel ") and name.endswith(" label")))


def _recalled_note(e: BaseException) -> str:
    """What a Recall & capture that failed after its `RS` left behind: the recalled setup on the meter, and the
    backup of the one it had (`FlukeScopeMeter.recall_and_capture`)."""
    register = getattr(e, "recalled", None)
    if register is None:
        return ""
    backup = getattr(e, "backup", None)
    kept = f"; the setup it had is in {backup}" if backup is not None else ""
    return f" (the meter now has setup register {register}, recalled before the capture failed{kept})"


def _leaves_auto(meter) -> bool:
    """A 199C: the desk takes it out of AUTO itself for a write, by recalling `AUTO_OFF_REGISTER_199C`."""
    return getattr(getattr(meter, "profile", None), "setup_map", None) == "199c"


def _way_out(meter) -> dict:
    """The keyword a write on this meter is given so that AUTO does not refuse it (none for other models)."""
    return {"auto_off_register": AUTO_OFF_REGISTER_199C} if _leaves_auto(meter) else {}


def display_held(meter) -> bool | None:
    """Whether the meter says its own display is held, or None when it did not answer the question. A
    refused or garbled status word is advisory, exactly as the CLI's `_note_held` says: it claims nothing."""
    try:
        return bool(meter.status().display_held)
    except ProtocolError:
        return None


def _trend_recording(meter) -> bool:
    """Whether the meter says its TrendPlot is recording. A refused or garbled probe says nothing either way,
    so it is read as no: an earlier yes can no longer be trusted to offer a download, and the rest of the
    Refresh - readings, clock, HOLD - still comes. A lost or timed-out connection is not advisory."""
    try:
        return bool(meter.trend_active())
    except ProtocolError:
        return False


def _recording_now(meter, *, unknown: bool = False) -> bool:
    """Whether the meter says its TrendPlot is recording now (IS bit 4, a 199C). IS is the only question asked of
    a 199C that does not end a recording, so this is the one answer a Refresh or a download may take. A refused or
    garbled status word says nothing: `unknown` is its answer then (a download asks; a Refresh reads on)."""
    try:
        return bool(meter.status().recording)
    except ProtocolError:
        return unknown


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
    if isinstance(e, ScopeBusy):
        if e.holder:
            name = e.holder.get("name", "Another program")
            pid = e.holder.get("pid")
            who = f"{name} (PID {pid})" if pid is not None else str(name)
            return f"{who} still has the meter"
        return "Another program still has the meter"
    if isinstance(e, FlukeRejected) and e.command.startswith("QW") and e.ack == 2:
        letter = _waveform_input(e.command)
        if letter is not None:
            return (f"The meter refused to send input {letter}'s waveform. Check that {letter} is on and "
                    f"showing a voltage waveform, and that the timebase is not in Roll mode. ({e})")
        return (f"The meter refused to send the waveform. Check that the input is on and "
                f"showing a voltage waveform, and that the timebase is not in Roll mode. ({e})")
    return str(e)


def _write_reason(e: Exception) -> str:
    """The exception's own words in a write's terminal outcome: the worker's plain sentence for the errors
    it explains, the message itself for everything else, and a closing sentence when nothing is left to
    say (an empty `Cancelled`, say)."""
    if isinstance(e, (DsoError, ValueError, TypeError)):
        return _explain(e)
    return str(e) or "the worker is closing"


def _write_outcome(e: Exception) -> str:
    """A failed setup write's outcome in words, by `_write_failure`'s one rule (R7-7, R7-15): without the backup
    the driver attaches once it is written, nothing was sent ("the write was not sent: ..."); with it, the
    meter's definite answers keep their own words and every other outcome is uncertain and says so. A write
    that recalled a setup register to leave a 199C's AUTO before it failed says that too (its phase), and
    the backup's path is named whenever the text does not already name it."""
    backup = getattr(e, "backup", None)
    reason = _write_reason(e)
    if backup is None:
        return f"the write was not sent: {reason}"
    if isinstance(e, (FlukeRejected, SetReadbackError, RecordingWouldStop)):
        text = reason                       # the meter answered definitely: keep its own words
    else:
        text = reason if "uncertain" in reason else f"the write outcome is uncertain: {reason}"
        if getattr(e, "phase", None) == PHASE_RECALLED:
            text += (" (it had already recalled the setup register that takes the meter out of AUTO, so the "
                     "meter may now have that register's setup)")
    if str(backup) not in text:             # I4: the path, not the word "backup", decides
        text = f"{text}; backup: {backup}"
    return text


def _with_backup(text: str, e: BaseException) -> str:
    """`text`, the failure of `e`, naming the setup backup `e` carries (one the driver attached after writing
    it), unless the text already names that path (`set_settings` wraps its own link failures with
    "; backup: <path>", `SetReadbackError` names it, and so does `_recalled_note`). Only a path the driver
    attached is said: the takeover and outage classes keep their exact messages for classification."""
    backup = getattr(e, "backup", None)
    if backup is not None and str(backup) not in text:
        return f"{text}; backup: {backup}"
    return text


class _FlukeControl(QObject):
    """Holder-management requests (`ask_release`, `override`) on a separate thread and service
    connection, so they never queue behind ordinary meter I/O."""

    override_timeout = Signal(int)

    def __init__(self, owner: "FlukeWorker") -> None:
        super().__init__()
        self._owner = owner
        self._override_timer_gen = 0

    @Slot()
    def on_started(self) -> None:
        self._owner._init_ctrl_timers(self)

    @Slot()
    def ask_release(self) -> None:
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "ask_release", Qt.QueuedConnection)
            return
        self._owner._do_ask_release()

    @Slot()
    def override(self) -> None:
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "override", Qt.QueuedConnection)
            return
        self._owner._do_override()

    def start_override_timer(self, gen: int, timeout_ms: int) -> None:
        timer = self._owner._override_timer
        if timer is None:
            return
        with self._owner._state_lock:
            if not self._owner._override_held or gen != self._owner._override_gen:
                return
            self._override_timer_gen = gen
        timer.start(timeout_ms)

    @Slot(int)
    def stop_override_timer(self, gen: int) -> None:
        with self._owner._state_lock:
            if gen != self._owner._override_gen:
                return
        if self._owner._override_timer is not None:
            self._owner._override_timer.stop()

    @Slot()
    def on_override_timeout(self) -> None:
        gen = self._override_timer_gen
        with self._owner._state_lock:
            if not self._owner._override_held or gen != self._owner._override_gen:
                return
        self.override_timeout.emit(gen)

    @Slot()
    def finish(self) -> None:
        self._owner._cleanup_ctrl()
        self.thread().quit()


def _jumped(before: float | None, now: float | None) -> bool:
    """More than doubled or halved, another sign, or there now and not before (or the other way round)."""
    if before is None or now is None:
        return before is not now
    return before != now and not (before * now > 0 and 0.5 <= abs(now / before) <= 2.0)


class FlukeWorker(QObject):
    """The meter of one instrument config. `connect` is how it is reached (`Fluke123.connect`, or a test's own)."""

    ACQUIRE_WAIT_S = 5.0

    busy = Signal(bool)
    writing = Signal(bool)                   # a `set_settings` job runs (ruling R7-5): the write's own flag,
                                             # never the generic `busy`. R7-8: it may stay for other listeners,
                                             # but the panel dispatches writes on their ids, never on this
    failed = Signal(str)
    identity = Signal(str)
    settings = Signal(object)                # the meter's settings, as its panel shows them
    setup_block = Signal(object)             # the raw setup block (Plan 1 `SetupBlock`)
    readings = Signal(dict)
    reading_info = Signal(dict)              # for a meter that names its readings by slot: {name: (source, unit)}
    held = Signal(bool)                      # the meter's own display HOLD, as its status word says it
    replay_state = Signal(int, int)          # a Replay meter's buffer: the screens it holds, the one shown (0 live)
    clock = Signal(object)                   # the meter's own clock, as a datetime
    captured = Signal(object, dict, object)  # Capture, the settings at that moment, the caller's tag
    live_frame = Signal(object, dict, int)   # Capture, settings, session id (continuous Live waveform stream)
    live_state = Signal(bool, str)           # (running, pause/error reason) for the Live button
    capture_skipped = Signal(object, str)    # the tag, and why the meter was not free in time
    capture_failed = Signal(object, str)     # the tag, and what the meter said when it refused the capture
    trend = Signal(bool)                     # whether the meter says its TrendPlot is recording: a model
                                             # that decodes no setup (a Fluke 190 Series II) answers that
                                             # question itself, on each Refresh (review I1)
    readings_paused = Signal(str)            # the readings wait: a 199C's TrendPlot is recording (`READINGS_PAUSED`)
    readings_stale = Signal(str)             # the meter's display changed during the read: the readings the panel has
                                             # stay, marked stale (`READINGS_STALE`); the Refresh goes on
    readings_failed = Signal()               # the readings did not come (an error, not a pause or a display change):
                                             # the panel marks the numbers it has stale. Only readings say this
    settings_paused = Signal(str)            # the settings wait the same way (`SETTINGS_PAUSED`)
    download_needs_consent = Signal(str, str)  # a 199C's download would end a recording: the channels and folder,
                                               # which the panel asks the person about before it sends them on
    screenshot_saved = Signal(str)
    setup_saved = Signal(str)
    memory_registers = Signal(object)        # list[MemoryRegister] of occupied stored memory registers
    trend_log_saved = Signal(str)            # the CSV of a TrendPlot recording saved as a log
    trend_log_ended = Signal()               # saved, failed or never begun: that download is over
    trend_log_notice = Signal(str)           # what the meter's clock has to say about that log's times
    done = Signal(str)                       # one action the panel asked for is finished
    released = Signal()                      # a meter taken by override() was let go again
    writable = Signal(dict)                  # name -> the choices the form may pick, on each Refresh for a
                                             # model with a writable table (`{}` for one without)
    settings_written = Signal(dict, str, int)   # the settings read back after `set_settings`, the backup path
                                                # and the write's id (ruling R7-8)
    settings_write_failed = Signal(str, int, object)    # the terminal outcome of a failed `set_settings` (rulings R7-7,
                                                # R7-8): the message, the write's id and - for a read-back mismatch -
                                                # {"settings": [names], "readback": {name: decoded value}}, else None;
                                                # said once per write, an aborted or never-sent write included
    write_blocked = Signal(str)              # why writes are refused now ("" when they are allowed), on Refresh
    reading_slots = Signal(dict)             # decoded display slots {R1: (source, kind) | None, ...} for 199C
    reading_configured = Signal(str, str, dict, str)    # slot, measurement label, read-back settings, backup path
    reading_config_failed = Signal(str, str)            # slot, human explanation when configuring a reading fails
    auto_left = Signal(int)                  # a write found a 199C in AUTO and left it by recalling this register first

    _release_timer_stop = Signal(int)

    ACTIONS = ("auto_set", "default_setup", "reset", "arm", "force_trigger", "clear_memory", "power_off")

    def __init__(self, instrument: InstrumentConfig | str, *, port: str | None = None,
                 captures_dir: Path | None = None,
                 connect: Callable[..., Fluke123] = Fluke123.connect) -> None:
        super().__init__()
        if isinstance(instrument, InstrumentConfig):
            self.config = instrument
            self.instrument_id = instrument.id
            raw_port = port if port is not None else instrument.port
        else:
            # the port this worker may work on: the one it was handed, otherwise the one the instrument list
            # (or, for a model the list cannot hold - a Fluke 190 is one - the running service's report) has
            # for it, otherwise none. A port handed over means no lookup: that is how a meter named on the
            # command line is opened, and asking a service about it would be a question nobody asked.
            self.instrument_id = str(instrument)
            found = None if port is not None else find_instrument(self.instrument_id)
            raw_port = port if port is not None else (found.port if found is not None else None)
            self.config = InstrumentConfig(
                self.instrument_id, found.model if found is not None else "fluke123",
                normalize_port(raw_port) if raw_port else None)
        self._expect_port: str | None = normalize_port(raw_port) if raw_port else None
        # where the setup backups of `set_settings` go: under the desk config's captures folder, named by
        # this instrument's id (`backups.setup_backup_dir`, the same path the CLI's `fluke set` uses).
        # None (a worker built without a config) simply says a write needs one.
        self._captures_dir = Path(captures_dir) if captures_dir is not None else None
        # what this meter is, from the model list: it decides whether a refresh asks for the 123's decoded
        # setup at all (a Series II refuses that question), and which inputs a Capture all means here
        self.model = MODELS[self.config.model]
        # A 199C's TrendPlot is stopped by any QM or QW: its recording is asked of IS alone, its readings wait
        # while it records (`READINGS_PAUSED`), and a download asks before it may end one.
        self._profile = PROFILES.get(self.config.model)
        self._stops_recording = self._profile is not None and self._profile.queries_stop_recording
        self.qthread: QThread | None = None
        self._ctrl_thread: QThread | None = None
        self._ctrl = _FlukeControl(self)
        self.ask_release = self._ctrl.ask_release
        self.override = self._ctrl.override
        self._connect = connect
        self._meter: Fluke123 | None = None
        self._ctrl_meter: Fluke123 | None = None
        self._state_lock = threading.Lock()
        self._cancel = threading.Event()     # the connect's cancel token: set by shutdown()
        self._stopping = threading.Event()   # run nothing more
        self._sockets: list[socket.socket] = []
        self._socket_lock = threading.Lock()  # shutdown() closes these from the GUI thread
        self._cleaned = False
        self._job_seq = 0
        self._outage: str | None = None      # reported once: the service or the meter link is gone
        self._override_held = False
        self._override_meter: Fluke123 | None = None
        self._override_gen = 0               # generation per override grant; stops/timeouts match only current
        self._override_job = 0               # the action that took the meter; the next one lets it go
        self._consent_pending = False        # a download's "end the recording?" question is open (ruling I2)
        self._waiting_for_lock = False
        self._overridden_wait = False
        self._override_timer: QTimer | None = None
        self._poll_timer: QTimer | None = None
        self._polling = False
        self._poll_interval_ms = POLL_MIN_MS
        self._live_timer: QTimer | None = None
        self._live = False
        self._live_raw_setup = None
        self._live_session = 0
        self._live_shown: tuple[bool, str] = (False, "")
        self._live_error: str | None = None
        self._live_raw_setup: bytes | None = None
        self._live_settings: dict[str, str] = {}
        self._live_setup_at = 0.0
        # when the next poll tick also reads the setup (monotonic seconds; None: never during this poll)
        self._poll_settings_next: float | None = None
        self._poll_settings_at = 0.0         # the last setup read of a poll, and the numbers that came with it
        self._poll_numbers: dict[str, float | None] | None = None
        self._poll_identity_due = False      # the first tick of a poll says what meter it is (cached: no traffic)
        # a 123's readings are bare numbers whose unit is the function its setup names
        self._units_from_setup = self._profile is not None and self._profile.setup_map == "123"

    # ---- thread ----------------------------------------------------------------------
    def start(self) -> "FlukeWorker":
        self.qthread = QThread()
        self.qthread.setObjectName(f"fluke-worker-{self.instrument_id}")
        self.moveToThread(self.qthread)
        self.qthread.started.connect(self._on_started)

        self._ctrl_thread = QThread()
        self._ctrl_thread.setObjectName(f"fluke-ctrl-{self.instrument_id}")
        self._ctrl.moveToThread(self._ctrl_thread)
        self._ctrl_thread.started.connect(self._ctrl.on_started)

        self.qthread.start()
        self._ctrl_thread.start()
        return self

    @Slot()
    def _on_started(self) -> None:
        self._poll_timer = QTimer(self)
        self._poll_timer.setSingleShot(True)
        self._poll_timer.timeout.connect(self._poll_tick)
        self._live_timer = QTimer(self)
        self._live_timer.setSingleShot(True)
        self._live_timer.timeout.connect(self._live_tick)

    def _init_ctrl_timers(self, parent: QObject) -> None:
        self._override_timer = QTimer(parent)
        self._override_timer.setSingleShot(True)
        self._override_timer.timeout.connect(self._ctrl.on_override_timeout)
        self._ctrl.override_timeout.connect(self._on_override_timeout)
        self._release_timer_stop.connect(self._ctrl.stop_override_timer)

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        """Stop accepting work, cut short whatever is running and end the thread; returns whether the
        thread stopped. Called from the GUI thread, which must never wait for a meter: a screen transfer
        takes 20 s, so a blocked call is aborted instead. The window that gets False keeps itself open
        (hidden) and tries again until it is True."""
        self._stopping.set()                # from here on `_emit` drops every result
        t = self.qthread
        ct = self._ctrl_thread
        if (t is None or not t.isRunning()) and (ct is None or not ct.isRunning()):
            self._cleanup()
            self._cleanup_ctrl()
            return True
        if QThread.currentThread() is t:
            self._cleanup()
            t.quit()
            return True
        # Cut the connection whatever is running, without asking the worker thread: a blocked call need not
        # belong to a job at all - `_release_override()` waits for the meter off the override timer, and a
        # connect in progress is not one either - and `abort()`/`close()` do nothing when the link is idle.
        self._abort()
        if t is not None and t.isRunning():
            QMetaObject.invokeMethod(self, "_finish", Qt.QueuedConnection)
        if ct is not None and ct.isRunning() and self._ctrl is not None:
            QMetaObject.invokeMethod(self._ctrl, "finish", Qt.QueuedConnection)
        deadline = int(timeout_s * 1000)
        ok_main = True if t is None or not t.isRunning() else t.wait(deadline)
        ok_ctrl = True if ct is None or not ct.isRunning() else ct.wait(deadline)
        return ok_main and ok_ctrl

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
        with self._state_lock:
            meters: list[Fluke123] = []
            for m in (self._meter, self._ctrl_meter, self._override_meter):
                if m is not None and m not in meters:
                    meters.append(m)
        for meter in meters:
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
            if self._poll_timer is not None:
                self._poll_timer.stop()
            if self._live_timer is not None:
                self._live_timer.stop()
        self._live = False
        self._live_raw_setup = None
        with self._state_lock:
            meter, self._meter = self._meter, None
            if meter is not None and meter is self._override_meter:
                self._override_held = False
                self._override_meter = None
            leftover = None
            if self._ctrl_meter is None and self._override_meter is not None:
                leftover, self._override_meter = self._override_meter, None
                self._override_held = False
        for m in (meter, leftover):
            if m is not None:
                try:
                    m.close()               # lets go of the meter as well
                except Exception:  # noqa: BLE001 - closing anyway
                    pass

    def _cleanup_ctrl(self) -> None:
        if self._ctrl is not None and QThread.currentThread() is self._ctrl.thread():
            if self._override_timer is not None:
                self._override_timer.stop()
        with self._state_lock:
            ctrl_meter, self._ctrl_meter = self._ctrl_meter, None
            if ctrl_meter is not None and ctrl_meter is self._override_meter:
                self._override_held = False
                self._override_meter = None
            leftover = None
            if self._meter is None and self._override_meter is not None:
                leftover, self._override_meter = self._override_meter, None
                self._override_held = False
        for m in (ctrl_meter, leftover):
            if m is not None:
                try:
                    m.close()
                except Exception:  # noqa: BLE001 - closing anyway
                    pass

    # ---- the meter --------------------------------------------------------------------
    def _connect_meter(self) -> Fluke123:
        return self._connect(
            self.instrument_id, name="MetriDeck", kind="gui", share=True, wait_s=self.ACQUIRE_WAIT_S,
            expect_port=self._configured_port(), cancel=self._cancel,
            on_socket=self._track, on_wait=self._waiting)

    def _ensure(self) -> Fluke123:
        """The meter, connected on first use and again after a lost connection. Nothing here is sent to it:
        a connection only says who we are and which instrument we want."""
        if self._stopping.is_set():
            raise Cancelled()               # shut down: open no connection any more
        old = None
        with self._state_lock:
            if (self._override_held and self._ctrl_meter is not None
                    and self._ctrl_meter is self._override_meter):
                # Adopt the connection holding the override so our next action runs under that hold.
                old, self._meter, self._ctrl_meter = self._meter, self._ctrl_meter, None
            if self._meter is not None:
                meter = self._meter
            else:
                meter = None
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        if meter is not None:
            return meter
        connected = self._connect_meter()
        with self._state_lock:
            if self._stopping.is_set():
                try:
                    connected.close()
                except Exception:  # noqa: BLE001
                    pass
                raise Cancelled()
            self._meter = connected
            return connected

    def _ensure_ctrl(self) -> Fluke123:
        if self._stopping.is_set():
            raise Cancelled()
        with self._state_lock:
            if self._ctrl_meter is not None:
                return self._ctrl_meter
        connected = self._connect_meter()
        with self._state_lock:
            if self._stopping.is_set():
                try:
                    connected.close()
                except Exception:  # noqa: BLE001
                    pass
                raise Cancelled()
            self._ctrl_meter = connected
            return connected

    def _configured_port(self) -> str | None:
        """The immutable serial port this panel and worker were created for."""
        return self._expect_port

    def _track(self, sock: socket.socket) -> None:
        """Every socket of a connect, so `shutdown()` can close one that is still in progress."""
        with self._socket_lock:
            self._sockets.append(sock)

    def _waiting(self, holder: dict | None) -> None:
        """The service says another program is working with this meter and we are queued behind it."""
        if QThread.currentThread() is self.qthread:
            with self._state_lock:
                self._waiting_for_lock = True
        if holder is None:
            log.warning("%s: waiting for the meter to come free…", self.instrument_id)
            return
        log.warning("%s: waiting for %s (PID %s) to finish with the meter…", self.instrument_id,
                    holder.get("name", "?"), holder.get("pid", "?"))

    def _drop(self) -> None:
        """The connection is gone (service stopped, or our hold was taken): the next call connects again."""
        with self._state_lock:
            self._waiting_for_lock = False
            meter, self._meter = self._meter, None
            clear_override = meter is not None and meter is self._override_meter
            if clear_override:
                clear_gen = self._override_gen
                self._override_held = False
                self._override_meter = None
        if clear_override and self._override_timer is not None:
            self._release_timer_stop.emit(clear_gen)
        if meter is not None:
            try:
                meter.close()
            except Exception:  # noqa: BLE001 - it is already gone
                pass

    def _drop_ctrl(self) -> None:
        with self._state_lock:
            meter, self._ctrl_meter = self._ctrl_meter, None
            clear_override = meter is not None and meter is self._override_meter
            if clear_override:
                clear_gen = self._override_gen
                self._override_held = False
                self._override_meter = None
        if clear_override and self._override_timer is not None:
            if QThread.currentThread() is self._override_timer.thread():
                self._ctrl.stop_override_timer(clear_gen)
            else:
                self._release_timer_stop.emit(clear_gen)
        if meter is not None:
            try:
                meter.close()
            except Exception:  # noqa: BLE001
                pass

    # ---- results --------------------------------------------------------------------------
    def _emit(self, signal: SignalInstance, *args: object) -> None:
        """One result for the panel, dropped once `shutdown()` has begun: a call that was cut short, or one
        that answers anyway after the window started closing, must not reach a panel that is going away."""
        if self._stopping.is_set():
            return
        signal.emit(*args)

    # ---- running a job ----------------------------------------------------------------
    def _run(self, fn: Callable[[], object], *, name: str = "", busy: bool = True,
             write: bool = False, write_id: int | None = None) -> object:
        """Run `fn` on this thread, turning every error into `failed`. A meter being busy or refusing one
        command never ends the thread: the panel stays open and the next action works.

        `write` marks the job as a settings write (ruling R7-5): it says `writing` instead of the generic
        `busy`, and its failure is the write's own terminal outcome on `settings_write_failed` (rulings
        R7-7, R7-8), with the takeover and outage recovery `_failure` would run, on the original exception.
        `write_id` is the write's id (R7-8): every terminal outcome of the write carries it, including one
        from a job that never ran."""
        if self._cleaned or self._stopping.is_set():
            if write:
                # R7-11: terminal write outcomes are never suppressed, even during shutdown.
                self.settings_write_failed.emit(
                    "the write was not sent: the worker is closing", write_id, None)
            return None
        self._job_seq += 1
        job = self._job_seq
        if write:
            self._emit(self.writing, True)
        elif busy:
            self._emit(self.busy, True)
        try:
            result = fn()
            self._outage = None
            if name:
                self._emit(self.done, name)
            return result
        except Exception as e:  # noqa: BLE001 - the worker thread must survive anything
            if write:
                self._write_failure(e, write_id)
            else:
                self._failure(e)
            return None
        finally:
            with self._state_lock:
                self._waiting_for_lock = False
                # While the consent question is open the override is kept for the download it was taken for (ruling I2):
                # no other job, a poll tick included, lets it go. The decision is taken under the lock the control
                # thread grants an override under, and names that override's generation, so an override granted
                # after this job was decided on stays with the job it was granted for.
                release_override = self._override_held and job != self._override_job and not self._consent_pending
                release_gen = self._override_gen
            if write:
                self._emit(self.writing, False)
            elif busy:
                self._emit(self.busy, False)
            # an override is for one action: this job was the action it was granted for, or the next one
            if release_override:
                self._release_override(release_gen)

    def _failure(self, e: Exception) -> None:
        if isinstance(e, Cancelled) or self._stopping.is_set():
            return                          # the worker is closing: nothing to report, and no retry
        with self._state_lock:
            overridden_wait = self._overridden_wait
            if overridden_wait:
                self._overridden_wait = False
        if overridden_wait and is_outage(e):
            # Override aborted a blocked lock wait on the I/O connection; drop quietly without erroring.
            with self._state_lock:
                meter, self._meter = self._meter, None
                self._waiting_for_lock = False
            if meter is not None:
                try:
                    meter.close()
                except Exception:  # noqa: BLE001
                    pass
            return
        # A Recall & capture that failed after its `RS` left the meter on the recalled setup: every branch
        # says so, and where the setup it had is (`_recalled_note`; "" for every other failure).
        if isinstance(e, Preempted):        # another MetriDeck took the meter for good
            self._drop()
            self._emit(self.failed, str(e) + _recalled_note(e))
            return
        if is_outage(e) or str(e).startswith(SLOT_STOPPING):
            self._drop()                    # the next call reconnects to the service
            if self._outage is None:
                self._outage = str(e)
                self._emit(self.failed, str(e) + _recalled_note(e))
            return
        if isinstance(e, (DsoError, ValueError, TypeError)):
            self._emit(self.failed, _with_backup(_explain(e) + _recalled_note(e), e))
            return
        log.exception("fluke worker job failed")
        self._emit(self.failed, _with_backup(f"{type(e).__name__}: {e}{_recalled_note(e)}", e))

    def _write_failure(self, e: Exception, write_id: int | None) -> None:
        """The terminal outcome of a failed `set_settings` (rulings R7-7, R7-8, R7-15): said once, tied to
        the write's id, on `settings_write_failed` - every early return included, stopping or not - and
        never on the bare `failed`, so the panel cannot mistake another request's failure for the write's
        answer. The backup the driver attaches on every exit after it was written decides the wording, by
        one rule: without a backup the write never started and its outcome says "the write was not
        sent"; with one, the meter's definite answers - a `PS` refusal, a read-back mismatch, and a
        recording guard that turned the `PS` away before it went out - keep their own words, and every
        other outcome - a service or connection loss, a takeover, a timeout, a cancellation or shutdown
        during programming or verification, a decode failure - is uncertain and says so. The path is appended whenever the text does not already name it (I4: the path
        decides, never the word "backup"). The takeover and outage recovery runs exactly as `_failure`
        runs it, on the original exception: the meter is dropped, and the outage is still reported once.
        A write an override aborted while it waited for the lock still answers with
        `settings_write_failed("the write was not sent: <reason>", write_id)` (R7-8, N3), so the panel
        can reset from it instead of draining abandoned edits later."""
        backup = getattr(e, "backup", None)      # the driver attaches the path on every exit after the backup
        with self._state_lock:
            overridden_wait = self._overridden_wait
            if overridden_wait:
                self._overridden_wait = False
        if overridden_wait and is_outage(e) and backup is None:
            # Override aborted a blocked lock wait on the I/O connection: the write was never sent, and
            # R7-8 says even that ends in the write's own terminal outcome, carrying its id.
            with self._state_lock:
                meter, self._meter = self._meter, None
                self._waiting_for_lock = False
            if meter is not None:
                try:
                    meter.close()
                except Exception:  # noqa: BLE001
                    pass
            self.settings_write_failed.emit(
                "the write was not sent: an override ended the wait for the meter", write_id, None)
            return
        # The takeover and outage recovery runs on the original exception, stopping or not (R7-15).
        if isinstance(e, Preempted):        # another MetriDeck took the meter for good
            self._drop()
        elif is_outage(e) or str(e).startswith(SLOT_STOPPING):
            self._drop()                    # the next call reconnects to the service
            if self._outage is None:
                self._outage = str(e)
        # One wording rule for every exit, the same whether or not the worker is stopping (R7-15 / N8).
        mismatch = None
        if backup is not None and isinstance(e, SetReadbackError):
            # Finding 6: the setting that failed its read-back, and what the meter actually has when the
            # post-write setup decoded it, from the failed write itself - no refresh needed
            mismatch = {"settings": [e.setting],
                        "readback": {e.setting: e.readback} if e.readback is not None else {}}
        if backup is not None and not isinstance(
                e, (FlukeRejected, SetReadbackError, RecordingWouldStop, DsoError, ValueError, TypeError)):
            log.exception("fluke settings write failed")
        self.settings_write_failed.emit(_write_outcome(e), write_id, mismatch)

    def _ctrl_failure(self, e: Exception) -> None:
        if isinstance(e, Cancelled) or self._stopping.is_set():
            return
        if isinstance(e, Preempted):
            self._drop_ctrl()
            self._emit(self.failed, str(e))
            return
        if is_outage(e) or str(e).startswith(SLOT_STOPPING):
            self._drop_ctrl()
            if self._outage is None:
                self._outage = str(e)
                self._emit(self.failed, str(e))
            return
        if isinstance(e, (DsoError, ValueError, TypeError)):
            self._emit(self.failed, _explain(e))
            return
        log.exception("fluke control request failed")
        self._emit(self.failed, f"{type(e).__name__}: {e}")

    # ---- what the panel asks for -------------------------------------------------------
    @Slot()
    def refresh(self) -> None:
        """Read what the panel shows: what meter this is, its settings, its numbers and its own clock. The
        clock belongs here too: without it the panel's clock label stays "not read yet" on a meter that is
        answering perfectly, and its "Sync meter clock" bar never appears.

        A meter whose model decodes no setup - a Fluke 190 Series II - is not asked for one: it refuses that
        question, and a refusal here would take the identity, the readings and the clock down with it. What
        it is asked instead, on its own terms, is whether its TrendPlot is recording (`trend_active()`,
        through the profile's own probe): that is what lets its panel offer a recording download (review I1).
        A 123 is not asked that - its decoded settings have always said, and its traffic stays as it was."""
        def act() -> None:
            meter = self._ensure()
            self._emit(self.identity, meter.identity)
            if self.model.decodable_setup:
                self._read_settings(meter)
            else:
                self._emit(self.trend, _trend_recording(meter))
            self._read_numbers(meter)
            self._read_replay(meter)
            self._emit(self.clock, meter.clock())
            self._note_held(meter)
        self._run(act, name="refresh")

    def _read_settings(self, meter) -> None:
        """The meter's decoded settings, or `SETTINGS_PAUSED` while a 199C's TrendPlot records. The recording is asked
        of IS first, so a Refresh sends no `QS` to a recording meter; a recording that starts after that check is
        refused by the meter layer's guard, and reaches `settings_paused` the same way - never swallowed, and
        never published after the fact. Neither is an error.

        A model with a writable settings table also answers the panel's settings form, from the same one
        guarded snapshot (ruling R7-4): one `setup()` read feeds the settings, the choices and the AUTO
        blocker, and `settings`, `writable` and `write_blocked` are emitted together, so the values, the
        choices and the gating state always describe one setup. A meter this MetriDeck holds no writable
        table for says `{}` and `""` without extra traffic."""
        if self._stops_recording and _recording_now(meter):
            self._emit(self.settings_paused, SETTINGS_PAUSED)
            return
        table = getattr(meter, "writable_settings", None)
        if table is None:
            try:
                settings = meter.settings()
            except RecordingWouldStop:
                self._emit(self.settings_paused, SETTINGS_PAUSED)
                return
            self._emit(self.settings, settings)
            return
        try:
            block = meter.setup()
            settings = meter.settings_from(block)
            choices = table(block)
            blocker = getattr(meter, "write_blocker", None)
            blocked = blocker(block) if blocker is not None else None
            if blocked == AUTO_BLOCKER_MESSAGE and _leaves_auto(meter):
                blocked = None              # AUTO is no refusal here: a write leaves it first (`_way_out`)
        except RecordingWouldStop:
            self._emit(self.settings_paused, SETTINGS_PAUSED)
            return
        self._emit(self.settings, settings)
        self._emit(self.writable, choices)
        self._emit(self.write_blocked, blocked or "")
        slots_fn = getattr(meter, "reading_slots_from", None)
        if slots_fn is not None:
            slots = slots_fn(block)
            if slots:
                self._emit(self.reading_slots, slots)

    def _read_numbers(self, meter, *, polling: bool = False) -> None:
        """The meter's readings, or `READINGS_PAUSED` while its TrendPlot records and a reading would end it. A 199C
        that is recording is seen from IS, so no QM is sent to find that out; the guard in `readings()` still
        answers for a recording that starts between the two. That is a state the meter is in, not a failure: no
        error is raised and nothing is sent to stop it."""
        try:
            # the whole acquisition, the recording preflight included: a timeout of that status query is a failed read
            if self._stops_recording and _recording_now(meter):
                self._emit(self.readings_paused, READINGS_PAUSED)
                return
            if meter.reads_slots:
                # a slot meter says what each slot holds, and its unit, with the values (one acquisition)
                found = meter.readings_with_sources()
                info = {name: (r.source, r.unit) for name, r in found.items()}
                readings = {name: r.value for name, r in found.items()}
                r1 = found.get("R1")
                if (
                    self._profile is not None
                    and self._profile.setup_map == "190-2ch"
                    and r1 is not None
                    and r1.source == "External"
                ):
                    # Meter is in dedicated 4 mm DMM mode (`QM 11` source 5 = External, optional `QM 19` relative).
                    try:
                        dmm = meter.dmm_reading()
                    except Exception:  # noqa: BLE001 - fall back to the QM 11 reading already fetched
                        dmm = {}
                    abs_r = dmm.get("absolute")
                    if abs_r is not None:
                        readings["DMM"] = abs_r.value
                        info["DMM"] = ("External", abs_r.unit)
                    else:
                        readings["DMM"] = r1.value
                        info["DMM"] = ("External", r1.unit)
                    rel_r = dmm.get("relative")
                    if rel_r is not None:
                        readings["DMM.rel"] = rel_r.value
                        info["DMM.rel"] = ("External (Rel)", rel_r.unit)
                self._emit(self.reading_info, info)
            else:
                readings = meter.readings()
                if polling:
                    readings = self._poll_units(meter, readings)
        except RecordingWouldStop:
            self._emit(self.readings_paused, READINGS_PAUSED)
            return
        except DisplayChanged as e:
            # Only the driver's own "the display moved twice" - any other ProtocolError, a garbled reading included,
            # is a real error and goes to `failed`. The readings the panel has stay, and the clock and HOLD still read.
            log.warning("fluke readings not read: %s", e)
            self._emit(self.readings_stale, READINGS_STALE)
            return
        except Exception:
            self._emit(self.readings_failed)       # then the Refresh fails as it did: this says which read it was
            raise
        self._emit(self.readings, readings)

    def _read_replay(self, meter) -> None:
        """A Replay meter's buffer (`RP`: the screens it holds, and the one shown), for the panel's Replay row.
        A meter without Replay is asked nothing. A recording TrendPlot that `RP` would end is left alone, and a
        meter that refuses `RP` or answers it unreadably (only scope mode was benched, hardware-notes 199C-7)
        leaves the row as it was: none of them takes the rest of a Refresh down with it. A lost link is not
        swallowed here."""
        if not getattr(getattr(meter, "profile", None), "has_replay", False):
            return
        try:
            screens, index = meter.replay_status()
        except RecordingWouldStop:
            return
        except ProtocolError as e:              # a refusal, or a reply it could not read (final review 4)
            log.info("fluke replay buffer not read: %s", e)
            return
        self._emit(self.replay_state, int(screens), int(index))

    def _auto_inputs(self, meter) -> str:
        """The inputs a capture with no inputs named takes: those the meter's setup has on (`""` when none is), or
        every input of a model whose setup is not decoded. The live settings read for it go to the panel too."""
        if not self.model.decodable_setup:
            return "".join(self.model.channels)     # no setup to read the inputs from: all of this meter's own
        live_settings = meter.settings()
        panel_live = _panel_settings(live_settings)
        if panel_live:
            self._emit(self.settings, panel_live)
        return active_channels(live_settings)

    def _note_held(self, meter) -> None:
        """Say what this meter says about its own display HOLD - and only for a meter that has a HOLD at all,
        which a 123 does not, so a 123's Refresh and Arm send nothing it did not send before.

        A refused or garbled status word withdraws the claim rather than keeping it: the panel hides its HOLD
        message, because a message it can no longer check is a message the person at the meter may act on.
        A lost or timed-out connection is not advisory and is left to the caller's own error handling."""
        if not getattr(getattr(meter, "profile", None), "has_hold", False):
            return                                    # a meter with no HOLD has nothing to say about one
        self._emit(self.held, display_held(meter) is True)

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
                    selected = channels
                    if not selected or selected == "auto":
                        selected = self._auto_inputs(meter)
                        if not selected:
                            self._emit(self.capture_skipped, tag, "inputs A and B are off on the meter")
                            return
                    capture, settings = meter.capture(selected, minmax=bool(minmax))
            except ScopeBusy as e:
                self._emit(self.capture_skipped, tag, _explain(e))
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

    @Slot(int, object)
    def capture_replay(self, index: int, tag: object = None) -> None:
        """A past screen of the meter's replay buffer, captured: `RP <index>` shows it (the meter holds it and
        stays in Replay until Arm), then the inputs that are on are downloaded, all in one hold. The inputs are
        read first, so a meter with both off is left as it was. The capture's settings say which screen it was
        and how many the buffer held. A past screen is 300 min/max pairs on a 199C (hardware-notes 199C-7)."""
        def act() -> None:
            try:
                meter = self._ensure()
                with meter.hold():
                    selected = self._auto_inputs(meter)
                    if not selected:
                        self._emit(self.capture_skipped, tag, "inputs A and B are off on the meter")
                        return
                    meter.replay(int(index))
                    screens, shown = meter.replay_status()
                    capture, settings = meter.capture(selected)
            except ScopeBusy as e:
                self._emit(self.capture_skipped, tag, _explain(e))
                return
            except Cancelled:
                raise                          # the worker is closing: its panel already knows
            except Exception as e:             # the meter refused (a recording RP would end included)
                if tag is not None:
                    self._emit(self.capture_failed, tag, _explain(e))
                raise
            settings["Fluke replay frame"] = str(shown)
            settings["Fluke replay screens"] = str(screens)
            self._emit(self.captured, capture, settings, tag)
            self._emit(self.replay_state, int(screens), int(shown))
            self._note_held(meter)
            panel_settings = _panel_settings(settings)
            if panel_settings:
                self._emit(self.settings, panel_settings)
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
            meter = self._ensure()
            getattr(meter, name)()
            if name == "arm":
                # Arm (`AT`) is what ends the meter's own HOLD. The panel's HOLD message follows the meter,
                # so the person who armed it does not have to press Refresh to be told the truth.
                self._note_held(meter)
                self._read_replay(meter)            # Arm also leaves Replay: the row shows live again
        self._run(act, name=name)

    @Slot(bool)
    def set_keypad(self, locked: bool) -> None:
        """Lock or unlock the meter's front-panel keys. Its own buttons are what a locked panel gives back
        to the person standing at it; MetriDeck keeps talking to it either way."""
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

    @Slot()
    def list_memory_registers(self) -> None:
        """Scan readable stored memory registers (`QS <n>`) and emit the occupied `MemoryRegister` list."""
        def act() -> None:
            meter = self._ensure()
            self._emit(self.memory_registers, meter.list_memory_registers())
        self._run(act, name="list_memory_registers")

    @Slot(int, str, bool, object)
    def recall_and_capture(self, register: int, channels: str, minmax: bool, tag: object = None) -> None:
        """Recall stored register `register` and capture its waveform traces under one hold. The setup the
        meter had is backed up first, where settings writes keep theirs; a capture that fails after the recall
        says the meter now has the recalled setup, and where the one it had is."""
        def act() -> None:
            try:
                if self._captures_dir is None:
                    raise DsoError("no captures folder is configured, and a setup backup is required "
                                   "before recalling a setup register")
                meter = self._ensure()
                selected = channels or "".join(self.model.channels)
                backup_dir = setup_backup_dir(self._captures_dir, self.instrument_id)
                capture, settings = meter.recall_and_capture(int(register), selected, minmax=bool(minmax),
                                                             backup_dir=backup_dir)
            except Cancelled:
                raise
            except Exception as e:
                if tag is not None:
                    self._emit(self.capture_failed, tag, _explain(e) + _recalled_note(e))
                raise
            self._emit(self.captured, capture, settings, tag)
            panel_settings = _panel_settings(settings)
            if panel_settings:
                self._emit(self.settings, panel_settings)
            self._note_held(meter)
        self._run(act, name="recall_and_capture")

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

    @Slot(dict, int)
    def set_settings(self, changes: dict, write_id: int) -> None:
        """Validate, back up, program and read back a set of setting changes (`FlukeScopeMeter.set_settings`),
        with the backup under the desk config's captures folder. Every write ends in exactly one terminal
        outcome carrying its id (ruling R7-8): `settings_written` - the read-back settings, the backup's path
        and the id - and then `settings`, or `settings_write_failed` - the message and the id - on failure,
        an aborted or never-sent write included (ruling R7-7). The job is the write it is (ruling R7-5): it
        says `writing`, never the generic `busy`, so the panel keeps the form enabled through the write."""
        if self._cleaned or self._stopping.is_set():
            self.settings_write_failed.emit(
                "the write was not sent: the worker is closing", write_id, None)
            return

        def act() -> None:
            if self._captures_dir is None:
                raise DsoError("no captures folder is configured, and a setup backup is required "
                               "before writing settings")
            backup_dir = setup_backup_dir(self._captures_dir, self.instrument_id)
            meter = self._ensure()
            result = meter.set_settings(dict(changes), backup_dir, **_way_out(meter))
            self._live_raw_setup = None
            self.settings_written.emit(result.settings, str(result.backup), write_id)
            self._emit(self.settings, result.settings)
            self._say_left_auto(result)
        self._run(act, name="set_settings", write=True, write_id=write_id)

    @Slot(str, str, str)
    def configure_reading(self, slot: str, measurement: str, source: str = "") -> None:
        """Configure a ScopeMeter reading slot (`A.main`/`B.main` on 120; `R1`/`R2` on 199C) with backup
        and readback verification, then immediately read fresh numbers so the watch deck updates."""
        slot_s = str(slot or "").strip()
        meas_s = str(measurement or "").strip()
        src_s = str(source or "").strip()
        if self._cleaned or self._stopping.is_set():
            self.reading_config_failed.emit(slot_s, "the meter worker is closing")
            return

        def act() -> None:
            try:
                if self._captures_dir is None:
                    raise DsoError("no captures folder is configured, and a setup backup is required "
                                   "before configuring meter readings")
                backup_dir = setup_backup_dir(self._captures_dir, self.instrument_id)
                meter = self._ensure()
                result = meter.configure_reading(slot_s, meas_s, backup_dir, source=src_s or None,
                                                 **_way_out(meter))
            except Exception as exc:  # noqa: BLE001 - report clearly to the watch deck without killing thread
                if isinstance(exc, Cancelled) or self._stopping.is_set():
                    raise
                # a setup write like `set_settings`: what it left the meter with, and where its backup is
                self._emit(self.reading_config_failed, slot_s, _write_outcome(exc))
                if isinstance(exc, Preempted) or is_outage(exc) or str(exc).startswith(SLOT_STOPPING):
                    raise
                return
            label = f"{src_s} · {meas_s}" if src_s else meas_s
            self._emit(self.settings, result.settings)
            backup = "" if result.backup is None else str(result.backup)      # "": nothing needed writing
            self._emit(self.reading_configured, slot_s, label, result.settings, backup)
            if slot_s in ("R1", "R2", "R3", "R4"):
                if meas_s.lower() == "off":
                    self._emit(self.reading_slots, {slot_s: None})
                elif src_s:
                    self._emit(self.reading_slots, {slot_s: (src_s, meas_s)})
            self._say_left_auto(result)
            try:
                self._read_numbers(meter)
            except Exception:  # noqa: BLE001 - config succeeded; next poll will refresh readings
                pass

        # busy, as the meter's other actions are: the panel holds them for the ~10 s this setup write takes
        self._run(act, name="configure_reading")

    @Slot(str, bool, str)
    def set_dmm(self, function: str, relative: bool = False, probe: str = "") -> None:
        """Switch a Fluke 190-2ch into dedicated 4 mm DMM mode with backup, readback, and immediate reading."""
        fn_s = str(function or "").strip()
        probe_s = str(probe or "").strip()
        if self._cleaned or self._stopping.is_set():
            self.reading_config_failed.emit("DMM", "the meter worker is closing")
            return

        def act() -> None:
            try:
                if self._captures_dir is None:
                    raise DsoError("no captures folder is configured, and a setup backup is required "
                                   "before configuring DMM mode")
                backup_dir = setup_backup_dir(self._captures_dir, self.instrument_id)
                meter = self._ensure()
                result = meter.set_dmm(fn_s, backup_dir, relative=bool(relative), probe=probe_s or None)
                self._live_raw_setup = None
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, Cancelled) or self._stopping.is_set():
                    raise
                self._emit(self.reading_config_failed, "DMM", _write_outcome(exc))
                if isinstance(exc, Preempted) or is_outage(exc) or str(exc).startswith(SLOT_STOPPING):
                    raise
                return
            canonical = result.settings.get("DMM function") or fn_s
            self._emit(self.settings, result.settings)
            backup = "" if result.backup is None else str(result.backup)
            self._emit(self.reading_configured, "DMM", f"DMM · {canonical}", result.settings, backup)
            try:
                self._read_numbers(meter)
            except Exception:  # noqa: BLE001 - next poll will refresh readings
                pass

        self._run(act, name="set_dmm")

    @Slot()
    def exit_dmm(self) -> None:
        """Return a Fluke 190-2ch from dedicated 4 mm DMM mode back to Scope mode."""
        if self._cleaned or self._stopping.is_set():
            self.reading_config_failed.emit("DMM", "the meter worker is closing")
            return

        def act() -> None:
            try:
                if self._captures_dir is None:
                    raise DsoError("no captures folder is configured, and a setup backup is required "
                                   "before switching modes")
                backup_dir = setup_backup_dir(self._captures_dir, self.instrument_id)
                meter = self._ensure()
                result = meter.exit_dmm(backup_dir)
                self._live_raw_setup = None
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, Cancelled) or self._stopping.is_set():
                    raise
                self._emit(self.reading_config_failed, "DMM", _write_outcome(exc))
                if isinstance(exc, Preempted) or is_outage(exc) or str(exc).startswith(SLOT_STOPPING):
                    raise
                return
            self._emit(self.settings, result.settings)
            backup = "" if result.backup is None else str(result.backup)
            self._emit(self.reading_configured, "View", "Scope", result.settings, backup)
            try:
                self._read_numbers(meter)
            except Exception:  # noqa: BLE001
                pass

        self._run(act, name="exit_dmm")

    def _set_live_state(self, running: bool, reason: str) -> None:
        state = (running, "" if running else reason) if self._live else (False, "")
        if state != self._live_shown:
            self._live_shown = state
            self._emit(self.live_state, *state)

    @Slot(bool, int)
    def set_live_session(self, on: bool, session: int) -> None:
        self._live_session = int(session)
        self.set_live(on)

    @Slot(bool)
    def set_live(self, on: bool) -> None:
        was_live = self._live
        self._live = bool(on)
        self._live_error = None
        self._live_raw_setup = None
        if not self._live:
            self._set_live_state(False, "")
            if self._live_timer is not None:
                self._live_timer.stop()
            return
        if self._live_timer is not None:
            if not was_live:
                self._live_timer.stop()
                QTimer.singleShot(0, self._live_tick)
            elif not self._live_timer.isActive():
                self._live_timer.start(LIVE_INTERVAL_MS)

    @Slot()
    def _live_tick(self) -> None:
        if not self._live or self._stopping.is_set() or self._cleaned:
            return
        session = self._live_session
        ok = False
        try:
            meter = self._ensure()
            if self._stops_recording and _recording_now(meter):
                self._set_live_state(False, "TrendPlot is recording")
                return
            with meter.hold(wait_s=0.5):
                cached_raw: bytes | None = None
                if not self.model.decodable_setup:
                    selected = "".join(self.model.channels)
                else:
                    now = time.monotonic()
                    need_setup = (
                        self._live_raw_setup is None
                        or (now - self._live_setup_at) >= LIVE_SETUP_REFRESH_S
                    )
                    if need_setup:
                        block = meter.setup()
                        self._live_raw_setup = block.raw
                        self._live_setup_at = now
                        self._live_settings = meter.settings_from(block)
                        panel_live = _panel_settings(self._live_settings)
                        if panel_live:
                            self._emit(self.settings, panel_live)
                    live_settings = self._live_settings
                    cached_raw = self._live_raw_setup
                    if live_settings.get("View") == "DMM":
                        self._set_live_state(False, "meter is in DMM mode — switch to Scope for Live")
                        return
                    selected = active_channels(live_settings)
                    if not selected:
                        self._set_live_state(False, "inputs A and B are off on the meter")
                        return
                try:
                    capture, settings = meter.capture(selected, minmax=False, raw_setup=cached_raw)
                except TypeError:
                    capture, settings = meter.capture(selected, minmax=False)
            self._outage = None
            self._live_error = None
            if self._live and session == self._live_session:
                self._set_live_state(True, "")
                self._emit(self.live_frame, capture, settings, session)
                panel_settings = _panel_settings(settings)
                if panel_settings:
                    self._emit(self.settings, panel_settings)
            ok = True
        except Cancelled:
            return
        except ScopeBusy:
            self._set_live_state(False, "waiting for the meter")
        except RecordingWouldStop:
            self._set_live_state(False, "TrendPlot is recording")
        except Exception as e:  # noqa: BLE001 - Live pauses gracefully without crashing worker
            if self._stopping.is_set():
                return
            if isinstance(e, Preempted) or is_outage(e) or str(e).startswith(SLOT_STOPPING):
                self._drop()
            msg = _explain(e) if isinstance(e, (DsoError, ValueError, TypeError)) else f"{type(e).__name__}: {e}"
            self._set_live_state(False, msg)
            if msg != self._live_error:
                self._live_error = msg
                self._emit(self.failed, msg)
        finally:
            if self._live and not self._stopping.is_set() and not self._cleaned and self._live_timer is not None:
                self._live_timer.start(LIVE_INTERVAL_MS if ok else LIVE_RETRY_MS)

    def _say_left_auto(self, result) -> None:
        register = getattr(result, "left_auto", None)
        if register is not None:
            self._emit(self.auto_left, int(register))

    @Slot(str)
    def save_screenshot(self, path: str) -> None:
        def act() -> None:
            self._emit(self.screenshot_saved, str(self._ensure().save_screenshot(path)))
        self._run(act, name="save_screenshot")

    @Slot(str, str)
    def save_trend_log(self, channels: str, folder: str) -> None:
        """Download the meter's TrendPlot and save it as a log in `folder` - the desk's log folder, which is
        what the Library lists. The meter keeps its own clock, and what that means for the times in the file
        is said as a notice of its own, on the way: a person reading the log later needs to know whose times
        these are. The log is filed under the meter this worker is bound to, which for a second Fluke 123 is
        `fluke123-2`, not the first one's name. A meter with no recording refuses, and that refusal is the
        panel's to show.

        A 199C is different only in its recording: the decision whether this download may end one is taken here,
        from a fresh IS, not from an earlier Refresh. While it records, nothing more is sent: the question goes to
        the person as `download_needs_consent`. A recording that starts after the IS check is refused by the
        guard before any QW, and is asked about the same way - never a failure, and never ended without a yes."""
        self._save_trend_log(channels, folder, stop_recording=False)

    @Slot(str, str)
    def save_trend_log_stopping(self, channels: str, folder: str) -> None:
        """`save_trend_log` for a download the person has agreed may end a 199C's recording (the answer to
        `download_needs_consent`). Only this request passes `stop_recording`. The question is answered, so it is no
        longer pending: an override still held now is the download's own, and this download lets it go when it ends."""
        with self._state_lock:
            self._consent_pending = False
        self._save_trend_log(channels, folder, stop_recording=True)

    def _save_trend_log(self, channels: str, folder: str, *, stop_recording: bool) -> None:
        # the call carries `stop_recording` only when it is asked for, so a 123's or 190's download is the call
        # it always was; and only a 199C reads IS first, a 123 or 190 goes straight to the download as before
        extra = {"stop_recording": True} if stop_recording else {}

        def act() -> None:
            meter = self._ensure()
            if self._stops_recording and not stop_recording and _recording_now(meter, unknown=True):
                self._ask_consent(channels, folder)
                return
            try:
                path = save_trend_log(meter, str(channels), Path(folder), instrument=self.instrument_id,
                                      on_notice=lambda text: self._emit(self.trend_log_notice, str(text)), **extra)
            except RecordingWouldStop:
                if not self._stops_recording or stop_recording:
                    raise
                self._ask_consent(channels, folder)
                return
            self._emit(self.trend_log_saved, str(path))
        self._run(act, name="save_trend_log")
        self._emit(self.trend_log_ended)

    def _ask_consent(self, channels: object, folder: object) -> None:
        """The consent check ends here with the question put to the person. It is not the action an override was
        taken for: that action is the download the person may answer Yes to, so an override held now passes on to
        the next job, and `_run` lets it go when that job is over. `download_declined` lets it go on No."""
        with self._state_lock:
            self._consent_pending = True
            if self._override_held:
                self._override_job = self._job_seq
        self._emit(self.download_needs_consent, str(channels), str(folder))

    @Slot()
    def download_declined(self) -> None:
        """The person answered No to a download that would end a recording. Nothing more is sent, and an override
        held for that download is let go at once, not left to its keep time."""
        with self._state_lock:
            self._consent_pending = False
        self._release_override()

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
        """Emit the numbers immediately and then every `interval_s` until `stop_polling()`. Each read takes
        its own turn at the meter, so another program's command always fits in, and a poll never says "busy"."""
        was_polling = self._polling
        self._poll_interval_ms = max(POLL_MIN_MS, int(float(interval_s) * 1000))
        self._polling = True
        if not was_polling:
            self._poll_identity_due = True
            if self.model.decodable_setup:
                self._poll_settings_next = 0.0    # the first tick reads the setup too: units and functions
        if self._poll_timer is not None:
            if not was_polling:
                self._poll_timer.stop()
                QTimer.singleShot(0, self._poll_tick)
            elif not self._poll_timer.isActive():
                self._poll_timer.start(self._poll_interval_ms)

    @Slot()
    def stop_polling(self) -> None:
        self._polling = False
        if self._poll_timer is not None:
            self._poll_timer.stop()

    @Slot()
    def _poll_tick(self) -> None:
        if not self._polling or self._stopping.is_set() or self._cleaned:
            return
        try:
            def act() -> None:
                meter = self._ensure()
                if self._poll_identity_due:
                    self._poll_identity_due = False
                    self._emit(self.identity, meter.identity)
                if self._poll_settings_due():
                    self._poll_settings(meter)
                self._read_numbers(meter, polling=True)
            self._run(act, busy=False)
        finally:
            if self._polling and not self._stopping.is_set() and not self._cleaned and self._poll_timer is not None:
                self._poll_timer.start(self._poll_interval_ms)

    def _poll_settings_due(self) -> bool:
        """Whether this poll tick reads the setup as well: the first tick of a poll (any model with a decoded
        setup), then every `POLL_SETTINGS_REFRESH_S` for a model whose readings take their unit from it."""
        due_at = self._poll_settings_next
        if due_at is None or time.monotonic() < due_at:
            return False
        self._poll_settings_next = (time.monotonic() + POLL_SETTINGS_REFRESH_S) if self._units_from_setup else None
        self._poll_settings_at, self._poll_numbers = time.monotonic(), None
        return True

    def _poll_units(self, meter, readings: dict) -> dict:
        """The numbers of a poll tick, with the unit on screen being theirs: if one has jumped, the setup is read
        again, and then they are."""
        if not self._units_from_setup:
            return readings
        before = self._poll_numbers
        if before is None:
            self._poll_numbers = readings
            return readings
        if (any(_jumped(before.get(name), value) for name, value in readings.items())
                and time.monotonic() - self._poll_settings_at >= POLL_JUMP_REFRESH_S):
            self._poll_settings_next = 0.0
            self._poll_settings_due()
            self._poll_settings(meter)
            readings = self._poll_numbers = meter.readings()
        return readings

    def _poll_settings(self, meter) -> None:
        """The setup read of a poll tick. A meter that refuses or garbles this one read still has its numbers read
        on the same tick (they are what the poll is for), and the setup is asked again on the next due tick; a lost
        connection or a takeover goes to the job's own failure handling, as any read does."""
        try:
            self._read_settings(meter)
        except (FlukeRejected, ProtocolError) as e:
            log.warning("%s: setup read while polling failed: %s", self.instrument_id, e)
            if self._poll_settings_next is None:
                self._poll_settings_next = time.monotonic() + POLL_SETTINGS_REFRESH_S

    # ---- the meter another program is holding -------------------------------------------
    def _do_ask_release(self) -> None:
        if self._cleaned or self._stopping.is_set():
            return
        try:
            if not self._ensure_ctrl().ask_release():
                log.info("%s: its holder does not listen for a release request", self.instrument_id)
            self._outage = None
            self._emit(self.done, "ask_release")
        except Exception as e:  # noqa: BLE001
            self._ctrl_failure(e)

    def _do_override(self) -> None:
        if self._cleaned or self._stopping.is_set():
            return
        try:
            with self._state_lock:
                if self._override_held and self._override_meter is not None and self._override_meter is self._meter:
                    # An adopted connection already holds the override for the active action; keep that
                    # hold until the action finishes rather than preempting ourselves on a new socket.
                    self._outage = None
                    self._emit(self.done, "override")
                    return
            ctrl = self._ensure_ctrl()
            revoked = ctrl.override()
            with self._state_lock:
                self._override_gen += 1
                gen = self._override_gen
                self._override_held = True
                self._override_meter = ctrl
                self._override_job = self._job_seq
                cut_waiting = self._meter if self._waiting_for_lock else None
                if cut_waiting is not None:
                    self._overridden_wait = True
            if cut_waiting is not None:
                cut_waiting.abort()
            if revoked is not None:
                log.info("%s: override took the meter from %s (PID %s)", self.instrument_id,
                         revoked.get("name", "?"), revoked.get("pid", "?"))
            self._ctrl.start_override_timer(gen, int(ScopeWorker.OVERRIDE_KEEP_S * 1000))
            self._outage = None
            self._emit(self.done, "override")
        except Exception as e:  # noqa: BLE001
            self._ctrl_failure(e)

    @Slot(int)
    def _on_override_timeout(self, gen: int) -> None:
        self._release_override(gen)

    def _release_override(self, gen: int | None = None) -> None:
        """Let go of a meter taken by `override()`: its action is over, or `OVERRIDE_KEEP_S` has passed.
        Nothing when the worker is closing: `shutdown()` has already cut the link, and `_cleanup` lets go of
        the meter, so the blocking call here must not be made then."""
        if self._stopping.is_set():
            return
        with self._state_lock:
            if not self._override_held:
                return
            if gen is not None and gen != self._override_gen:
                return
            release_gen = self._override_gen
            self._override_held = False
            meter, self._override_meter = self._override_meter, None
            # the override the question was waiting on is gone: the question is cleared with it, so a Yes that comes
            # later runs as an ordinary download and does not act as if the override were still held (ruling I2)
            self._consent_pending = False
        if self._override_timer is not None:
            if QThread.currentThread() is self._override_timer.thread():
                self._ctrl.stop_override_timer(release_gen)
            else:
                self._release_timer_stop.emit(release_gen)
        if meter is not None:
            try:
                meter.release()
            except Exception:  # noqa: BLE001 - the connection going with it is just as good
                pass
        self._emit(self.released)
