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
from freescope.scope import SNAPSHOT_KEYS, Scope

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
_STOP_JOIN_S = 15.0           # a worker's grace after it has been asked to stop, and again after the cut
_CLOSE_JOIN_S = 15.0          # one client's close
_SETUP_JOIN_S = 60.0          # the guards, the snapshots and the settings this test changes
_AWAIT_JOIN_S = 90.0          # waiting for meter input A to show the new generator signal
_CALIBRATE_JOIN_S = 180.0     # three rows of both instruments, at what this bench costs
_PROBE_START_S = 90.0         # waiting for the log to reach a row it is sampling in
_DOWNLOAD_JOIN_S = 300.0      # a full TrendPlot of both inputs at 1200 baud
_SYNC_JOIN_S = 45.0           # one clock write and one clock read
_RESTORE_JOIN_S = 120.0       # one restore attempt: apply everything saved, and read it back
_FRESH_OPEN_JOIN_S = 45.0     # the hello of a client opened for recovery
_LOG_START_JOIN_S = 120.0     # the log's own startup holds, before the row cadence applies

GENERATOR_KEYS = tuple(key for key in SNAPSHOT_KEYS if key.startswith(":DDS"))
# What a Hantek `measure` borrows while it works, and so what a log cut off in the middle of one can leave
# behind: it turns `:MEASure:ENABle` on when the measurement panel was off, run-cycles the acquisition for a
# fresh frame (`:RUNning`), and sets the memory depth for its read before putting it back
# (`:ACQuire:POINts`). All three are read here and compared after the log, and the first two are library
# settings, so `apply_settings` puts them back; the depth is read-only in the library (the service's own
# guard restores that), so it is only verified, and a depth left behind is reported with the raw command that
# sets it back.
MEASURE_KEYS = (":MEASure:ENABle", ":RUNning", ":ACQuire:POINts")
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
    """How one bounded phase ended: what it returned or raised, whether the test stopped waiting for it, and
    whether a Ctrl-C landed in the test's own thread while it waited."""

    value: Any = None
    error: BaseException | None = None
    over: bool = False
    interrupted: BaseException | None = None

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

    `wait_s` is a promise the broker keeps only while it is answering: `_request` has no client-side deadline
    for a `hello`, an `acquire`, a shared request outside a hold, or a Fluke request before its `started`
    frame. So once an instrument has been touched, no phase is left as a plain call: each one is joined with
    a deadline, and one that runs out has its clients cut off with `abort()`, which wakes the blocked read and
    unwinds the local hold. The same happens when a Ctrl-C lands in the test while it waits, so cancellation
    is not a timeout-only path. A connection that has been cut is never used again: recovery opens a fresh
    one, under its own deadline. A phase that ran out of time stays a problem even if its worker arrives
    afterwards, and every client close gets the same treatment, so one blocked close cannot leave the others
    open on the service."""

    def __init__(self, tell) -> None:
        self.tell = tell
        self.problems: list[str] = []
        self.interrupt: BaseException | None = None
        self.aborted: set[int] = set()

    # ---- one phase ---------------------------------------------------------------------------------------

    def phase(self, target: Callable[[], Any], what: str, budget_s: float, *,
              aborts: tuple[object, ...] = (), stop: Callable[[], None] | None = None) -> _Outcome:
        out = _Outcome()

        def run() -> None:
            try:
                out.value = target()
            except BaseException as e:  # noqa: BLE001 - the main thread reports it, after it has recovered
                out.error = e

        worker = threading.Thread(target=run, name=what, daemon=True)
        worker.start()
        try:
            worker.join(timeout=budget_s)
        except BaseException as e:      # noqa: BLE001 - Ctrl-C lands in this thread, not in the worker
            out.interrupted = e
        self.cancel(worker, what, aborts=aborts, stop=stop, out=out)
        if out.over:
            # a phase that missed its deadline is a failure on its own, and stays one even if its worker
            # turns up afterwards: the instrument it was using is in a state nobody has looked at
            self.problems.append(f"{what} was still running {budget_s:g} s later and had to be cut off")
        if out.interrupted is not None:
            self.interrupt = self.interrupt or out.interrupted
        return out

    def cancel(self, worker: threading.Thread, what: str, *, aborts: tuple[object, ...] = (),
               stop: Callable[[], None] | None = None, out: _Outcome | None = None) -> _Outcome:
        """Stop the worker, cut its connections off, and never wait long for either. Runs whatever ended the
        wait - a deadline or an interrupt - and cannot itself be interrupted out of."""
        out = out or _Outcome()
        if worker.is_alive():
            out.over = True                     # kept even if the worker finishes later
            self.tell(f"{what} is still running: asking it to stop")
            if stop is not None:
                with contextlib.suppress(BaseException):
                    stop()
            self._join(worker, _STOP_JOIN_S, out)
        if worker.is_alive():
            self.tell(f"{what} has not stopped: cutting its connections off")
            for client in aborts:
                self.cut(client, what)
            self._join(worker, _STOP_JOIN_S, out)
        if worker.is_alive():
            self.tell(f"{what} is still running after being cut off")
        return out

    @staticmethod
    def _join(worker: threading.Thread, seconds: float, out: _Outcome) -> None:
        try:
            worker.join(timeout=seconds)
        except BaseException as e:      # noqa: BLE001 - a second Ctrl-C must not skip the rest of the cleanup
            out.interrupted = out.interrupted or e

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

    def open(self, open_client: Callable[[str], Any], name: str, budget_s: float = _FRESH_OPEN_JOIN_S):
        """Open a client under the same deadline rule: a stalled service can hang a `hello` as happily as a
        query. Returns the client, or None with the reason kept as a problem."""
        box: dict[str, Any] = {}

        def opened() -> None:
            box["client"] = open_client(name)

        outcome = self.phase(opened, f"opening {name}", budget_s)
        client = box.get("client")
        if client is None:
            why = outcome.error or outcome.interrupted or "it never came back"
            self.problems.append(f"could not open {name} to put the instruments back: {why}")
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
                seen: list[dict] | None = None) -> Scope:
    """One shared client of the scope service, named so `freescope-cli status` says what is using the
    scope. `share=True` is what lets the log, the generator connection and the second connection take
    turns; `service_only=True` is how `freescope-cli log` opens (ruling L9): never a fallback to USB.
    `strict=True` is for the connection that changes the scope: a write the scope does not take is an error
    there, not a warning in the log."""
    return Scope.open(None, kind="client", share=True, service_only=True, strict=strict, name=name,
                      wait_s=wait_s, on_wait=_on_wait(tell, "the scope", seen))


def _connect_meter(entry: InstrumentConfig, name: str, wait_s: float, tell) -> Fluke123:
    """The meter as a log connects to it: through the service, shared, on the port the instrument list
    gives it (ruling L3). Closing it ends the session through the client, which leaves the meter at 1200."""
    return Fluke123.connect(entry.id, kind="client", share=True, name=name, wait_s=wait_s,
                            on_wait=_on_wait(tell, f"the meter ({entry.id})"), expect_port=entry.port)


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
               tell) -> tuple[float, float]:
    """What a row costs on this bench, timed the way `LogRunner` takes one - each instrument held for its
    own turn while its settings, identity and readings are asked for.

    Returns the slowest whole row, which sets the cadence, and the longest single instrument turn within
    one hold, which is what the second connection can be made to wait behind: the meter's 0.3 s must not
    widen the bound on the scope's queue."""
    rows: list[float] = []
    turns: list[float] = []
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
            turns.append(released - granted)
            tell(f"{ident}: waited {granted - queued:.2f} s for its turn, used it for "
                 f"{released - granted:.2f} s")
        rows.append(time.monotonic() - started)
    return max(rows), max(turns)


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
                       tell) -> dict[str, tuple[str, str | None]]:
    """One restore attempt: the whole saved state applied, and the same keys read back, in one hold. Returns
    what the scope still does not report as it did, which is empty when the restore is confirmed."""
    with _hold(scope):
        scope.apply_settings(saved)
        back = scope.settings(keys)
    wrong = _diff_settings(saved, back)
    if not wrong:
        tell(f"{name}: the saved settings are back and read back that way")
    return wrong


