"""One log across two real instruments, and a TrendPlot download with the meter's clock knowingly wrong.
Like every hardware test these two are deselected by default; they also need `FREESCOPE_FLUKE_PORT` to name
the meter's port, and say so when it is not set.

Bench wiring (assumed, as in the other Hantek hardware tests): the scope's 5 V / 1 kHz probe-compensation
reference on Hantek CH1, and the scope's built-in generator output on Hantek CH2 and on the meter's input
A. The meter's optical cable is on FREESCOPE_FLUKE_PORT, as in docs/hardware-notes.md (Fluke 123 section),
and that port is in the instrument list (`freescope-cli instruments add fluke123 COM6`, once). Close
FreeScope and any other program using either instrument: everything here reaches them through the running
scope service. Leave the scope running with CH1 on, at about 5 ms/div - the settings the per-read cost in
docs/hardware-notes.md was measured at.

Two tests, because they need the meter in different modes. Each one that finds the meter in the other mode
skips and says what to change:

1. scope mode (TrendPlot off), A and B on, manual ranging, A about 200-500 mV/div, timebase 0.5 ms/div
   (up to 5 ms/div), not on HOLD:
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and not trend" tests/hardware/test_logging_hw.py -v
2. TrendPlot on with A and B, running for at least 60 s:
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and trend" tests/hardware/test_logging_hw.py -v

What is changed, and what is put back:

- The Hantek's generator (modulation and burst off, 1.3 kHz sine at 0.2 V, output on), and everything
  `Scope.measure` borrows while it works: `:MEASure:ENABle` (turned on when the measurement panel was off,
  which brings the panel onto the scope's screen), `:RUNning` (run-cycled for its fresh frame) and
  `:ACQuire:POINts` (set for its read and put back, and only read here: the library has no setter and the
  service's own guard restores that one). The panel is normally off at this bench, so a log leaves the
  scope's screen as it found it. 1.3 kHz is the frequency already proven on input A at this bench, so it is
  used here instead of the plan's 1 kHz; the log's Hantek column is CH1's 1 kHz reference, which is not
  touched. All of that is snapshotted and changed in one short `hold()`, and afterwards put back with
  `apply_settings` on a **strict** connection and confirmed by reading every saved key back - on the test's
  own connection first, then on a fresh one, under the same deadlines as everything else. Anything the test
  cannot confirm is a failure that names the settings and the commands to set them by hand. `preserved()` is
  not used: it acquires the scope for its whole block, and the log needs the scope back between its rows -
  which is what the second connection's queue delay measures.
- The meter's clock, in the second test: set to the PC's time plus 20 s, and set back to the PC's time
  afterwards whatever the test did, confirmed by reading the meter's clock back to within a few seconds of
  this computer's, on the test's own connection first and then on a fresh one. A clock that cannot be
  confirmed fails the test with the bench command that fixes it. Nothing else is written to the meter: no
  setup, memory or front-panel commands, and every meter session ends through its client, which leaves the
  meter at 1200 baud.

Nothing here writes into the owner's `Documents\\FreeScope`: both tests log into their own `tmp_path`, and
`FREESCOPE_DESK_CONFIG` points at a desk config in `tmp_path` whose captures, reports and logs folders are
all in `tmp_path`. The instrument registry and the scope service are the owner's, and only read: the
meter's port comes from the registry (ruling L3) and a log always goes through the service (ruling L9), so
neither is redirected.

Once the bench has been touched, nothing is left to a plain call: every service phase - the setup after the
generator change, the calibration, the log, the probe, the download, the first clock write, both restore
attempts and every client close - runs on a daemon thread that the test waits for with its own wall-clock
deadline, and a phase that runs out of it has its connections cut under it with `abort()`. `wait_s` is a
broker's promise and only holds while the service answers, and `RemoteTransport._request` puts no
client-side deadline on a `hello`, an `acquire`, a shared request outside a hold or a Fluke request before
its `started` frame. A Ctrl-C that lands while the test waits gets the same treatment as a deadline: stop,
cut off, bounded join. A connection that has been cut is never used again - recovery opens a fresh one - and
a phase that ran out of time is a failure even if its worker comes back afterwards.

The log is run here through `LogRunner` and `CsvLogWriter`, built the way `freescope-cli log` builds it
(`_log_source`: shared, service-only connections, and the meter with `expect_port` from the registry),
rather than as a CLI subprocess: the test has to measure what a row costs before it can choose the cadence,
and has to hold a second connection to the scope while the log runs - neither of which a subprocess can
hand back to it. The CLI's own wiring (options, exit codes, refusing `--direct`) is covered by
`tests/datalog`.
"""
import contextlib
import csv
import json
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from freescope.datalog import (CsvLogWriter, FlukeSource, HantekSource, LogDefinition, LogRunner, ReadingRef,
                               header_units)
from freescope.datalog.runner import MAX_ROW_WAIT_S, pc_now
from freescope.datalog.trend import save_trend_log
from freescope.desk.config import DeskConfig
from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.setup_map_123 import active_channels, decode_settings
from freescope.instruments.registry import InstrumentConfig, load_instruments, normalize_port
from freescope.scope import SNAPSHOT_KEYS, Scope, _query_cmd, _write_cmd

PORT = os.environ.get("FREESCOPE_FLUKE_PORT")

pytestmark = pytest.mark.hardware

_GEN_FREQ = 1.3e3             # what the other Fluke bench tests put on A at this timebase
_GEN_AMPLITUDE = 0.2          # V peak to peak, as they do
_REFERENCE_FREQ = 1.0e3       # the scope's probe-compensation output, on CH1: what the log logs
_TOLERANCE = 0.02             # of the frequency, as in the other Fluke bench tests
_MIN_RECORD_S = 4.9e-3        # the meter's 10-division record has to be at least this: 0.5 ms/div or slower
_SETTLE_S = 3.0               # after a generator change, before the first read of A
_CATCH_UP_S = 20.0            # then keep reading A this long for the meter to show the new signal
_ROW_TRIES = 3                # rows timed before the log, to choose the cadence from
_LOG_DURATION_S = 30.0        # the log's duration
_MIN_INTERVAL_S = 1.0         # never ask for rows faster than this
_PROBE_SLACK_S = 0.5          # over one calibrated Hantek turn, as the brief asks for
_CLOCK_AHEAD_S = 20.0         # how far the meter's clock is put ahead of the PC's, in the second test
_CLOCK_TOLERANCE_S = 2.0      # the meter's clock is whole seconds, and the log reads it a moment later
_CLOCK_CONFIRM_S = 5.0        # this close to the PC's time is how the restore is confirmed

_WAIT_S = 20.0                # the longest any connection or hold waits for another program's turn
_JOIN_SLICE_S = 0.5           # how a worker is waited for: slices, so Ctrl-C lands in the test, not in join
_STOP_JOIN_S = 15.0           # a worker's grace after it has been asked to stop, and again after the cut
_CLOSE_JOIN_S = 15.0          # one client's close
_OPEN_JOIN_S = 45.0           # one client's hello, including the ones opened at the start
_SETUP_JOIN_S = 60.0          # the guards, the snapshots and the settings this test changes
_AWAIT_JOIN_S = 90.0          # waiting for meter input A to show the new generator signal
_CALIBRATE_JOIN_S = 180.0     # three rows of both instruments, at what this bench costs
_PROBE_START_S = 90.0         # waiting for the log to reach a row it is sampling in
_DOWNLOAD_JOIN_S = 300.0      # a full TrendPlot of both inputs at 1200 baud
_SYNC_JOIN_S = 45.0           # one clock write and one clock read
_RESTORE_JOIN_S = 120.0       # one restore attempt: apply what is safe to write, and read everything back
_LOG_START_JOIN_S = 120.0     # the log's own startup holds, before the row cadence applies

GENERATOR_KEYS = tuple(key for key in SNAPSHOT_KEYS if key.startswith(":DDS"))
# What a Hantek `measure` borrows while it works, and so what a log cut off in the middle of one can leave
# behind: it turns `:MEASure:ENABle` on when the measurement panel was off, run-cycles the acquisition for a
# fresh frame (`:RUNning`), and sets the memory depth for its read before putting it back
# (`:ACQuire:POINts`). All three are read here and compared after the log. The panel is an ordinary setting
# and goes back on its own; the depth and the run state are the jam risk of docs/hardware-notes.md section
# 8 - a run-cycle after a depth change while the old transfer is still going leaves the scope answering only
# empty packets - so they are never written until this test has confirmed the old transfer is drained.
MEASURE_KEYS = (":MEASure:ENABle", ":RUNning", ":ACQuire:POINts")
ACQUISITION_KEYS = (":ACQuire:POINts", ":RUNning")
# The snapshot keys for the modulation depth/deviation are per type (`...@AM`), while the instrument takes
# the unsuffixed header under whichever type is selected: the recovery words have to say both.
MODE_TYPE_KEY = ":DDS:MODE:TYPE"
CONFIRMED = "confirmed"       # a clock restore's verified result; anything else is not one
LOG_CLIENT = "freescope-log-hw-log"           # what the broker names the log's own scope client
_TIME_UNITS_S = {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 1e-3, "s": 1.0}


