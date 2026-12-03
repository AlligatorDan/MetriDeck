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

- The Hantek's generator (modulation and burst off, 1.3 kHz sine at 0.2 V, output on). 1.3 kHz is the
  frequency already proven on input A at this bench, so it is used here instead of the plan's 1 kHz; the
  log's Hantek column is CH1's 1 kHz reference, which is not touched. Its settings are snapshotted and
  changed in one short `hold()` - nothing can move them between the two - and put back afterwards with
  `apply_settings` on a **strict** connection, then confirmed by reading every saved key back; if that does
  not hold, the saved state is applied again through a fresh bounded connection and read back once more.
  Anything still different at the end fails the test and names the settings. `preserved()` is not used: it
  acquires the scope for its whole block, and the log needs the scope back between its rows - which is what
  the second connection's queue delay measures.
- The meter's clock, in the second test: set to the PC's time plus 20 s, and set back to the PC's time
  afterwards whatever the test did, confirmed by reading the meter's clock back to within a few seconds of
  this computer's. If the test's own connection is gone, the resync is retried on a fresh bounded one; a
  clock that cannot be confirmed fails the test and prints the bench command that fixes it. Nothing else is
  written to the meter: no setup, memory or front-panel commands, and every meter session ends through its
  client, which leaves the meter at 1200 baud.

Nothing here writes into the owner's `Documents\\FreeScope`: both tests log into their own `tmp_path`, and
`FREESCOPE_DESK_CONFIG` points at a desk config in `tmp_path` whose captures, reports and logs folders are
all in `tmp_path`. The instrument registry and the scope service are the owner's, and only read: the
meter's port comes from the registry (ruling L3) and a log always goes through the service (ruling L9), so
neither is redirected.