def _stopped_words(outcome: _Outcome) -> str:
    """Why a phase never answered: the error it raised, the interrupt that ended the wait, or its deadline."""
    if outcome.error is not None:
        return f"it failed with {type(outcome.error).__name__}: {outcome.error}"
    if outcome.interrupted is not None:
        return f"a {type(outcome.interrupted).__name__} in the test's own thread ended the wait"
    return "it was still running when its deadline ran out and had to be cut off"


def _set_by_hand(saved: dict[str, str]) -> str:
    """The settings this test changed, as commands that put them back by hand."""
    return "; ".join(f'freescope-cli raw "{key} {value}"' for key, value in saved.items())


def _restore_scope_settings(scope: Scope | None, fresh_open: Callable[[str], Scope], saved: dict[str, str],
                            keys: tuple[str, ...], name: str, guard: _Guard, tell) -> None:
    """Put the scope's saved settings back and prove it, twice if need be, each attempt under its own
    deadline: the test's own connection first (opened strict, so `apply_settings` raises rather than warns),
    then a freshly opened one - which is the only choice once that connection has been cut off, and the right
    one after an interrupt inside a service call has dropped the socket. Anything the second attempt does not
    confirm is a failure naming every value to set by hand."""
    attempts: list[tuple[str, Scope]] = []
    if guard.usable(scope):
        attempts.append(("this test's connection", scope))
    else:
        tell(f"{name}: this test's own scope connection cannot be used (cut off, or never opened), so the "
             "settings are restored on a fresh one")
    for where, client in attempts:
        outcome = guard.phase(lambda: _apply_and_confirm(client, saved, where, keys, tell),
                              f"restoring the {name} on {where}", _RESTORE_JOIN_S, aborts=(client,))
        wrong = outcome.value
        if wrong == {}:
            return
        tell(f"the {name} is not confirmed back yet "
             f"({_wrong_words(wrong) if wrong is not None else _stopped_words(outcome)})")
    fresh = guard.open(fresh_open, "freescope-log-hw-scope-restore")
    if fresh is None:
        guard.problems.append("THE SCOPE'S SETTINGS ARE UNCONFIRMED: they could not be put back on the test's "
                              "own connection and no connection could be opened to do it. Set them by hand: "
                              f"{_set_by_hand(saved)}")
        return
    try:
        outcome = guard.phase(lambda: _apply_and_confirm(fresh, saved, "a fresh connection", keys, tell),
                              f"restoring the {name} on a fresh connection", _RESTORE_JOIN_S, aborts=(fresh,))
        wrong = outcome.value
        if wrong == {}:
            return
        detail = (_wrong_words(wrong) if wrong is not None else _stopped_words(outcome))
        guard.problems.append("THE SCOPE'S SETTINGS ARE UNCONFIRMED: they are not back as they were, and a "
                              f"fresh connection could not confirm it either ({detail}). Set them by hand: "
                              f"{_set_by_hand(saved)}")
    finally:
        guard.close(fresh, "the fresh scope restore connection")