# ---- bench fixtures --------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def real_bench(request):
    """Both tests are about the real service sharing two instruments, so the plugin's fake and direct
    options are not this file's bench."""
    if request.config.getoption("--freescope-fake") or request.config.getoption("--freescope-direct"):
        pytest.skip("this file tests the real service: run it without --freescope-fake or --freescope-direct")


@pytest.fixture(scope="module")
def meter_entry() -> InstrumentConfig:
    """The configured meter FREESCOPE_FLUKE_PORT names ("fluke123" on the owner's bench). The instrument
    list is only read here: adding an entry is the owner's `freescope-cli instruments add`, never this test,
    because the service reads that same list to know which port the meter is on. It is read strictly: a
    registry this test cannot make sense of is an error, not a reason to skip.

    The port is looked for here rather than at import so that a default run *deselects* these two tests
    (they are hardware-marked) instead of skipping the file, and an explicit hardware run without the port
    still gets the same instruction."""
    if not PORT:
        pytest.skip("set FREESCOPE_FLUKE_PORT (for example COM6) to run the logging bench tests")
    port = normalize_port(PORT)
    entry = next((c for c in load_instruments(strict=True) if c.port == port), None)
    if entry is None:
        pytest.skip(f"no configured meter on {port}: run `freescope-cli instruments add fluke123 {port}` first")
    if entry.model != "fluke123":
        pytest.skip(f"the instrument on {port} is a {entry.model} ({entry.id}), not a Fluke 123: these tests "
                    "are written for the 123's TrendPlot and clock commands")
    return entry


@pytest.fixture
def logs_dir(tmp_path, monkeypatch) -> Path:
    """Where this test's log goes: a folder of its own in `tmp_path`, never the owner's
    `Documents\\FreeScope\\logs`. The desk config is redirected with it, all three of its folders inside
    `tmp_path`, so nothing that reads a desk config can reach the owner's folders. A bare
    `FREESCOPE_DESK_CONFIG` pointing at a file that does not exist would not be enough: `DeskConfig.load`
    falls back to the defaults, which are the owner's Documents folders."""
    folder = tmp_path / "logs"
    DeskConfig(captures_dir=tmp_path / "captures", reports_dir=tmp_path / "reports", logs_dir=folder,
               path=tmp_path / "desk.json").save()
    monkeypatch.setenv("FREESCOPE_DESK_CONFIG", str(tmp_path / "desk.json"))
    return folder


@pytest.fixture
def tell(request):
    """Write a line to the terminal even while pytest captures output: bench facts to note down."""
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")

    def write(text: str) -> None:
        if reporter is None:
            print(text)
        else:
            reporter.ensure_newline()
            reporter.write_line(text)

    return write


@pytest.fixture
def wait_s(request) -> float:
    """How long a connection or hold waits for another program's turn. This file never takes the plugin's
    default of waiting forever: a service that stops answering must not be able to hold the test away from
    the code that puts the instruments back, so the wait is capped at `_WAIT_S`, and a shorter
    `--freescope-wait-scope` is honoured. It is the broker's limit, not the test's: the test's own deadlines
    are in `_Guard`."""
    asked = request.config.getoption("--freescope-wait-scope")
    return _WAIT_S if asked is None else min(float(asked), _WAIT_S)


# ---- bounded phases ---------------------------------------------------------------------------------

@dataclass
class _Outcome:
    """One bounded phase: its worker, the signal only that worker's own `finally` sets, and how the test's
    wait ended.

    Nothing here asks `Thread.is_alive()`. On this bench's Python 3.10.11 a Ctrl-C inside `Thread.join` can
    release the thread's state lock and mark the thread stopped while its target is still running
    (`threading.py:1102-1127`), and a phase believed finished is a phase whose connections never get cut -
    which is how a restore could race a live request. So "is it still going?" is asked of the worker itself."""

    finished: threading.Event
    worker: threading.Thread | None = None
    value: Any = None
    error: BaseException | None = None
    over: bool = False
    interrupted: BaseException | None = None
    done_at: float | None = None        # monotonic time the worker's own `finally` ran
    cut: bool = False                   # its connections were cut off under it

    @property
    def running(self) -> bool:
        """Is this phase's target still going? True until it says it is done, whatever the bookkeeping says."""
        return not self.finished.is_set()

    @property
    def verified(self) -> bool:
        """Did it really finish, with a result to show? Not an error, not an interrupt, not an overrun, and
        not the `None` a phase that never finished left behind."""
        return (self.finished.is_set() and self.error is None and self.interrupted is None
                and not self.over and self.value is not None)

    def check(self) -> Any:
        """The phase's value, or whatever ended it: its own failure first, then the interrupt the test felt.
        Both are raised only after the phase's clients have been cut off and its worker has been dealt with."""
        if self.error is not None:
            raise self.error
        if self.interrupted is not None:
            raise self.interrupted
        return self.value