A stalled service cannot keep an instrument changed: every connection and every hold here asks for a finite
`wait_s` (the plugin's default of waiting forever is refused), the log, the probe and the download run on
daemon threads that are waited for with a deadline, and a thread that ignores it is cut off with `abort()`
rather than waited on. The generator and clock restores run whether or not those threads finished, and a
thread that stays stuck fails the test rather than hanging it.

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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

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
_PROBE_SLACK_S = 1.0          # over the scope's turns in front of the probe before that is a failure
_CLOCK_AHEAD_S = 20.0         # how far the meter's clock is put ahead of the PC's, in the second test
_CLOCK_TOLERANCE_S = 2.0      # the meter's clock is whole seconds, and the log reads it a moment later
_CLOCK_CONFIRM_S = 5.0        # this close to the PC's time is how the restore is confirmed
_WAIT_S = 20.0                # the longest any connection or hold waits for another program's turn
_STOP_JOIN_S = 15.0           # after a worker has been asked to stop and cut off
_PROBE_JOIN_S = 30.0          # the probe is one measurement: one Hantek turn plus a lot of slack
_DOWNLOAD_JOIN_S = 300.0      # a full TrendPlot of both inputs at 1200 baud
_LOG_START_JOIN_S = 120.0     # the log's own startup holds, before the row cadence applies

GENERATOR_KEYS = tuple(key for key in SNAPSHOT_KEYS if key.startswith(":DDS"))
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
    `--freescope-wait-scope` is honoured."""
    asked = request.config.getoption("--freescope-wait-scope")
    return _WAIT_S if asked is None else min(float(asked), _WAIT_S)


# ---- bench helpers ---------------------------------------------------------------------------------

def _fluke_bench():
    """The other Fluke bench tests' module, for their mode guards. Imported inside the tests, not at the top
    of this file: that module skips itself when FREESCOPE_FLUKE_PORT is unset, and this one has to collect
    without it so the default run deselects these tests."""
    import test_fluke123_hw
    return test_fluke123_hw


def _on_wait(tell, what: str):
    """Says who has the instrument, as the pytest plugin does, so a bench run is never silent."""
    def notice(holder: dict | None) -> None:
        if holder:
            tell(f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with {what}")
        else:
            tell(f"waiting for {what}")

    return notice


def _open_scope(name: str, wait_s: float, tell, *, strict: bool = False) -> Scope:
    """One shared client of the scope service, named so `freescope-cli status` says what is using the
    scope. `share=True` is what lets the log, the generator connection and the second connection take
    turns; `service_only=True` is how `freescope-cli log` opens (ruling L9): never a fallback to USB.
    `strict=True` is for the connection that changes the generator: a write the scope does not take is an
    error there, not a warning in the log."""
    return Scope.open(None, kind="client", share=True, service_only=True, strict=strict, name=name,
                      wait_s=wait_s, on_wait=_on_wait(tell, "the scope"))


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
    """One generator setting as the scope would compare it: numbers with the tolerance the library restores
    with (the scope snaps some values), everything else as the same words."""
    if got is None:
        return False
    try:
        return math.isclose(float(want), float(got), rel_tol=0.01, abs_tol=1e-9)
    except ValueError:
        return want.strip().upper() == got.strip().upper()


def _set_generator(scope: Scope, tell) -> None:
    """Modulation and burst off, 1.3 kHz at 0.2 V, output on. Called inside the caller's hold, and on a
    strict connection, so a write the scope refuses is an error the test still undoes."""
    scope.gen.modulate_off()
    scope.gen.burst_off()
    kept = scope.gen.set("sine", _GEN_FREQ, _GEN_AMPLITUDE)
    scope.gen.enabled = True
    tell(f"generator: {kept['shape']} {kept['freq']:g} Hz at {kept['amplitude']:g} V, output on")


def _restore_generator(scope: Scope, saved: dict[str, str], name: str, wait_s: float,
                       tell) -> str | None:
    """Put the generator back and prove it: `apply_settings` on a strict connection, then every saved key
    read back. Returns None when the scope says the saved settings again, or what is still wrong.

    The first attempt is on the test's own connection; if that one is gone or the settings are still wrong,
    the saved state is applied once more through a fresh bounded service-only client, which is also what a
    connection lost midway through the run leaves behind - a half-applied restore with the later keys never
    attempted."""
    problem = _apply_and_confirm(scope, saved, name, tell)
    if problem is None:
        return None
    tell(f"the generator is not back yet ({problem}); trying again on a fresh connection")
    fresh: Scope | None = None
    try:
        fresh = _open_scope("freescope-log-hw-generator-restore", wait_s, tell)
    except Exception as e:  # noqa: BLE001 - the first reason is the one worth keeping
        return f"{problem}, and a fresh connection could not be opened either: {e}"
    try:
        again = _apply_and_confirm(fresh, saved, "a fresh service connection", tell)
        return None if again is None else f"{problem}, and on the fresh connection: {again}"
    except Exception as e:  # noqa: BLE001 - as above
        return f"{problem}, and the fresh connection failed: {e}"
    finally:
        if fresh is not None:
            fresh.close()


def _apply_and_confirm(scope: Scope, saved: dict[str, str], name: str, tell) -> str | None:
    """One restore attempt: the whole saved state in one hold, and the same keys read back in it."""
    try:
        with _hold(scope):
            scope.apply_settings(saved)
            back = scope.settings(GENERATOR_KEYS)
    except Exception as e:  # noqa: BLE001 - the caller decides what to do about a restore that will not go
        return f"{name}: {e}"
    wrong = {key: (want, back.get(key)) for key, want in saved.items() if not _same_setting(want, back.get(key))}
    if wrong:
        return f"{name} left " + ", ".join(f"{key} at {got!r} not {want!r}"
                                          for key, (want, got) in wrong.items())
    tell("the generator settings are back as they were before the test, and read back that way")
    return None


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


def _run_bounded(target: Callable[[], None], what: str, join_s: float, tell, *,
                 stop: Callable[[], None] | None = None, aborts: tuple[object, ...] = ()):
    """`target` on a daemon thread, waited for for at most `join_s`.

    Only requests made inside a hold carry a socket timeout: a shared request outside one, or a Fluke
    request before its `started` frame, waits for the service as long as it takes. So the wait for the
    thread is bounded here instead. A thread that outlives it is asked to stop, then has its connections cut
    under it with `abort()` - the blocked call fails with "lost connection", which unwinds the hold - and is
    given `_STOP_JOIN_S` more. It is never waited on past that: the caller restores the instruments on its
    own and fails the test for the thread that stayed stuck.

    Returns (finished, what the thread raised)."""
    errors: list[BaseException] = []

    def guarded() -> None:
        try:
            target()
        except BaseException as e:  # noqa: BLE001 - the main thread reports it, after it has restored things
            errors.append(e)

    thread = threading.Thread(target=guarded, name=what, daemon=True)
    thread.start()
    thread.join(timeout=join_s)
    if thread.is_alive():
        tell(f"{what} is still running after {join_s:g} s: asking it to stop")
        if stop is not None:
            stop()
        thread.join(timeout=_STOP_JOIN_S)
    if thread.is_alive():
        tell(f"{what} has not stopped: cutting its connections off")
        for client in aborts:
            with contextlib.suppress(Exception):
                client.abort()          # type: ignore[attr-defined]
        thread.join(timeout=_STOP_JOIN_S)
    return not thread.is_alive(), errors


# ---- the tests -------------------------------------------------------------------------------------

def test_hw_log_hantek_and_fluke(meter_entry: InstrumentConfig, logs_dir: Path, tell, wait_s: float) -> None:
    """Scope mode. A 30 s log of `hantek:ch1.freq` and `<meter>:A.main` through the real service, with a
    second connection taking its own turn on the scope while the log runs.

    What a row costs on this bench is measured first, and rows are then asked for every 1.5 times the
    slowest one (never faster than once a second), so 30 s holds `30 / interval` rows and the test expects
    that number within 2 of the unrounded figure. The Hantek column is CH1's 1 kHz reference, so every value
    in it is within 2 % of 1 kHz; the meter's column must hold at least one reading. The sidecar must name
    both instruments and say the log ended on its duration.

    The second connection is another shared client of the same scope. It wakes the moment the log's own hold
    on the scope is granted - the log's Hantek source announces each grant, which costs nothing inside the
    hold - and asks for the scope then, so its `hold()` really queues behind the log's. Its wait is measured
    against the scope's turns that were in front of it, and its measurement is timed on its own and has to
    come back with a real 1 kHz frequency: a probe that never measured, or measured nothing, is a failure
    rather than a passed bound.

    Changes only the Hantek's generator, which is put back and read back whatever happens. The meter is only
    read.
    """
    opened: list[Any] = []
    saved: dict[str, str] | None = None
    problems: list[str] = []
    failure: list[BaseException] = []

    def keep(client: Any) -> Any:
        """Every client this test opens is registered the moment it opens: a later failure, or a client that
        will not close, is reported - and never leaves an earlier connection sitting on the service."""
        opened.append(client)
        return client

    try:
        log_scope = keep(_open_scope("freescope-log-hw-log", wait_s, tell))
        gen_scope = keep(_open_scope("freescope-log-hw-generator", wait_s, tell, strict=True))
        probe_scope = keep(_open_scope("freescope-log-hw-probe", wait_s, tell))
        meter = keep(_connect_meter(meter_entry, "freescope-log-hw-log", wait_s, tell))

        _fluke_bench()._need_scope_mode(meter)
        with _hold(log_scope):
            _need_running(log_scope)
            _need_channel_on(log_scope, 1)

        with _hold(gen_scope):
            saved = gen_scope.settings(GENERATOR_KEYS)      # queries only: a partial one changes nothing
            _set_generator(gen_scope, tell)                 # from here the generator may be changed
        time.sleep(_SETTLE_S)
        _need_meter_shows_A(meter, tell)

        sources: dict[str, Any] = {"hantek": HantekSource(log_scope),
                                   meter_entry.id: FlukeSource(meter, meter_entry.id)}
        readings = {"hantek": ["ch1.freq"], meter_entry.id: ["A.main"]}
        row_s, turn_s = _calibrate(sources, readings, tell)
        interval_s = max(1.5 * row_s, _MIN_INTERVAL_S)
        tell("row time " + f"{row_s:.2f} s (longest single turn {turn_s:.2f} s)"
             f": rows every {interval_s:.2f} s for {_LOG_DURATION_S:g} s")

        definition = LogDefinition(
            name="bench log",
            readings=(ReadingRef.parse("hantek:ch1.freq"), ReadingRef.parse(f"{meter_entry.id}:A.main")),
            interval_s=interval_s, duration_s=_LOG_DURATION_S)
        writer = CsvLogWriter(logs_dir, definition, sources, started=pc_now(),
                              units=header_units(definition, sources))

        turns: list[dict[str, float | None]] = []
        holding = threading.Event()

        class _AnnouncedHantek(HantekSource):
            """The log's Hantek source, recording every hold it is granted and releasing it to the probe the
            moment it has it. Nothing is added inside the hold but two stamps and an event, so the log's own
            turn is not prolonged - and the probe's wait is judged against a real turn of this log's."""

            def hold(self, hold_wait_s: float | None = None):
                base = super().hold(hold_wait_s)

                @contextlib.contextmanager
                def announced():
                    with base:
                        turn = {"granted": time.monotonic(), "released": None}
                        turns.append(turn)
                        holding.set()
                        try:
                            yield
                        finally:
                            turn["released"] = time.monotonic()

                return announced()

        runner = LogRunner(definition, {"hantek": _AnnouncedHantek(log_scope),
                                        meter_entry.id: sources[meter_entry.id]}, writer)

        probe_result: dict[str, Any] = {}
        log_over = threading.Event()

        def probe() -> None:
            """One measurement from the probe connection, asked for while the log holds the scope."""
            deadline = time.monotonic() + _LOG_START_JOIN_S
            while not holding.is_set():
                if log_over.is_set() or time.monotonic() > deadline:
                    return
                time.sleep(0.1)
            source = HantekSource(probe_scope)
            queued = time.monotonic()
            with source.hold(wait_s):
                granted = time.monotonic()
                value, why = source.read(["ch1.freq"])["ch1.freq"]
                finished = time.monotonic()
            in_front = [t for t in turns
                        if t["granted"] < granted and (t["released"] if t["released"] is not None
                                                       else granted) > queued]
            waited_for_s = sum(min(t["released"] or granted, granted) - max(t["granted"], queued)
                               for t in in_front)
            probe_result.update({"queue_s": granted - queued, "measure_s": finished - granted,
                                 "finished_at": finished, "value": value, "why": why,
                                 "contended_s": waited_for_s, "turns": len(in_front)})
            tell(f"probe during the log: queued behind {len(in_front)} of the log's turns "
                 f"({waited_for_s:.2f} s of scope), waited {granted - queued:.2f} s for its own turn, "
                 f"measured in {finished - granted:.2f} s"
                 + (f", ch1.freq {value:.1f} Hz" if value is not None else f", no reading ({why})"))

        reason_box: dict[str, str] = {}

        def run_log() -> None:
            reason_box["reason"] = runner.run()

        probe_thread = threading.Thread(target=probe, name="bench-log-probe", daemon=True)
        probe_thread.start()
        try:
            finished, errors = _run_bounded(run_log, "the log", _LOG_START_JOIN_S + _LOG_DURATION_S
                                            + 4 * interval_s, tell, stop=runner.stop,
                                            aborts=(log_scope.transport, meter))
            if not finished:
                problems.append("the log was still running after being stopped and cut off: its row is in "
                                "flight somewhere in the service")
            if errors:
                raise errors[0]
        finally:
            log_over.set()
            log_ended_at = time.monotonic()
            probe_thread.join(timeout=_PROBE_JOIN_S)
            if probe_thread.is_alive():
                with contextlib.suppress(Exception):
                    probe_scope.transport.abort()
                probe_thread.join(timeout=_STOP_JOIN_S)
            if probe_thread.is_alive():
                problems.append("the probe never came back from the scope: it is still holding a request "
                                "open on the service")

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
        assert probe_result["turns"] >= 1, (
            f"the probe waited {probe_result['queue_s']:.2f} s without a hold of the log's in front of it, "
            "so it proved nothing about taking its turn between rows")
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
        assert probe_result["queue_s"] <= probe_result["contended_s"] + _PROBE_SLACK_S, (
            f"the second connection waited {probe_result['queue_s']:.2f} s for the scope, more than the "
            f"{probe_result['contended_s']:.2f} s of the log's turns in front of it plus "
            f"{_PROBE_SLACK_S:g} s: the log is holding the scope between its rows")

        tell(f"{len(cells)} rows (expected {expected_rows:.2f}) in {writer.csv_path.name}: Hantek read "
             f"in {len(scope_values)} of {len(cells)} rows at {min(scope_values):.1f}-"
             f"{max(scope_values):.1f} Hz, meter read in {len(meter_values)} of {len(cells)}, "
             f"stopped: {reason_box.get('reason')}, journal {_journal_kinds(writer.journal_path)}")
    except BaseException as e:
        failure.append(e)
        raise
    finally:
        if saved is not None:
            left = _restore_generator(gen_scope, saved, "this test's generator connection", wait_s, tell)
            if left is not None:
                problems.append("THE GENERATOR IS NOT AS IT WAS: " + left)
        for client in reversed(opened):
            try:
                client.close()
            except Exception as e:  # noqa: BLE001 - every connection is attempted, and all of them are told
                problems.append(f"a client of this test did not close cleanly: {e}")
        if problems:
            what = "" if not failure else f" (the test itself failed with {failure[0]!r})"
            raise AssertionError("; ".join(problems) + what)


@pytest.mark.trend
def test_hw_trend_download_clock_offset(meter_entry: InstrumentConfig, logs_dir: Path, tell,
                                        wait_s: float) -> None:
    """TrendPlot mode (A and B on, running for at least 60 s). The meter's clock is put 20 s ahead of this
    computer's, the recording is downloaded as a log, and every time it wrote is checked against the
    `TrendRecord`s the download actually got back - not against the file it wrote.

    20 s is well inside the minute `save_trend_log` allows, so the times must come out on this computer's
    clock. Both grids are rebuilt from the records the meter returned: each grid is its own first sample
    plus `pair x step`, the two share a row when their samples land on the same instant, and a row's time is
    that sample's meter time less the offset the sidecar says was used. Row count, order, `elapsed_s`, the
    min/max cells and every timestamp are compared, so a wrong `elapsed_s` cannot be matched by an equally
    wrong time. Once both grids have a first sample time, every row must have one too.

    Changes the meter's clock, and always puts it back at the PC's afterwards - confirmed by reading the
    meter's clock back - even when the download or a check fails, and even when the download itself is stuck.
    Nothing else on the meter is touched.
    """
    problems: list[str] = []
    failure: list[BaseException] = []
    meter = _connect_meter(meter_entry, "freescope-log-hw-trend", wait_s, tell)
    clock_armed = False
    try:
        _fluke_bench()._need_trend_mode(meter)
        settings = decode_settings(meter.setup().raw)
        on = active_channels(settings)
        if on != "AB":
            pytest.skip(f"TrendPlot is running with {on or 'neither A nor B'} on, not both: switch A and B on "
                        "and rerun (the download takes both inputs as one log)")

        # armed before the first clock write: `WD` may have landed even when the write that follows it fails
        clock_armed = True
        ahead = datetime.now() + timedelta(seconds=_CLOCK_AHEAD_S)
        previous = meter.sync_clock(now=ahead)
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
            found = save_trend_log(_RecordingMeter(meter), "AB", logs_dir, name="TrendPlot offset")
            seen["csv"] = found

        finished, errors = _run_bounded(download, "the TrendPlot download", _DOWNLOAD_JOIN_S, tell,
                                       aborts=(meter,))
        if not finished:
            problems.append("the TrendPlot download was still running after its connection was cut off")
        if errors:
            raise errors[0]
        csv_path = seen["csv"]
        assert set(seen) >= {"A", "B"}, f"the download never asked for both grids: {sorted(seen)}"
        records = {channel: seen[channel] for channel in ("A", "B")}
        for channel, record in records.items():
            if record.meter_start is None:
                pytest.skip(f"the meter would not say when input {channel}'s TrendPlot started (its stamp "
                            "is unreadable), so its times cannot be checked against a set clock")

        meta = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
        assert meta["kind"] == "trendplot", meta
        assert meta["time_source"] == "pc", (
            f"the log kept the meter's own times ({meta['meter_minus_pc_s']:.1f} s off), but the clock "
            f"was only {_CLOCK_AHEAD_S:g} s out")
        assert abs(meta["meter_minus_pc_s"] - _CLOCK_AHEAD_S) <= _CLOCK_TOLERANCE_S, (
            f"the sidecar says the clocks were {meta['meter_minus_pc_s']:.1f} s apart, expected about "
            f"{_CLOCK_AHEAD_S:g} s")

        shift = timedelta(seconds=meta["meter_minus_pc_s"])
        expected = _expected_trend_rows(records, ("A", "B"), shift)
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
        if clock_armed:
            left = _restore_clock(meter, meter_entry, wait_s, tell)
            if left is not None:
                problems.append("THE METER'S CLOCK IS STILL WRONG: " + left
                                + f". Run `freescope-cli fluke --port {meter_entry.port} clock --sync` "
                                  "on the bench")
        try:
            meter.close()
        except Exception as e:  # noqa: BLE001 - the clock above is the important thing; this is still told
            problems.append(f"this test's meter connection did not close cleanly: {e}")
        if problems:
            what = "" if not failure else f" (the test itself failed with {failure[0]!r})"
            raise AssertionError("; ".join(problems) + what)


def _row_words(want: dict) -> str:
    """One expected TrendPlot row, named by the meter time it stands for, for a failure message."""
    return want["meter_when"].isoformat()


def _expected_trend_rows(records: dict[str, Any], channels: tuple[str, ...],
                         shift: timedelta) -> list[dict[str, Any]]:
    """The rows the download should have written, built from the records the meter returned: each grid is
    its own first sample plus `pair x step`, one grid's timeline for the inputs that have a first sample
    time, and a row is shared when two inputs' samples land on the same instant. `shift` is the clock offset
    the sidecar says was used, which the test has already checked against what it set.
    """
    starts = {channel: records[channel].meter_start for channel in channels}
    origin = min(starts.values())
    rows: dict[int, dict[str, Any]] = {}
    for channel in channels:
        record = records[channel]
        for pair, (low, high) in enumerate(zip(record.minimum, record.maximum)):
            offset = timedelta(seconds=pair * record.step_s)
            meter_when = record.meter_start + offset
            elapsed = (offset + (record.meter_start - origin)).total_seconds()
            row = rows.setdefault(round(elapsed * 1e6), {"elapsed": elapsed, "meter_when": meter_when,
                                                         "cells": {}})
            row["cells"][channel] = (low, high)
    return [rows[key] for key in sorted(rows)]


def _restore_clock(meter: Fluke123, entry: InstrumentConfig, wait_s: float, tell) -> str | None:
    """Set the meter's clock back to this computer's and prove it by reading the clock back. Returns None
    when it is confirmed, or why it is not.

    The test's own connection first. An interrupt inside a service RPC drops that socket, so a failure there
    is retried through a fresh bounded one; a clock that neither can confirm is left to fail the test with
    the bench command that fixes it by hand."""
    problem = _sync_and_confirm(meter, "this test's connection", tell)
    if problem is None:
        return None
    tell(f"the meter's clock is not back yet ({problem}); trying again on a fresh connection")
    fresh: Fluke123 | None = None
    try:
        fresh = _connect_meter(entry, "freescope-log-hw-clock", wait_s, tell)
    except Exception as e:  # noqa: BLE001 - the first reason is the one worth keeping
        return f"{problem}, and a fresh connection could not be opened either: {e}"
    try:
        again = _sync_and_confirm(fresh, "a fresh service connection", tell)
        return None if again is None else f"{problem}, and on the fresh connection: {again}"
    except Exception as e:  # noqa: BLE001 - as above
        return f"{problem}, and the fresh connection failed: {e}"
    finally:
        if fresh is not None:
            fresh.close()


def _sync_and_confirm(meter: Fluke123, name: str, tell) -> str | None:
    """`clock --sync` on one connection, then the meter's own clock read back: the meter keeps whole
    seconds, so this close to the PC's is what a set clock looks like."""
    try:
        was = meter.sync_clock()
        back = meter.clock()
    except Exception as e:  # noqa: BLE001 - the caller tries another connection
        return f"{name}: {e}"
    off_s = (back - datetime.now()).total_seconds()
    if abs(off_s) > _CLOCK_CONFIRM_S:
        return f"{name} set the clock but the meter reads {back.isoformat(timespec='seconds')}, {off_s:+.1f} s " \
               "from this computer's"
    tell(f"the meter's clock is back at the PC's: it had been {was.isoformat()}, it reads "
         f"{back.isoformat(timespec='seconds')} ({off_s:+.1f} s)")
    return None