def _sync_and_confirm(meter: Fluke123, name: str, tell) -> str | None:
    """`clock --sync` on one connection, then the meter's own clock read back: the meter keeps whole
    seconds, so this close to the PC's is what a set clock looks like. None when it is confirmed."""
    was = meter.sync_clock()
    back = meter.clock()
    off_s = (back - datetime.now()).total_seconds()
    if abs(off_s) > _CLOCK_CONFIRM_S:
        return (f"{name} set the clock but the meter reads {back.isoformat(timespec='seconds')}, "
                f"{off_s:+.1f} s from this computer's")
    tell(f"the meter's clock is back at the PC's: it had been {was.isoformat()}, it reads "
         f"{back.isoformat(timespec='seconds')} ({off_s:+.1f} s)")
    return None


def _restore_meter_clock(meter: Fluke123 | None, fresh_open: Callable[[str], Fluke123], port: str,
                         guard: _Guard, tell) -> None:
    """Set the meter's clock back to this computer's and prove it, twice if need be, each attempt under its
    own deadline. The test's own connection first, then a fresh one - the only choice after that connection
    has been cut off, and the right one after an interrupt inside a service RPC has dropped the socket. A
    clock neither attempt can confirm is a failure with the command that fixes it by hand."""
    attempts: list[tuple[str, Fluke123]] = []
    if guard.usable(meter):
        attempts.append(("this test's connection", meter))
    else:
        tell("clock: this test's own meter connection cannot be used (cut off, or never opened), so the "
             "clock is restored on a fresh one")
    for where, client in attempts:
        outcome = guard.phase(lambda: _sync_and_confirm(client, where, tell),
                              f"setting the meter clock back on {where}", _SYNC_JOIN_S, aborts=(client,))
        if outcome.value is None:
            return
        tell(f"the meter's clock is not back yet "
             f"({outcome.value if outcome.value is not None else _stopped_words(outcome)})")
    fresh = guard.open(fresh_open, "freescope-log-hw-clock")
    if fresh is None:
        guard.problems.append("THE METER'S CLOCK IS UNCONFIRMED: it could not be set back to this computer's "
                              "and no connection could be opened to do it. Run "
                              f"`freescope-cli fluke --port {port} clock --sync` on the bench")
        return
    try:
        outcome = guard.phase(lambda: _sync_and_confirm(fresh, "a fresh connection", tell),
                              "setting the meter clock back on a fresh connection", _SYNC_JOIN_S,
                              aborts=(fresh,))
        if outcome.value is None:
            return
        detail = outcome.value if outcome.value is not None else _stopped_words(outcome)
        guard.problems.append("THE METER'S CLOCK IS UNCONFIRMED: it is not back at this computer's, and a "
                              f"fresh connection could not confirm it either ({detail}). Run "
                              f"`freescope-cli fluke --port {port} clock --sync` on the bench")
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
    same deadlines as the rest of the test. The meter is only read.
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

    try:
        # these four opens are the only service calls not run through `guard`: nothing has been changed yet,
        # so a service that hangs here costs a hung test, not an instrument left in a state nobody has seen
        log_scope = keep(_open_scope(LOG_CLIENT, wait_s, tell), "the log's scope connection")
        gen_scope = keep(_open_scope("freescope-log-hw-generator", wait_s, tell, strict=True),
                         "the generator scope connection")
        probe_waits: list[dict] = []
        probe_scope = keep(_open_scope("freescope-log-hw-probe", wait_s, tell, seen=probe_waits),
                           "the probe's scope connection")
        meter = keep(_connect_meter(meter_entry, LOG_CLIENT, wait_s, tell), "the meter connection")

        def setup() -> dict[str, str]:
            """The guards, then the generator and what `measure` borrows snapshotted and changed in one hold:
            nothing can move them between the two. The snapshot is registered before the first write, so a
            change that fails half-way still has everything it changed to undo."""
            _fluke_bench()._need_scope_mode(meter)
            with _hold(log_scope):
                _need_running(log_scope)
                _need_channel_on(log_scope, 1)
            with _hold(gen_scope):
                state = gen_scope.settings(GENERATOR_KEYS + MEASURE_KEYS)
                saved.update(state)                         # from here the scope may have been changed
                _set_generator(gen_scope, tell)
            panel = state[":MEASure:ENABle"]
            tell(f"measurement panel was {panel}: the scope's screen is left as it was"
                 + (" (measure turns it on while it works)" if panel.strip().upper() in ("0", "OFF") else ""))
            return state

        guard.phase(setup, "the bench setup", _SETUP_JOIN_S, aborts=(log_scope, gen_scope)).check()
        time.sleep(_SETTLE_S)
        guard.phase(lambda: _need_meter_shows_A(meter, tell), "waiting for meter input A", _AWAIT_JOIN_S,
                    aborts=(meter,)).check()

        sources: dict[str, Any] = {"hantek": HantekSource(log_scope),
                                   meter_entry.id: FlukeSource(meter, meter_entry.id)}
        readings = {"hantek": ["ch1.freq"], meter_entry.id: ["A.main"]}
        row_s, turn_s = guard.phase(lambda: _calibrate(sources, readings, tell), "timing a row",
                                    _CALIBRATE_JOIN_S, aborts=(log_scope, meter)).check()
        interval_s = max(1.5 * row_s, _MIN_INTERVAL_S)
        tell(f"row time {row_s:.2f} s (longest single turn {turn_s:.2f} s)"
             f": rows every {interval_s:.2f} s for {_LOG_DURATION_S:g} s")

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

        probe_worker = threading.Thread(target=guarded_probe, name="bench-log-probe", daemon=True)
        probe_worker.start()
        try:
            logged = guard.phase(run_log, "the log", _LOG_START_JOIN_S + _LOG_DURATION_S + 4 * interval_s,
                                 stop=runner.stop, aborts=(log_scope, meter))
        finally:
            log_over.set()
            log_ended_at = time.monotonic()
            probe_outcome = guard.cancel(probe_worker, "the probe", aborts=(probe_scope,))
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
                    gen_scope, lambda name: _open_scope(name, wait_s, tell, strict=True), saved,
                    GENERATOR_KEYS + MEASURE_KEYS, "generator and measurement panel", guard, tell)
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
        meter = _connect_meter(meter_entry, "freescope-log-hw-trend", wait_s, tell)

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
            f"was only {_CLOCK_AHEAD_S:g} s out")
        assert abs(meta["meter_minus_pc_s"] - _CLOCK_AHEAD_S) <= _CLOCK_TOLERANCE_S, (
            f"the sidecar says the clocks were {meta['meter_minus_pc_s']:.1f} s apart, expected about "
            f"{_CLOCK_AHEAD_S:g} s")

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
                _restore_meter_clock(
                    meter, lambda name: _connect_meter(meter_entry, name, wait_s, tell), meter_entry.port,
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