class _Guard:
    """Every service phase of a bench test, on a daemon thread of its own with a wall-clock deadline.

    `wait_s` is a promise the broker keeps only while it is answering: `_request` puts no client-side deadline
    on a `hello`, an `acquire`, a shared request outside a hold, or a Fluke request before its `started`
    frame. So no service call here is left as a plain one: each runs on a worker the test waits for in
    slices, and a worker that runs past its budget - or that a Ctrl-C interrupts - has its connections cut
    under it with `abort()`, which wakes the blocked read and unwinds the local hold. A connection that has
    been cut is never used again: recovery opens a fresh one, whose own `hello` is cancellable and whose
    client is closed by whoever reaches it first. Overrun is recorded when the deadline passes, not decided
    afterwards from whether the thread happens to look alive, and every client close gets the same
    treatment, so one blocked close cannot leave the others open on the service."""

    def __init__(self, tell) -> None:
        self.tell = tell
        self.problems: list[str] = []
        self.interrupt: BaseException | None = None
        self.aborted: set[int] = set()

    # ---- one phase ---------------------------------------------------------------------------------------

    def spawn(self, target: Callable[[], Any], what: str) -> _Outcome:
        """Start one phase on its own daemon thread. It reports done from its own `finally`, which is the
        only thing anyone later asks about it."""
        out = _Outcome(finished=threading.Event())

        def run() -> None:
            try:
                out.value = target()
            except BaseException as e:  # noqa: BLE001 - the main thread reports it, after it has recovered
                out.error = e
            finally:
                out.done_at = time.monotonic()
                out.finished.set()

        out.worker = threading.Thread(target=run, name=what, daemon=True)
        out.worker.start()
        return out

    def phase(self, target: Callable[[], Any], what: str, budget_s: float, *,
              aborts: tuple[object, ...] = (), stop: Callable[[], None] | None = None) -> _Outcome:
        """Run one phase and wait for it at most `budget_s` seconds, in slices: a Ctrl-C lands in this thread
        and gets the same cancellation as a deadline, instead of landing inside `Thread.join`."""
        deadline = time.monotonic() + budget_s     # fixed before the worker exists
        out = self.spawn(target, what)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or out.finished.wait(min(_JOIN_SLICE_S, remaining)):
                    break
        except BaseException as e:          # noqa: BLE001 - Ctrl-C lands here, not in the worker
            out.interrupted = e
        if out.running and time.monotonic() >= deadline:
            out.over = True                 # decided at the deadline, whatever that worker does afterwards
        if out.running:                     # overrun or interrupt: the target may still be at the bench
            self.cancel(out, what, aborts=aborts, stop=stop)
        if out.done_at is not None and out.done_at > deadline:
            out.over = True                 # it did finish, but after its deadline: still an overrun
        if out.over:
            self.problems.append(f"{what} overran its {budget_s:g} s deadline"
                                 + (" and its connections had to be cut off" if out.cut else ""))
        if out.interrupted is not None:
            self.interrupt = self.interrupt or out.interrupted
        return out

    def cancel(self, out: _Outcome, what: str, *, aborts: tuple[object, ...] = (),
               stop: Callable[[], None] | None = None) -> _Outcome:
        """Stop the worker, cut its connections off, and never wait long for either. Judged by the worker's
        own done signal, so an interrupt that leaves the thread looking finished cannot skip the abort."""
        if out.running:
            self.tell(f"{what} is still running: asking it to stop")
            if stop is not None:
                with contextlib.suppress(BaseException):
                    stop()
            self._wait(out, _STOP_JOIN_S)
        if out.running:
            self.tell(f"{what} has not stopped: cutting its connections off")
            out.cut = bool(aborts)
            for client in aborts:
                self.cut(client, what)
            self._wait(out, _STOP_JOIN_S)
        if out.running:
            self.tell(f"{what} is still running after being cut off; its connections stay cut")
            out.over = True             # never finished: whoever asked keeps its failure, whatever it did next
        return out

    def _wait(self, out: _Outcome, seconds: float) -> None:
        """Wait for a worker's own done signal in slices, and keep whatever interrupt arrives - on the phase
        and on the guard, so a Ctrl-C felt during any cleanup wait is re-raised at the end, never dropped. A
        second Ctrl-C must not skip the rest of the cleanup."""
        deadline = time.monotonic() + seconds
        try:
            while not out.finished.wait(_JOIN_SLICE_S):
                if time.monotonic() >= deadline:
                    return
        except BaseException as e:      # noqa: BLE001 - recorded here, re-raised once cleanup is done
            out.interrupted = out.interrupted or e
            self.interrupt = self.interrupt or e

    # ---- connections -------------------------------------------------------------------------------------

    @staticmethod
    def _links(client: object) -> set[int]:
        """Everything that stands for this one connection: a `Scope` and its transport are the same socket,
        and a phase is handed whichever of the two can answer `abort()`."""
        links = {id(client)}
        transport = getattr(client, "transport", None)
        if transport is not None:
            links.add(id(transport))
        return links

    def cut(self, client: object, why: str) -> None:
        """Cut one connection off and remember it: an aborted client cannot be reused, so recovery opens a
        fresh one in its place."""
        links = self._links(client)
        if not links & self.aborted:
            self.aborted |= links
            self.tell(f"cutting off the connection used by {why}")
            self.tell("NOTE: this test interrupted "
                      f"{why} with its socket cut under it; if that program is still running, check the "
                      "instrument before starting another run")
        target = getattr(client, "transport", client)
        with contextlib.suppress(Exception):
            target.abort()          # type: ignore[attr-defined]

    def usable(self, client: object) -> bool:
        """Can this connection still be used - is it open and never cut off?"""
        return client is not None and not (self._links(client) & self.aborted)

    def was_cut(self, client: object) -> bool:
        """Was this connection - or the transport underneath it - cut off mid-request? A connection that was
        is not the one to trust with putting an instrument back, even when the phase that was cut was a
        different client's: the instrument itself is in a state nobody has looked at."""
        return client is not None and bool(self._links(client) & self.aborted)

    def open(self, open_client: Callable[..., Any], name: str, budget_s: float = _OPEN_JOIN_S):
        """One client of the service, opened under a deadline with its socket cancellable, and handed to
        whoever gets there first.

        `Scope.open` and `Fluke123.connect` take `cancel` and `on_socket` for exactly this: another thread
        sets `cancel` and closes every socket the connect has been given, and a `hello` waiting for the lock
        ends as `DsoError("cancelled")` instead of falling back to USB. If the open comes back after the test
        has given up on it, the opener closes it - who owns the client is decided under a lock, so it is
        never left unclosed and never closed twice."""
        box: dict[str, Any] = {}
        given_up = [False]
        owner = threading.Lock()
        cancel = threading.Event()
        sockets: list[Any] = []

        def opened() -> None:
            client = open_client(name, cancel, sockets.append)
            with owner:                       # the caller may already have walked away from this open
                late = given_up[0]
                if not late:
                    box["client"] = client
            if late:                          # nobody else will ever see it: this worker closes it, bounded
                self.close(client, f"the late {name}")

        outcome = self.phase(opened, f"opening {name}", budget_s)
        with owner:
            client = box.get("client")
            if client is None:
                given_up[0] = True            # from here the opener owns whatever turns up
        if client is None:
            cancel.set()
            for sock in sockets:              # a `hello` still queued is ended by its socket going away
                with contextlib.suppress(OSError):
                    sock.close()
            self._wait(outcome, _CLOSE_JOIN_S)   # a late client lands and is closed by its own worker
            self.problems.append(f"could not open {name}: "
                                 f"{outcome.error or outcome.interrupted or 'it never came back'}")
        return client

    # ---- teardown ----------------------------------------------------------------------------------------

    def close(self, client: object, what: str) -> None:
        """One client's close, bounded and guaranteed: a close that blocks is cut off and reported, and the
        next client is still closed."""
        outcome = self.phase(lambda: client.close(), f"closing {what}", _CLOSE_JOIN_S, aborts=(client,))
        if outcome.error is not None:
            self.problems.append(f"{what} did not close cleanly: {outcome.error}")

    def finish(self, primary: BaseException | None) -> None:
        """Fail for anything the bench was left in - and for a Ctrl-C that arrived during cleanup - with the
        test's own failure kept in the message."""
        if self.problems:
            what = "" if primary is None else f" (the test itself failed with {primary!r})"
            raise AssertionError("; ".join(self.problems) + what)
        if self.interrupt is not None:
            raise self.interrupt


# ---- bench helpers ---------------------------------------------------------------------------------

def _fluke_bench():
    """The other Fluke bench tests' module, for their mode guards. Imported inside the tests, not at the top
    of this file: that module skips itself when FREESCOPE_FLUKE_PORT is unset, and this one has to collect
    without it so the default run deselects these tests."""
    import test_fluke123_hw
    return test_fluke123_hw


def _on_wait(tell, what: str, seen: list[dict] | None = None):
    """Says who has the instrument, as the pytest plugin does, so a bench run is never silent, and keeps
    what the broker said for a test that has to prove it queued behind a named holder."""
    def notice(holder: dict | None) -> None:
        if holder:
            if seen is not None:
                seen.append(dict(holder))
            tell(f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with {what}")
        else:
            tell(f"waiting for {what}")

    return notice


def _open_scope(name: str, wait_s: float, tell, *, strict: bool = False,
                seen: list[dict] | None = None, cancel: threading.Event | None = None,
                on_socket: Callable[[Any], None] | None = None) -> Scope:
    """One shared client of the scope service, named so `freescope-cli status` says what is using the
    scope. `share=True` is what lets the log, the generator connection and the second connection take
    turns; `service_only=True` is how `freescope-cli log` opens (ruling L9): never a fallback to USB.
    `strict=True` is for the connection that changes the scope: a write the scope does not take is an error
    there, not a warning in the log. `cancel`/`on_socket` are the library's own hooks for ending an open that
    is waiting - for the lock or for an answer that never comes - from another thread."""
    return Scope.open(None, kind="client", share=True, service_only=True, strict=strict, name=name,
                      wait_s=wait_s, on_wait=_on_wait(tell, "the scope", seen),
                      cancel=cancel, on_socket=on_socket)


def _connect_meter(entry: InstrumentConfig, name: str, wait_s: float, tell, *,
                   cancel: threading.Event | None = None,
                   on_socket: Callable[[Any], None] | None = None) -> Fluke123:
    """The meter as a log connects to it: through the service, shared, on the port the instrument list
    gives it (ruling L3). Closing it ends the session through the client, which leaves the meter at 1200."""
    return Fluke123.connect(entry.id, kind="client", share=True, name=name, wait_s=wait_s,
                            on_wait=_on_wait(tell, f"the meter ({entry.id})"), expect_port=entry.port,
                            cancel=cancel, on_socket=on_socket)


def _scope_opener(wait_s: float, tell, *, strict: bool = False, seen: list[dict] | None = None):
    """How the guard opens one scope client for this test: it names the client as the guard chose to name it
    and makes its `hello` cancellable, so an open that never answers can be ended and its socket closed."""
    def open_one(name: str, cancel: threading.Event, on_socket: Callable[[Any], None]) -> Scope:
        return _open_scope(name, wait_s, tell, strict=strict, seen=seen, cancel=cancel, on_socket=on_socket)

    return open_one


def _meter_opener(entry: InstrumentConfig, wait_s: float, tell):
    """The same for one meter connection, on the port the instrument list gives it."""
    def open_one(name: str, cancel: threading.Event, on_socket: Callable[[Any], None]) -> Fluke123:
        return _connect_meter(entry, name, wait_s, tell, cancel=cancel, on_socket=on_socket)

    return open_one


def _hold(scope: Scope):
    """The scope's own hold, as `HantekSource.hold` takes it: a service client holds through the broker (on
    the finite `wait_s` its connection was opened with), and a client that is not through the service has
    nothing to hold. These tests are always service clients (ruling L9); the fallback is only so that a
    simulated run of this file cannot fail on a missing method."""
    hold = getattr(scope.transport, "hold", None)
    return contextlib.nullcontext() if hold is None else hold()


def _need_running(scope: Scope) -> None:
    if not scope.running:
        pytest.skip("the scope is stopped: press Run on it and rerun. A stopped scope hands out its frozen "
                    "frame, so a logged measurement would be a measurement of nothing")


def _need_channel_on(scope: Scope, channel: int) -> None:
    if not scope.channel(channel).enabled:
        pytest.skip(f"CH{channel} is off on the scope: switch it on (it carries the 1 kHz reference the log's "
                    "hantek.ch1.freq column reads) and rerun")


def _same_setting(want: str, got: str | None) -> bool:
    """One setting as the scope would compare it: numbers with the tolerance the library restores with (the
    scope snaps some values), everything else as the same words."""
    if got is None:
        return False
    try:
        return math.isclose(float(want), float(got), rel_tol=0.01, abs_tol=1e-9)
    except ValueError:
        return want.strip().upper() == got.strip().upper()


def _diff_settings(saved: dict[str, str], back: dict[str, str]) -> dict[str, tuple[str, str | None]]:
    """The saved settings the scope does not now report, each as (what it was, what it says now)."""
    return {key: (want, back.get(key)) for key, want in saved.items() if not _same_setting(want, back.get(key))}


def _wrong_words(wrong: dict[str, tuple[str, str | None]]) -> str:
    """The settings that did not go back, as they read now and as they were."""
    return ", ".join(f"{key} is {got!r}, was {want!r}" for key, (want, got) in wrong.items())


def _set_generator(scope: Scope, tell) -> None:
    """Modulation and burst off, 1.3 kHz at 0.2 V, output on. Called inside the caller's hold, and on a
    strict connection, so a write the scope refuses is an error the test still undoes."""
    scope.gen.modulate_off()
    scope.gen.burst_off()
    kept = scope.gen.set("sine", _GEN_FREQ, _GEN_AMPLITUDE)
    scope.gen.enabled = True
    tell(f"generator: {kept['shape']} {kept['freq']:g} Hz at {kept['amplitude']:g} V, output on")


def _need_meter_shows_A(meter: Fluke123, tell) -> None:
    """Input A must be showing the generator before the log starts, because `A.main` is the column the log
    reads and at this bench's 20 us/div it shows nothing at all.

    Only the bench states this test knows about are skipped, and they are read from the meter's own QS: an
    input A that is off, and a timebase too fast to show 1.3 kHz. Anything the QS cannot explain - a
    truncated block, a setting the map does not know how to decode - travels up as the error it is."""
    settings = decode_settings(meter.setup().raw)
    if "A" not in active_channels(settings):
        pytest.skip(f"input A is off on the meter ({settings.get('A', 'not reported')}): put it on the "
                    "generator output, with manual ranging and A about 200-500 mV/div, and rerun")
    per_div = _timebase_per_div(settings)
    if per_div is not None and per_div * 10 < _MIN_RECORD_S:
        pytest.skip(f"the meter's timebase is {settings['Timebase']}, a {per_div * 1e4:g} ms record, which "
                    "cannot show 1.3 kHz well enough: set it to 0.5 ms/div (up to 5 ms/div), manual ranging, "
                    "A about 200-500 mV/div, not on HOLD, and rerun")
    deadline = time.monotonic() + _CATCH_UP_S
    while True:
        value = meter.readings(["A.main"])["A.main"]
        if value is not None:
            tell(f"meter A reads {value:.4g} V (timebase {settings.get('Timebase', 'not reported')}, "
                 f"range {settings.get('A range', 'not reported')})")
            return
        if time.monotonic() > deadline:
            pytest.skip("the meter shows no reading on A (---- or OL) with the generator at 1.3 kHz and 0.2 V: "
                        "set its timebase to 0.5 ms/div (up to 5 ms/div), manual ranging, A about "
                        "200-500 mV/div, not on HOLD, and rerun")
        time.sleep(1.0)


def _timebase_per_div(settings: dict[str, str]) -> float | None:
    """The meter's decoded `Timebase` ("0.5 ms/div") as seconds per division, or None when its QS does not
    say - which is not a bench state this test can name, so it is not a skip either."""
    text = settings.get("Timebase") or ""
    if not text.endswith("/div"):
        return None
    number, _, unit = text[:-len("/div")].rpartition(" ")
    return None if unit not in _TIME_UNITS_S else float(number) * _TIME_UNITS_S[unit]


def _calibrate(sources: dict[str, Any], readings: dict[str, list[str]],
               tell) -> tuple[float, dict[str, float]]:
    """What a row costs on this bench, timed the way `LogRunner` takes one - each instrument held for its
    own turn while its settings, identity and readings are asked for.

    Returns the slowest whole row, which sets the cadence, and the longest turn of each instrument within one
    hold, kept apart. The second connection's queue allowance is the Hantek's own turn: the log holds the
    scope, so a slow meter turn must not widen the bound on the scope's queue, and a fast meter must not make
    the Hantek bound look wider than the meter's turn."""
    rows: list[float] = []
    turns: dict[str, list[float]] = {ident: [] for ident in sources}
    for _ in range(_ROW_TRIES):
        started = time.monotonic()
        for ident, source in sources.items():
            queued = time.monotonic()
            with source.hold(MAX_ROW_WAIT_S):
                granted = time.monotonic()
                source.snapshot()
                source.identity()
                source.read(readings[ident])
            released = time.monotonic()
            turns[ident].append(released - granted)
            tell(f"{ident}: waited {granted - queued:.2f} s for its turn, used it for "
                 f"{released - granted:.2f} s")
        rows.append(time.monotonic() - started)
    return max(rows), {ident: max(seen) for ident, seen in turns.items()}


def _read_csv(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """A log's CSV as its header and one dict of cells per row; an empty cell is the empty string."""
    with csv_path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        return list(reader.fieldnames or []), list(reader)


def _journal_kinds(journal_path: Path) -> dict[str, int]:
    """What the log's journal has to say, counted by kind: the bench's own record of what went wrong."""
    counts: dict[str, int] = {}
    with journal_path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                kind = json.loads(line).get("kind", "?")
                counts[kind] = counts.get(kind, 0) + 1
    return counts


# ---- putting the instruments back ---------------------------------------------------------------------

def _apply_and_confirm(scope: Scope, saved: dict[str, str], name: str, keys: tuple[str, ...],
                       tell) -> str:
    """One restore attempt, all of it inside one hold: the settings that cannot cause a jam - the generator
    and the measurement panel - applied, and everything in `keys` read back.

    The memory depth and the run state are only ever read back, never written here. A `measure` that finishes
    puts both back itself; they can differ only when one was cut off mid-transfer, and then a depth write or a
    run-cycle in front of the unfinished transfer is the jam of docs/hardware-notes.md section 8 - and nothing
    a client of the service can see proves that transfer is over. So a difference there is reported, with the
    recovery capture to run first, rather than written over.

    Returns CONFIRMED when the scope reports every one of them as it did before this test started, otherwise
    what is still not right, in words."""
    with _hold(scope):
        safe = {key: value for key, value in saved.items() if key not in ACQUISITION_KEYS}
        scope.apply_settings(safe)
        back = scope.settings(keys)
    wrong = _diff_settings(saved, back)
    if wrong:
        return _wrong_words(wrong)
    tell(f"{name}: the saved settings are back and read back that way")
    return CONFIRMED


def _stopped_words(outcome: _Outcome) -> str:
    """Why a phase never answered: the error it raised, the interrupt that ended the wait, or its deadline."""
    if outcome.error is not None:
        return f"it failed with {type(outcome.error).__name__}: {outcome.error}"
    if outcome.interrupted is not None:
        return f"a {type(outcome.interrupted).__name__} in the test's own thread ended the wait"
    return "it was still running when its deadline ran out and had to be cut off"


def _unconfirmed_words(outcome: _Outcome, note: Any) -> str:
    """What an attempt said about not confirming, or - if it never got to say anything - why not."""
    if isinstance(note, str) and note != CONFIRMED:
        return note
    return _stopped_words(outcome)


def _by_hand_words(saved: dict[str, str], keys: tuple[str, ...]) -> str:
    """How to put the scope's settings back by hand, in the order it is safe to do it.

    Every command goes through `freescope-cli raw`, which sends what it is given and answers `ok` without
    checking anything, so each write is followed by its own readback. A CLI that cannot reach the service
    opens the scope over USB itself, so the text says the service has to be running. The modulation
    depth/deviation header holds whichever modulation type is selected - the snapshot keeps one value per
    type - so each type is selected, written and read back in turn, and the saved type is selected last.

    The memory depth and the run state come last and are read back first: a difference means a measurement
    was cut off mid-transfer, and writing either in front of that unfinished transfer is the jam of
    docs/hardware-notes.md section 8. So the text points to that section's attended procedure - read an
    outstanding tail out without a run-cycle, or recover a jam at the interrupted transfer's own depth, which
    is 4000 for every transfer this test starts - and gates both writes on a normal frame coming back."""
    def raw(cmd: str) -> str:
        return f'freescope-cli raw "{cmd}"'

    steps: list[str] = []
    mode = saved.get(MODE_TYPE_KEY)
    for key, value in saved.items():
        header, _, kind = key.partition("@")
        if key in ACQUISITION_KEYS or header == MODE_TYPE_KEY or header not in keys:
            continue                    # the modulation type and the acquisition keys go in their own places
        if kind:                        # the bank the next value lands in: confirmed before it is written
            steps.append(raw(_write_cmd(MODE_TYPE_KEY, kind)))
            steps.append(f"{raw(_query_cmd(MODE_TYPE_KEY))} (expect {kind}; stop here if it is not)")
        steps.append(raw(_write_cmd(header, value)))
        steps.append(f"{raw(_query_cmd(header))} (expect {value})")
    if mode is not None:
        steps.append(raw(_write_cmd(MODE_TYPE_KEY, mode)))
        steps.append(f"{raw(_query_cmd(MODE_TYPE_KEY))} (expect {mode})")
    text = ("With the FreeScope service running (freescope-cli status shows it; without it `raw` opens the "
            "scope over USB directly), put these back one at a time, reading each back: " + "; ".join(steps))
    acquisition = [key for key in ACQUISITION_KEYS if key in saved and key in keys]
    if acquisition:
        expect = ", ".join(f"{key} {saved[key]}" for key in acquisition)
        text += ("; then read the memory depth and run state back with "
                 + " and ".join(raw(_query_cmd(key)) for key in acquisition)
                 + f" (saved: {expect}). If they match, nothing more is needed. If not, a measurement was cut "
                 "off mid-transfer, and the scope may still have the rest of that 4K frame on its wire (every "
                 "transfer this test starts is 4K: `Scope.measure` reads 4000 points). Do NOT write the depth "
                 "or run state, and do not start a capture, before working through docs/hardware-notes.md "
                 "section 8 (\"Abandoned deep transfers and depth settling\") at the bench: read the "
                 "outstanding tail out without a run-cycle if one is there; if the scope answers only empty "
                 "packets it is jammed, and section 8's recovery is the interrupted transfer's own depth (4000) "
                 "and a run-cycle. Only once a normal frame comes back, "
                 + "; ".join(f"{raw(_write_cmd(key, saved[key]))} then {raw(_query_cmd(key))}"
                             for key in acquisition))
    return text


def _restore_scope_settings(scope: Scope | None, fresh_open: Callable[..., Any], saved: dict[str, str],
                            keys: tuple[str, ...], name: str, guard: _Guard, tell,
                            scope_clients: tuple[object, ...] = ()) -> None:
    """Put the scope's saved settings back and prove it, each attempt in one hold under its own deadline:
    this test's own strict connection first, then a freshly opened one. A fresh connection is used straight
    away when any of this test's scope connections was cut off - the client whose request was aborted
    mid-flight is not the one to trust with the fix, and neither is any other client of that same scope,
    because it is the instrument that is in a state nobody has looked at.

    Only a completed attempt with an explicit CONFIRMED counts: an error, an interrupt, an overrun or a
    missing result is retried on the fresh connection, and what that leaves unconfirmed is a failure naming
    the readbacks, the recovery capture and the commands to do it by hand."""
    attempts: list[tuple[str, Scope]] = []
    if any(guard.was_cut(client) for client in scope_clients):
        tell(f"{name}: a scope connection of this test was cut off, so the settings are put back on a fresh "
             "strict one")
    elif guard.usable(scope):
        attempts.append(("this test's connection", scope))
    else:
        tell(f"{name}: this test's own scope connection cannot be used (cut off, or never opened), so the "
             "settings are restored on a fresh one")
    for where, client in attempts:
        outcome = guard.phase(lambda: _apply_and_confirm(client, saved, where, keys, tell),
                              f"restoring the {name} on {where}", _RESTORE_JOIN_S, aborts=(client,))
        if outcome.verified and outcome.value == CONFIRMED:
            return
        tell(f"the {name} is not confirmed back yet ({_unconfirmed_words(outcome, outcome.value)})")
    fresh = guard.open(fresh_open, "freescope-log-hw-scope-restore")
    if fresh is None:
        guard.problems.append("THE SCOPE'S SETTINGS ARE UNCONFIRMED: they could not be put back on this test's "
                              "connection and no connection could be opened to do it. "
                              + _by_hand_words(saved, keys))
        return
    try:
        outcome = guard.phase(lambda: _apply_and_confirm(fresh, saved, "a fresh connection", keys, tell),
                              f"restoring the {name} on a fresh connection", _RESTORE_JOIN_S, aborts=(fresh,))
        if outcome.verified and outcome.value == CONFIRMED:
            return
        detail = _unconfirmed_words(outcome, outcome.value)
        guard.problems.append("THE SCOPE'S SETTINGS ARE UNCONFIRMED: they are not back as they were, and a "
                              f"fresh connection could not confirm it either ({detail}). "
                              + _by_hand_words(saved, keys))
    finally:
        guard.close(fresh, "the fresh scope restore connection")


def _sync_and_confirm(meter: Fluke123, name: str, tell) -> str:
    """`clock --sync` on one connection, then the meter's own clock read back: the meter keeps whole
    seconds, so this close to the PC's is what a set clock looks like. Returns CONFIRMED, or why it is not."""
    was = meter.sync_clock()
    back = meter.clock()
    off_s = (back - datetime.now()).total_seconds()
    if abs(off_s) > _CLOCK_CONFIRM_S:
        return (f"{name} set the clock but the meter reads {back.isoformat(timespec='seconds')}, "
                f"{off_s:+.1f} s from this computer's")
    tell(f"the meter's clock is back at the PC's: it had been {was.isoformat()}, it reads "
         f"{back.isoformat(timespec='seconds')} ({off_s:+.1f} s)")
    return CONFIRMED


def _clock_by_hand(port: str) -> str:
    """The command that sets the meter's clock at the bench, and the condition under which it is the right one
    to run: through the service, which means the service has to be up and that port has to be the meter's
    configured port. A port nothing is configured on makes the CLI open the serial port itself."""
    return (f"run `freescope-cli fluke --port {port} clock --sync` with the FreeScope service running and "
            f"{port} configured as this meter's port - that is what makes the command go through the service; "
            f"{port} as an unconfigured port makes the CLI open the serial port itself")


def _restore_meter_clock(meter: Fluke123 | None, fresh_open: Callable[..., Any], port: str,
                         guard: _Guard, tell) -> None:
    """Set the meter's clock back to this computer's and prove it, each attempt under its own deadline: this
    test's own connection first, then a freshly opened one - the only choice after that connection has been
    cut off, and the right one after an interrupt inside a service RPC has dropped the socket.

    Only a completed attempt with no error, no interruption and no overrun, that came back with an explicit
    CONFIRMED, counts as the clock being back: a raised RPC error, a phase that never answered and a phase
    that answered with nothing are all retried on the fresh client. A clock neither attempt confirms is a
    failure naming the command that fixes it by hand."""
    attempts: list[tuple[str, Fluke123]] = []
    if guard.usable(meter):
        attempts.append(("this test's connection", meter))
    else:
        tell("clock: this test's own meter connection cannot be used (cut off, or never opened), so the "
             "clock is restored on a fresh one")
    for where, client in attempts:
        outcome = guard.phase(lambda: _sync_and_confirm(client, where, tell),
                              f"setting the meter clock back on {where}", _SYNC_JOIN_S, aborts=(client,))
        if outcome.verified and outcome.value == CONFIRMED:
            return
        tell(f"the meter's clock is not back yet ({_unconfirmed_words(outcome, outcome.value)})")
    fresh = guard.open(fresh_open, "freescope-log-hw-clock")
    if fresh is None:
        guard.problems.append("THE METER'S CLOCK IS UNCONFIRMED: it could not be set back to this computer's "
                              f"and no connection could be opened to do it. To fix it by hand, {_clock_by_hand(port)}")
        return
    try:
        outcome = guard.phase(lambda: _sync_and_confirm(fresh, "a fresh connection", tell),
                              "setting the meter clock back on a fresh connection", _SYNC_JOIN_S,
                              aborts=(fresh,))
        if outcome.verified and outcome.value == CONFIRMED:
            return
        detail = _unconfirmed_words(outcome, outcome.value)
        guard.problems.append("THE METER'S CLOCK IS UNCONFIRMED: it is not back at this computer's, and a "
                              f"fresh connection could not confirm it either ({detail}). To fix it by hand, "
                              f"{_clock_by_hand(port)}")
    finally:
        guard.close(fresh, "the fresh clock restore connection")


# ---- the tests -------------------------------------------------------------------------------------

def test_hw_log_hantek_and_fluke(meter_entry: InstrumentConfig, logs_dir: Path, tell, wait_s: float) -> None:
    """Scope mode. A 30 s log of `hantek:ch1.freq` and `<meter>:A.main` through the real service, with a
    second connection taking its own turn on the scope while the log runs.

    What a row costs on this bench is measured first, and rows are then asked for every 1.5 times the
    slowest one (never faster than once a second), so 30 s holds `30 / interval` rows and the test expects
    that number within 2 of the unrounded figure. The Hantek column is CH1's 1 kHz reference, so every value
    in it is within 2 % of 1 kHz; the meter's column must hold at least one reading. The sidecar must name
    both instruments and say the log ended on its duration.

    The second connection is another shared client of the same scope. It waits for the log to be inside a
    hold in which it is *sampling* - not the startup hold, which only reads settings - and asks for the
    scope then, so it really queues behind the log. That is proved with the broker's own words: the probe's
    `on_wait` notice has to name the log's client as the holder. Its wait must then fit inside one
    independently calibrated Hantek turn plus 0.5 s, and its measurement is timed on its own and has to come
    back with a real 1 kHz frequency: a probe that never measured, or measured nothing, is a failure rather
    than a passed bound. The log's hold gains only two stamps, a dict, an attribute and an event from the
    wrapper that announces it - no handshake with the probe, which would hold the scope longer.

    Changes the Hantek's generator and everything `Scope.measure` borrows (`:MEASure:ENABle`, `:RUNning` and
    the depth it sets for its read), and puts all of that back and reads it back whatever happens, under the
    same deadlines as the rest of the test. The generator and the measurement panel are written back and read
    back; the depth and the run state are only read back - a finished `measure` restores them itself, and
    writing them in front of a transfer an aborted one left unfinished is the jam of docs/hardware-notes.md
    section 8 - so a difference there is a failure pointing to that section's procedure first. A restore
    starts on a fresh strict connection whenever any of this test's scope connections was cut off.
    The meter is only read.
    """
    guard = _Guard(tell)
    opened: list[tuple[Any, str]] = []
    saved: dict[str, str] = {}          # filled the moment the snapshot is whole, before anything is written
    failure: list[BaseException] = []

    def keep(client: Any, what: str) -> Any:
        """Every client this test opens is registered the moment it opens, so a later failure - or a client
        that will not close - never leaves an earlier connection sitting on the service."""
        opened.append((client, what))
        return client

    def open_client(factory: Callable[..., Any], name: str, what: str) -> Any:
        """One client of the service, opened under the guard's deadline with its `hello` cancellable, and
        registered the moment it opens. An open that never answers is the test's own failure, and the guard
        has already kept why; whatever clients it did get are closed on the way out."""
        client = guard.open(factory, name)
        if client is None:
            raise AssertionError(f"never got {what}")
        return keep(client, what)

    try:
        # the opens are guarded like everything else: a service that hangs on a `hello` has to end this test
        # with whatever it had already opened closed, not hang it before teardown can start
        log_scope = open_client(_scope_opener(wait_s, tell), LOG_CLIENT, "the log's scope connection")
        gen_scope = open_client(_scope_opener(wait_s, tell, strict=True), "freescope-log-hw-generator",
                                "the generator scope connection")
        probe_waits: list[dict] = []
        probe_scope = open_client(_scope_opener(wait_s, tell, seen=probe_waits), "freescope-log-hw-probe",
                                  "the probe's scope connection")
        meter = open_client(_meter_opener(meter_entry, wait_s, tell), LOG_CLIENT, "the meter connection")
        log_client_id = getattr(log_scope.transport, "client_id", None)

        def setup() -> dict[str, str]:
            """The guards, then the generator and what `measure` borrows snapshotted and changed in one hold:
            nothing can move them between the two. The snapshot is registered before the first write, so a
            change that fails half-way still has everything it changed to undo. The stop flag is checked
            again after the meter guard and before the first write: a phase that was told to stop while it was
            queued for the meter must not go on to change the scope once it finally gets its turn."""
            _fluke_bench()._need_scope_mode(meter)
            with _hold(log_scope):
                _need_running(log_scope)
                _need_channel_on(log_scope, 1)
            if setup_stopped.is_set():
                raise AssertionError("the setup was stopped before it changed the scope")
            with _hold(gen_scope):
                state = gen_scope.settings(GENERATOR_KEYS + MEASURE_KEYS)
                saved.update(state)                         # from here the scope may have been changed
                if setup_stopped.is_set():                  # told to stop while it waited for the hold or read
                    raise AssertionError("the setup was stopped before it changed the scope")
                _set_generator(gen_scope, tell)
            panel = state[":MEASure:ENABle"]
            tell(f"measurement panel was {panel}: the scope's screen is left as it was"
                 + (" (measure turns it on while it works)" if panel.strip().upper() in ("0", "OFF") else ""))
            return state

        setup_stopped = threading.Event()
        guard.phase(setup, "the bench setup", _SETUP_JOIN_S, stop=setup_stopped.set,
                    aborts=(log_scope, gen_scope, meter)).check()
        time.sleep(_SETTLE_S)
        guard.phase(lambda: _need_meter_shows_A(meter, tell), "waiting for meter input A", _AWAIT_JOIN_S,
                    aborts=(meter,)).check()

        sources: dict[str, Any] = {"hantek": HantekSource(log_scope),
                                   meter_entry.id: FlukeSource(meter, meter_entry.id)}
        readings = {"hantek": ["ch1.freq"], meter_entry.id: ["A.main"]}
        row_s, turns_s = guard.phase(lambda: _calibrate(sources, readings, tell), "timing a row",
                                     _CALIBRATE_JOIN_S, aborts=(log_scope, meter)).check()
        turn_s = turns_s["hantek"]          # the scope's own turn: that is the queue the probe waits in
        interval_s = max(1.5 * row_s, _MIN_INTERVAL_S)
        tell(f"row time {row_s:.2f} s (a Hantek turn {turn_s:.2f} s, a meter turn "
             f"{turns_s[meter_entry.id]:.2f} s): rows every {interval_s:.2f} s for {_LOG_DURATION_S:g} s")

        definition = LogDefinition(
            name="bench log",
            readings=(ReadingRef.parse("hantek:ch1.freq"), ReadingRef.parse(f"{meter_entry.id}:A.main")),
            interval_s=interval_s, duration_s=_LOG_DURATION_S)
        writer = CsvLogWriter(logs_dir, definition, sources, started=pc_now(),
                              units=header_units(definition, sources))

        turns: list[dict[str, Any]] = []
        sampling = threading.Event()

        class _AnnouncedHantek(HantekSource):
            """The log's Hantek source, recording every hold it is granted and announcing it the moment it
            has it. Inside the hold that is two stamps, a dict, one attribute and one event: nothing waits on
            the probe, which would keep the scope longer than the log needs it. Its `read` marks the turn as
            one the log is sampling in, and that is the turn the probe is aimed at."""

            def hold(self, hold_wait_s: float | None = None):
                base = super().hold(hold_wait_s)

                @contextlib.contextmanager
                def announced():
                    with base:
                        turn = {"granted": time.monotonic(), "released": None, "sampling": False}
                        turns.append(turn)
                        self.turn = turn
                        try:
                            yield
                        finally:
                            turn["released"] = time.monotonic()
                            self.turn = None

                return announced()

            def read(self, readings: list[str]):
                turn = getattr(self, "turn", None)
                if turn is not None and not turn["sampling"]:
                    turn["sampling"] = True
                    sampling.set()
                return super().read(readings)

        runner = LogRunner(definition, {"hantek": _AnnouncedHantek(log_scope),
                                        meter_entry.id: sources[meter_entry.id]}, writer)

        probe_result: dict[str, Any] = {}
        probe_errors: list[BaseException] = []
        log_over = threading.Event()

        def probe() -> None:
            """One measurement from the probe connection, asked for while the log is sampling."""
            deadline = time.monotonic() + _PROBE_START_S
            while not sampling.is_set():
                if log_over.is_set() or time.monotonic() > deadline:
                    return
                time.sleep(0.05)
            source = HantekSource(probe_scope)
            queued = time.monotonic()
            with source.hold(wait_s):
                granted = time.monotonic()
                value, why = source.read(["ch1.freq"])["ch1.freq"]
                finished = time.monotonic()
            probe_result.update({"queue_s": granted - queued, "measure_s": finished - granted,
                                 "finished_at": finished, "value": value, "why": why})
            tell(f"probe during the log: waited {granted - queued:.2f} s for its turn on the scope "
                 f"(a calibrated turn is {turn_s:.2f} s), measured in {finished - granted:.2f} s"
                 + (f", ch1.freq {value:.1f} Hz" if value is not None else f", no reading ({why})"))

        def guarded_probe() -> None:
            try:
                probe()
            except BaseException as e:      # noqa: BLE001 - the main thread reports it after it has recovered
                probe_errors.append(e)

        reason_box: dict[str, str] = {}

        def run_log() -> None:
            reason_box["reason"] = runner.run()

        probe_outcome = guard.spawn(guarded_probe, "bench-log-probe")
        try:
            logged = guard.phase(run_log, "the log", _LOG_START_JOIN_S + _LOG_DURATION_S + 4 * interval_s,
                                 stop=runner.stop, aborts=(log_scope, meter))
        finally:
            log_over.set()
            log_ended_at = time.monotonic()
            probe_outcome = guard.cancel(probe_outcome, "the probe", aborts=(probe_scope,))
        if probe_outcome.over:
            guard.problems.append("the probe was still measuring when the log ended and had to be cut off: "
                                  "it is still holding a request open on the service")
        logged.check()
        if probe_errors:
            raise probe_errors[0]

        header, cells = _read_csv(writer.csv_path)
        meta = json.loads(writer.sidecar_path.read_text(encoding="utf-8"))
        hantek_column, meter_column = "hantek.ch1.freq [Hz]", f"{meter_entry.id}.A.main"
        assert hantek_column in header and meter_column in header, header
        assert meta["stop_reason"] == "duration", meta
        assert meta["rows"] == len(cells), f"the sidecar says {meta['rows']} rows, the CSV has {len(cells)}"
        assert writer.journal_path.is_file(), f"{writer.journal_path.name} is missing: a log is three files"
        for ident, instrument in meta["instruments"].items():
            assert instrument["identity"], f"{ident} is not named in the sidecar"
            assert instrument["settings_at_start"], f"{ident} has no starting settings in the sidecar"

        expected_rows = _LOG_DURATION_S / interval_s
        assert abs(len(cells) - expected_rows) <= 2, (
            f"{len(cells)} rows in {_LOG_DURATION_S:g} s at {interval_s:.2f} s, expected {expected_rows:.2f} "
            "within 2")

        scope_values = [float(cell[hantek_column]) for cell in cells if cell[hantek_column]]
        assert scope_values, f"no row of the log has a Hantek reading: counts {meta['counts']}"
        for value in scope_values:
            assert value == pytest.approx(_REFERENCE_FREQ, rel=_TOLERANCE), (
                f"hantek.ch1.freq is {value:.1f} Hz, not about {_REFERENCE_FREQ:g} Hz: is CH1 on the "
                "scope's 1 kHz reference?")
        meter_values = [float(cell[meter_column]) for cell in cells if cell[meter_column]]
        assert meter_values, f"no row of the log has a meter reading: counts {meta['counts']}"
        assert all(math.isfinite(value) for value in meter_values), meter_values

        assert "queue_s" in probe_result, ("the second connection never measured while the log ran: it did "
                                           "not get a turn on the scope")
        holders = {str(holder.get("name", "")) for holder in probe_waits}
        assert LOG_CLIENT in holders, (
            f"the probe was never told by the service that the log holds the scope (it was told about: "
            f"{', '.join(sorted(holders)) or 'nobody'}), so its wait proved nothing about queueing behind "
            "the log")
        if log_client_id is not None:
            seen_ids = {holder.get("id") for holder in probe_waits}
            assert log_client_id in seen_ids, (
                f"the service named {LOG_CLIENT} as a holder but never named client {log_client_id}, the id it "
                f"gave this log's own connection, so the queue this probe waited in cannot be pinned to this "
                f"log (ids seen: {sorted(str(x) for x in seen_ids if x is not None)})")
        assert probe_result["finished_at"] <= log_ended_at, (
            "the second connection only measured after the log had ended, so it said nothing about "
            "taking its turn between rows")
        assert probe_result["value"] is not None, (
            f"the second connection's measurement was not a frequency: {probe_result['why']}")
        assert probe_result["value"] == pytest.approx(_REFERENCE_FREQ, rel=_TOLERANCE), (
            f"the second connection read {probe_result['value']:.1f} Hz, not about {_REFERENCE_FREQ:g} Hz")
        assert probe_result["measure_s"] >= 0.5, (
            f"the second connection 'measured' in {probe_result['measure_s']:.2f} s, which is too fast for "
            "a real Hantek measurement")
        assert probe_result["queue_s"] <= turn_s + _PROBE_SLACK_S, (
            f"the second connection waited {probe_result['queue_s']:.2f} s for the scope, more than one "
            f"calibrated Hantek turn ({turn_s:.2f} s) plus {_PROBE_SLACK_S:g} s: the log is holding the "
            "scope between its rows, or several turns in front of the probe")

        turn_words = ", ".join(f"{(t['released'] or 0.0) - t['granted']:.2f}" for t in turns)
        tell(f"{len(cells)} rows (expected {expected_rows:.2f}) in {writer.csv_path.name}: Hantek read "
             f"in {len(scope_values)} of {len(cells)} rows at {min(scope_values):.1f}-"
             f"{max(scope_values):.1f} Hz, meter read in {len(meter_values)} of {len(cells)}, "
             f"the log held the scope for {len(turns)} turns of {turn_words} s, "
             f"stopped: {reason_box.get('reason')}, journal {_journal_kinds(writer.journal_path)}")
    except BaseException as e:
        failure.append(e)
        raise
    finally:
        # the instruments go back first, and the clients are closed whatever that does: a restore that raises
        # must not leave a connection open on the service
        try:
            if saved:
                _restore_scope_settings(
                    gen_scope, _scope_opener(wait_s, tell, strict=True), saved,
                    GENERATOR_KEYS + MEASURE_KEYS, "generator and measurement panel", guard, tell,
                    scope_clients=(log_scope, gen_scope, probe_scope))
        finally:
            for client, what in reversed(opened):
                guard.close(client, what)
            guard.finish(failure[0] if failure else None)


@pytest.mark.trend
def test_hw_trend_download_clock_offset(meter_entry: InstrumentConfig, logs_dir: Path, tell,
                                        wait_s: float) -> None:
    """TrendPlot mode (A and B on, running for at least 60 s). The meter's clock is put 20 s ahead of this
    computer's, the recording is downloaded as a log, and every time it wrote is checked against the
    `TrendRecord`s the download actually got back - not against the file it wrote.

    20 s is well inside the minute `save_trend_log` allows, so the times must come out on this computer's
    clock. Both grids are rebuilt from the records the meter returned, and rebuilt differently from the way
    the exporter does it: one sequence per input keyed by its own absolute sample instant, the two merged by
    sorting those instants, and only then is `elapsed_s` counted from the first merged instant. Row count,
    order, `elapsed_s`, the min/max cells and every timestamp are compared, so a wrong `elapsed_s` cannot be
    matched by an equally wrong time. With the clock knowingly set and both inputs running, an input whose
    first sample the meter would not date is a failure, not a skip.

    Changes the meter's clock, and always puts it back at the PC's afterwards - confirmed by reading the
    meter's clock back - even when the download or a check fails, and even when the download itself is stuck.
    Nothing else on the meter is touched.
    """
    guard = _Guard(tell)
    meter: Fluke123 | None = None
    clock_armed = False
    failure: list[BaseException] = []
    try:
        # opened under the guard like every other service call: a `hello` that never answers must end the test
        # with a problem, not hang it with the meter half-connected
        meter = guard.open(_meter_opener(meter_entry, wait_s, tell), "freescope-log-hw-trend")
        if meter is None:
            raise AssertionError("never got the meter connection")

        def ready() -> str:
            _fluke_bench()._need_trend_mode(meter)
            return active_channels(decode_settings(meter.setup().raw))

        on = guard.phase(ready, "reading the meter's TrendPlot state", _SETUP_JOIN_S,
                         aborts=(meter,)).check()
        if on != "AB":
            pytest.skip(f"TrendPlot is running with {on or 'neither A nor B'} on, not both: switch A and B on "
                        "and rerun (the download takes both inputs as one log)")

        # armed before the first clock write: `WD` may have landed even when the write that follows it fails
        clock_armed = True
        ahead = datetime.now() + timedelta(seconds=_CLOCK_AHEAD_S)

        def set_clock() -> datetime:
            return meter.sync_clock(now=ahead)

        previous = guard.phase(set_clock, "setting the meter clock ahead", _SYNC_JOIN_S,
                               aborts=(meter,)).check()
        tell(f"meter clock was {previous.isoformat()}, set to {ahead.isoformat(timespec='seconds')} "
             f"(the PC's plus {_CLOCK_AHEAD_S:g} s)")

        # `ahead` was fixed before the write, and the write lands seconds later (waiting for the hold, opening an
        # idle port, reading the old clock): on the bench on 2026-12-03 the meter ended 16.4 s ahead, not 20. So
        # the export is checked against the offset the meter actually has, read back here, not the one intended.
        def read_offset() -> float:
            # the meter is taken first, so that time spent queueing behind another client is not inside the
            # bracket: it would move the midpoint and read as clock offset
            with meter.hold():
                before = datetime.now()
                reading = meter.clock()
                after = datetime.now()
            return (reading - (before + (after - before) / 2)).total_seconds()

        actual = guard.phase(read_offset, "reading the meter clock back", _SYNC_JOIN_S, aborts=(meter,)).check()
        tell(f"the meter's clock reads {actual:+.1f} s from the PC's")
        assert actual >= _CLOCK_AHEAD_S / 2, (
            f"the meter's clock is only {actual:+.1f} s from the PC's after being set {_CLOCK_AHEAD_S:g} s ahead: "
            "the offset is too small for the download to show it was corrected")

        seen: dict[str, Any] = {}

        class _RecordingMeter:
            """The meter as `save_trend_log` uses it: everything goes straight through, and the `TrendRecord`
            objects the download asked for are kept, so the rows can be rebuilt from what the meter said."""

            def __init__(self, inner: Fluke123):
                self._inner = inner

            def trend(self, channel: str):
                record = self._inner.trend(channel)
                seen[channel] = record
                return record

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def download() -> None:
            seen["csv"] = save_trend_log(_RecordingMeter(meter), "AB", logs_dir, name="TrendPlot offset")

        downloaded = guard.phase(download, "the TrendPlot download", _DOWNLOAD_JOIN_S, aborts=(meter,))
        downloaded.check()
        csv_path = seen["csv"]
        assert set(seen) >= {"A", "B"}, f"the download never asked for both grids: {sorted(seen)}"
        records = {channel: seen[channel] for channel in ("A", "B")}
        undated = [channel for channel, record in records.items() if record.meter_start is None]
        assert not undated, (
            f"the meter would not say when input {' and '.join(undated)}'s TrendPlot started, although "
            "TrendPlot is running with both inputs on and its clock was just set: the export cannot be "
            "checked against a clock it cannot read")

        meta = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
        assert meta["kind"] == "trendplot", meta
        assert meta["time_source"] == "pc", (
            f"the log kept the meter's own times ({meta['meter_minus_pc_s']:.1f} s off), but the clock "
            f"was only {actual:.1f} s out")
        assert abs(meta["meter_minus_pc_s"] - actual) <= _CLOCK_TOLERANCE_S, (
            f"the sidecar says the clocks were {meta['meter_minus_pc_s']:.1f} s apart, but the meter's clock "
            f"read {actual:.1f} s from the PC's just before the download")

        shift = timedelta(seconds=meta["meter_minus_pc_s"])
        expected = _expected_trend_rows(records, ("A", "B"))
        header, cells = _read_csv(csv_path)
        want_header = ["time", "elapsed_s"]
        for channel in ("A", "B"):
            want_header += [f"fluke123.{channel}.min [{records[channel].unit}]",
                            f"fluke123.{channel}.max [{records[channel].unit}]"]
        assert header == want_header, header
        assert cells, f"{csv_path.name} has no rows: has TrendPlot been running for 60 s?"
        assert len(cells) == len(expected), (
            f"{csv_path.name} has {len(cells)} rows, the two grids the meter returned make "
            f"{len(expected)}")

        blank = [row for row in cells if not row["time"]]
        assert not blank, (f"{len(blank)} of the {len(cells)} rows have no time, but both grids have a first "
                           f"sample time ({records['A'].meter_start}, {records['B'].meter_start})")
        for row, want in zip(cells, expected):
            elapsed = float(row["elapsed_s"])
            assert elapsed == pytest.approx(want["elapsed"], abs=1e-3), (
                f"the row at {row['time']} has elapsed_s {elapsed}, but its samples are "
                f"{want['elapsed']} s after the first of the grids")
            when = datetime.fromisoformat(row["time"])
            off_s = abs((when - (want["meter_when"] - shift).astimezone()).total_seconds())
            assert off_s <= 0.005, (
                f"{row['time']} is not its meter sample time {want['meter_when'].isoformat()} less "
                f"{meta['meter_minus_pc_s']:.1f} s: it is out by {off_s:.3f} s")
            for channel in ("A", "B"):
                pair = want["cells"].get(channel)
                for name, value in zip(("min", "max"), pair or (None, None)):
                    column = f"fluke123.{channel}.{name} [{records[channel].unit}]"
                    if value is None or math.isnan(value):
                        assert row[column] == "", (
                            f"the row at {_row_words(want)} has {row[column]!r} for {channel} {name}, which "
                            "the meter's grid has no value for")
                    else:
                        assert row[column] and float(row[column]) == pytest.approx(value, rel=1e-12), (
                            f"the row at {_row_words(want)} has {row[column]!r} for {channel} {name}, its "
                            f"grid says {value!r}")

        tell(f"{csv_path.name}: {len(cells)} rows rebuilt from the meter's own grids ("
             + ", ".join(f"{channel}: {len(records[channel].minimum)} pairs every "
                         f"{records[channel].step_s:g} s from {records[channel].meter_start}"
                         for channel in ("A", "B"))
             + f"), times are the PC's, the meter was {meta['meter_minus_pc_s']:.1f} s ahead")
    except BaseException as e:
        failure.append(e)
        raise
    finally:
        # the clock goes back first, and the client is closed whatever that does
        try:
            if clock_armed:
                _restore_meter_clock(meter, _meter_opener(meter_entry, wait_s, tell), meter_entry.port,
                                     guard, tell)
        finally:
            if meter is not None:
                guard.close(meter, "the meter connection")
            guard.finish(failure[0] if failure else None)


def _row_words(want: dict) -> str:
    """One expected TrendPlot row, named by the meter time it stands for, for a failure message."""
    return want["meter_when"].isoformat()


def _expected_trend_rows(records: dict[str, Any], channels: tuple[str, ...]) -> list[dict[str, Any]]:
    """The rows the download should have written, rebuilt from the records the meter returned - and rebuilt
    a different way from the exporter, so a mistake in the exporter's own arithmetic cannot hide here.

    Each input becomes its own sequence of absolute meter instants: its `meter_start` plus whole microseconds
    per pair, never a float step added to a rounded elapsed figure. The two sequences are merged by sorting
    those instants, and only then is `elapsed_s` counted from the first merged instant - so the row's time is
    what fixes its place in the file, not the number the exporter chose for it. `meter_minus_pc_s` is applied
    by the test when it compares, because that is the shift the sidecar says the export used.
    """
    samples: list[tuple[datetime, str, float, float]] = []
    for channel in channels:
        record = records[channel]
        start, step_us = record.meter_start, round(record.step_s * 1e6)
        assert len(record.minimum) == len(record.maximum), (
            f"input {channel}'s grid has {len(record.minimum)} minimums and {len(record.maximum)} maximums: "
            "they cannot be read as pairs")
        for pair, (low, high) in enumerate(zip(record.minimum, record.maximum)):
            samples.append((start + timedelta(microseconds=pair * step_us), channel, low, high))
    assert samples, f"nothing to rebuild: {channels} gave no pairs at all"
    samples.sort(key=lambda sample: sample[0])

    rows: list[dict[str, Any]] = []
    for instant, group in _merged_instants(samples):
        rows.append({"meter_when": instant,
                     "elapsed": (instant - samples[0][0]).total_seconds(),
                     "cells": {channel: (low, high) for _, channel, low, high in group}})
    return rows


def _merged_instants(samples: list[tuple[datetime, str, float, float]]) -> Iterator[tuple[datetime, list]]:
    """Consecutive samples that share one meter instant, in the order the sorted instants give: A and B are
    one row when their samples land on the same instant, and nothing else is merged."""
    group: list[tuple[datetime, str, float, float]] = []
    for sample in samples:
        if group and sample[0] != group[0][0]:
            yield group[0][0], group
            group = []
        group.append(sample)
    if group:
        yield group[0][0], group
