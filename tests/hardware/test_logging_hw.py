"""One log across two real instruments, and a TrendPlot download with the meter's clock knowingly wrong.
The whole file is skipped unless FREESCOPE_FLUKE_PORT names the meter's port, and like every hardware
test it is deselected by default.

Bench wiring (assumed, as in the other Hantek hardware tests): the scope's 5 V / 1 kHz probe-compensation
reference on Hantek CH1, and the scope's built-in generator output on Hantek CH2 and on the meter's input
A. The meter's optical cable is on FREESCOPE_FLUKE_PORT, as in docs/hardware-notes.md (Fluke 123 section),
and that port is in the instrument list (`freescope-cli instruments add fluke123 COM6`, once). Close
FreeScope and any other program using either instrument: everything here reaches them through the running
scope service. Leave the scope running with CH1 on, at about 5 ms/div - the settings the per-row cost in
docs/hardware-notes.md was measured at.

Two tests, because they need the meter in different modes. Each one that finds the meter in the other mode
skips and says what to change:

1. scope mode (TrendPlot off), A and B on, manual ranging, A about 200-500 mV/div, timebase 0.5 ms/div
   (up to 5 ms/div), not on HOLD:
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and not trend" tests/hardware/test_logging_hw.py -v
2. TrendPlot on with A and B, running for at least 60 s:
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and trend" tests/hardware/test_logging_hw.py -v

What is changed, and what is put back:

- The Hantek's generator only (modulation and burst off, 1.3 kHz sine at 0.2 V, output on). 1.3 kHz is the
  frequency already proven on input A at this bench, so it is used here instead of the plan's 1 kHz; the
  log's Hantek column is CH1's 1 kHz reference, which is not touched. The generator settings are saved
  before it is changed and put back with `apply_settings` in `finally`, each in its own short `hold()`:
  `preserved()` is not used because it acquires the scope for its whole block, and the log needs the scope
  back between its rows - which is what the second connection's queue delay measures.
- The meter's clock, in the second test: set to the PC's time plus 20 s, and set back to the PC's time in
  `finally` whatever the test did. Nothing else is written to the meter: no setup, memory or front-panel
  commands, and every meter session ends through its client, which leaves the meter at 1200 baud.

Nothing here writes into the owner's `Documents\\FreeScope`: both tests log into their own `tmp_path`, and
`FREESCOPE_DESK_CONFIG` points at a desk config in `tmp_path` whose captures, reports and logs folders are
all in `tmp_path`. The instrument registry and the scope service are the owner's, and only read: the
meter's port comes from the registry (ruling L3) and a log always goes through the service (ruling L9), so
neither is redirected.

The log is run here through `LogRunner` and `CsvLogWriter`, built the way `freescope-cli log` builds it
(`_log_source`: shared, service-only connections, and the meter with `expect_port` from the registry),
rather than as a CLI subprocess: the test has to measure what a row costs before it can choose the cadence,
and has to hold a second connection to the scope while the log runs - neither of which a subprocess can
hand back to it. The CLI's own wiring (options, exit codes, refusing `--direct`) is covered by
`tests/datalog`.
"""
import csv
import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from freescope.datalog import (CsvLogWriter, FlukeSource, HantekSource, LogDefinition, LogRunner, ReadingRef,
                               header_units)
from freescope.datalog.runner import pc_now
from freescope.datalog.trend import save_trend_log
from freescope.desk.config import DeskConfig
from freescope.errors import ProtocolError
from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.setup_map_123 import active_channels, decode_settings
from freescope.instruments.registry import InstrumentConfig, load_instruments, normalize_port
from freescope.scope import SNAPSHOT_KEYS, Scope

PORT = os.environ.get("FREESCOPE_FLUKE_PORT")
if not PORT:
    pytest.skip("set FREESCOPE_FLUKE_PORT (for example COM6) to run the logging bench tests",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

# after the skip: the mode and timebase guards are the other Fluke bench tests' own
from test_fluke123_hw import _need_scope_mode, _need_timebase, _need_trend_mode  # noqa: E402

_GEN_FREQ = 1.3e3             # what the other Fluke bench tests put on A at this timebase
_GEN_AMPLITUDE = 0.2          # V peak to peak, as they do
_REFERENCE_FREQ = 1.0e3       # the scope's probe-compensation output, on CH1: what the log logs
_TOLERANCE = 0.02             # of the frequency, as in the other Fluke bench tests
_SETTLE_S = 3.0               # after a generator change, before the first read of A
_CATCH_UP_S = 20.0            # then keep reading A this long for the meter to show the new signal
_ROW_TRIES = 3                # rows timed before the log, to choose the cadence from
_LOG_DURATION_S = 30.0        # the log's duration
_MIN_INTERVAL_S = 1.0         # never ask for rows faster than this
_ROW_WAIT_S = 0.5             # the runner's MAX_ROW_WAIT_S: what each of its holds asks the service for
_FIRST_ROW_WAIT_S = 40.0      # startup plus a row: how long the second connection waits to be served
_PROBE_SLACK_S = 0.5          # over one row's time before the queue delay counts as a failure
_CLOCK_AHEAD_S = 20.0         # how far the meter's clock is put ahead of the PC's, in the second test
_CLOCK_TOLERANCE_S = 2.0      # the meter's clock is whole seconds, and the log reads it a moment later

GENERATOR_KEYS = tuple(key for key in SNAPSHOT_KEYS if key.startswith(":DDS"))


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
    because the service reads that same list to know which port the meter is on."""
    port = normalize_port(PORT)
    entry = next((c for c in load_instruments() if c.port == port), None)
    if entry is None:
        pytest.skip(f"no configured meter on {port}: run `freescope-cli instruments add fluke123 {port}` first")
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
def wait_s(request) -> float | None:
    """How long a connection waits for another program's turn (`--freescope-wait-scope`, default: forever).
    Every connection here is shared, so it queues rather than fighting for the instrument."""
    return request.config.getoption("--freescope-wait-scope")


# ---- bench helpers ---------------------------------------------------------------------------------

def _on_wait(tell, what: str):
    """Says who has the instrument, as the pytest plugin does, so a bench run is never silent."""
    def notice(holder: dict | None) -> None:
        if holder:
            tell(f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with {what}")
        else:
            tell(f"waiting for {what}")

    return notice


def _open_scope(name: str, wait_s: float | None, tell) -> Scope:
    """One shared client of the scope service, named so `freescope-cli status` says what is using the
    scope. `share=True` is what lets the log, the generator connection and the second connection take
    turns; `service_only=True` is how `freescope-cli log` opens (ruling L9): never a fallback to USB."""
    return Scope.open(None, kind="client", share=True, service_only=True, name=name, wait_s=wait_s,
                      on_wait=_on_wait(tell, "the scope"))


def _connect_meter(entry: InstrumentConfig, name: str, wait_s: float | None, tell) -> Fluke123:
    """The meter as a log connects to it: through the service, shared, on the port the instrument list
    gives it (ruling L3). Closing it ends the session through the client, which leaves the meter at 1200."""
    return Fluke123.connect(entry.id, kind="client", share=True, name=name, wait_s=wait_s,
                            on_wait=_on_wait(tell, f"the meter ({entry.id})"), expect_port=entry.port)


def _need_running(scope: Scope) -> None:
    if not scope.running:
        pytest.skip("the scope is stopped: press Run on it and rerun. A stopped scope hands out its frozen "
                    "frame, so a logged measurement would be a measurement of nothing")


def _need_channel_on(scope: Scope, channel: int) -> None:
    if not scope.channel(channel).enabled:
        pytest.skip(f"CH{channel} is off on the scope: switch it on (it carries the 1 kHz reference the log's "
                    "hantek.ch1.freq column reads) and rerun")


def _save_generator(scope: Scope) -> dict[str, str]:
    """The generator's own settings, in one short hold, as the raw keys `apply_settings` puts back."""
    with scope.transport.hold():
        return scope.settings(GENERATOR_KEYS)


def _set_generator(scope: Scope, tell) -> None:
    """Modulation and burst off, 1.3 kHz at 0.2 V, output on - in one short hold, then released."""
    with scope.transport.hold():
        scope.gen.modulate_off()
        scope.gen.burst_off()
        kept = scope.gen.set("sine", _GEN_FREQ, _GEN_AMPLITUDE)
        scope.gen.enabled = True
    tell(f"generator: {kept['shape']} {kept['freq']:g} Hz at {kept['amplitude']:g} V, output on")


def _restore_generator(scope: Scope, saved: dict[str, str], tell) -> None:
    """Put the generator back, in one short hold. `apply_settings` writes only what is in the snapshot, in
    the order the library restores things in, and warns about anything that will not go back."""
    with scope.transport.hold():
        scope.apply_settings(saved)
    tell("the generator settings are back as they were before the test")


def _need_meter_shows_A(meter: Fluke123, tell) -> None:
    """Input A must be showing the generator before the log starts, because `A.main` is the column the log
    reads and at this bench's 20 us/div it shows nothing at all. Skips, saying what to set, when it is not."""
    try:
        trace = meter.capture("A")[0].channel(1)
    except ProtocolError as e:
        pytest.skip(f"the meter gave no usable trace of A ({e}): put A on the generator output with manual "
                    "ranging and A about 200-500 mV/div, and rerun")
    _need_timebase(trace)
    span_ms, srate = 1e3 * len(trace.volts) / trace.srate, trace.srate
    deadline = time.monotonic() + _CATCH_UP_S
    while True:
        value = meter.readings(["A.main"])["A.main"]
        if value is not None:
            tell(f"meter A reads {value:.4g} V (trace {span_ms:g} ms at {srate:g} Sa/s)")
            return
        if time.monotonic() > deadline:
            pytest.skip("the meter shows no reading on A (---- or OL) with the generator at 1.3 kHz and 0.2 V: "
                        "set its timebase to 0.5 ms/div (up to 5 ms/div), manual ranging, A about "
                        "200-500 mV/div, not on HOLD, and rerun")
        time.sleep(1.0)


def _row_seconds(sources: dict[str, Any], readings: dict[str, list[str]]) -> list[float]:
    """What one row costs, taken the way `LogRunner` takes it: each instrument held for its own turn while
    its settings, identity and readings are asked for. The cadence is set from the slowest of these."""
    taken = []
    for _ in range(_ROW_TRIES):
        started = time.monotonic()
        for ident, source in sources.items():
            with source.hold(_ROW_WAIT_S):
                source.snapshot()
                source.identity()
                source.read(readings[ident])
        taken.append(time.monotonic() - started)
    return taken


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


# ---- the tests -------------------------------------------------------------------------------------

def test_hw_log_hantek_and_fluke(meter_entry: InstrumentConfig, logs_dir: Path, tell, wait_s) -> None:
    """Scope mode. A 30 s log of `hantek:ch1.freq` and `<meter>:A.main` through the real service, with a
    second connection taking its own turn on the scope while the log runs.

    What a row costs on this bench is measured first, and rows are then asked for every 1.5 times the
    slowest one (never faster than once a second), so 30 s holds about 30 / interval rows and the test
    expects that number within 2. The Hantek column is CH1's 1 kHz reference, so every value in it is
    within 2 % of 1 kHz; the meter's column must hold at least one reading. The sidecar must name both
    instruments and say the log ended on its duration.

    The second connection - another shared client of the same scope - waits for the log's first committed
    row and then measures once, timing separately how long its `hold()` waits for the log to hand the scope
    back (never more than one row's time plus 0.5 s, because the log holds an instrument for one row and
    gives it back) and how long its own measurement takes.

    Changes only the Hantek's generator, which is put back whatever happens. The meter is only read.
    """
    log_scope = _open_scope("freescope-log-hw-log", wait_s, tell)
    gen_scope = _open_scope("freescope-log-hw-generator", wait_s, tell)
    probe_scope = _open_scope("freescope-log-hw-probe", wait_s, tell)
    meter = _connect_meter(meter_entry, "freescope-log-hw-log", wait_s, tell)
    try:
        _need_scope_mode(meter)
        _need_running(log_scope)
        _need_channel_on(log_scope, 1)
        saved = _save_generator(gen_scope)
        try:
            _set_generator(gen_scope, tell)
            time.sleep(_SETTLE_S)
            _need_meter_shows_A(meter, tell)

            sources: dict[str, Any] = {"hantek": HantekSource(log_scope),
                                       meter_entry.id: FlukeSource(meter, meter_entry.id)}
            readings = {"hantek": ["ch1.freq"], meter_entry.id: ["A.main"]}
            costs = _row_seconds(sources, readings)
            row_s = max(costs)
            interval_s = max(1.5 * row_s, _MIN_INTERVAL_S)
            tell("row time " + ", ".join(f"{c:.2f} s" for c in costs)
                 + f": rows every {interval_s:.2f} s for {_LOG_DURATION_S:g} s")

            definition = LogDefinition(
                name="bench log",
                readings=(ReadingRef.parse("hantek:ch1.freq"),
                          ReadingRef.parse(f"{meter_entry.id}:A.main")),
                interval_s=interval_s, duration_s=_LOG_DURATION_S)
            first_row = threading.Event()
            writer = CsvLogWriter(logs_dir, definition, sources, started=pc_now(),
                                  units=header_units(definition, sources))
            runner = LogRunner(definition, sources, writer, on_row=lambda row: first_row.set())

            probe_result: dict[str, float] = {}
            log_over = threading.Event()

            def probe() -> None:
                """One measurement from a second shared connection, once the log has committed a row."""
                if not first_row.wait(timeout=_FIRST_ROW_WAIT_S) or log_over.is_set():
                    return
                source = HantekSource(probe_scope)
                queued = time.monotonic()
                with source.hold(_FIRST_ROW_WAIT_S):
                    granted = time.monotonic()
                    value, why = source.read(["ch1.freq"])["ch1.freq"]
                    finished = time.monotonic()
                probe_result.update({"queue_s": granted - queued, "measure_s": finished - granted,
                                     "finished_at": finished})
                tell(f"second connection during the log: waited {granted - queued:.2f} s for its turn on the "
                     f"scope, measured in {finished - granted:.2f} s"
                     + (f", ch1.freq {value:.1f} Hz" if value is not None else f", no reading ({why})"))

            with ThreadPoolExecutor(max_workers=1) as pool:
                probe_future = pool.submit(probe)
                try:
                    reason = runner.run()
                finally:
                    log_over.set()
                    log_ended_at = time.monotonic()
                probe_future.result(timeout=_FIRST_ROW_WAIT_S)     # whatever the probe ran into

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

            expected_rows = int(round(_LOG_DURATION_S / interval_s))
            assert abs(len(cells) - expected_rows) <= 2, (
                f"{len(cells)} rows in {_LOG_DURATION_S:g} s at {interval_s:.2f} s, expected about "
                f"{expected_rows}")

            scope_values = [float(cell[hantek_column]) for cell in cells if cell[hantek_column]]
            assert scope_values, f"no row of the log has a Hantek reading: counts {meta['counts']}"
            for value in scope_values:
                assert value == pytest.approx(_REFERENCE_FREQ, rel=_TOLERANCE), (
                    f"hantek.ch1.freq is {value:.1f} Hz, not about {_REFERENCE_FREQ:g} Hz: is CH1 on the "
                    "scope's 1 kHz reference?")
            meter_values = [float(cell[meter_column]) for cell in cells if cell[meter_column]]
            assert meter_values, f"no row of the log has a meter reading: counts {meta['counts']}"
            assert all(math.isfinite(value) for value in meter_values), meter_values

            assert "queue_s" in probe_result, "the second connection never measured while the log ran"
            assert probe_result["finished_at"] <= log_ended_at, (
                "the second connection only measured after the log had ended, so it said nothing about "
                "taking its turn between rows")
            assert probe_result["queue_s"] <= row_s + _PROBE_SLACK_S, (
                f"the second connection waited {probe_result['queue_s']:.2f} s for the scope, more than one "
                f"row ({row_s:.2f} s) plus {_PROBE_SLACK_S:g} s: the log is holding the scope between rows")

            tell(f"{len(cells)} rows (expected about {expected_rows}) in {writer.csv_path.name}: Hantek read "
                 f"in {len(scope_values)} of {len(cells)} rows at {min(scope_values):.1f}-"
                 f"{max(scope_values):.1f} Hz, meter read in {len(meter_values)} of {len(cells)}, "
                 f"stopped: {reason}, journal {_journal_kinds(writer.journal_path)}")
        finally:
            _restore_generator(gen_scope, saved, tell)
    finally:
        meter.close()
        for scope in (probe_scope, gen_scope, log_scope):
            scope.close()


@pytest.mark.trend
def test_hw_trend_download_clock_offset(meter_entry: InstrumentConfig, logs_dir: Path, tell, wait_s) -> None:
    """TrendPlot mode (A and B on, running for at least 60 s). The meter's clock is put 20 s ahead of this
    computer's, the recording is downloaded as a log, and every time it wrote is checked against the meter's
    own sample times moved back by the offset the sidecar says it used.

    20 s is well inside the minute `save_trend_log` allows, so the times must come out on this computer's
    clock: each row's `time` must be its meter sample time - the channel's `meter_start` plus the row's
    `elapsed_s` - minus `meter_minus_pc_s`, within a second. The sidecar's own `meter_minus_pc_s` must be
    the 20 s that was set, within the whole seconds the meter's clock keeps.

    Changes the meter's clock, and always puts it back to the PC's in `finally`, even when the download or a
    check fails. Nothing else on the meter is touched.
    """
    meter = _connect_meter(meter_entry, "freescope-log-hw-trend", wait_s, tell)
    try:
        _need_trend_mode(meter)
        on = active_channels(decode_settings(meter.setup().raw))
        if on != "AB":
            pytest.skip(f"TrendPlot is running with {on or 'neither A nor B'} on, not both: switch A and B on "
                        "and rerun (the download takes both inputs as one log)")

        ahead = datetime.now() + timedelta(seconds=_CLOCK_AHEAD_S)
        previous = meter.sync_clock(now=ahead)
        tell(f"meter clock was {previous.isoformat()}, set to {ahead.isoformat(timespec='seconds')} "
             f"(the PC's plus {_CLOCK_AHEAD_S:g} s)")
        try:
            csv_path = save_trend_log(meter, "AB", logs_dir, name="TrendPlot offset")
            meta = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
            assert meta["kind"] == "trendplot", meta
            assert meta["time_source"] == "pc", (
                f"the log kept the meter's own times ({meta['meter_minus_pc_s']:.1f} s off), but the clock "
                f"was only {_CLOCK_AHEAD_S:g} s out")
            assert abs(meta["meter_minus_pc_s"] - _CLOCK_AHEAD_S) <= _CLOCK_TOLERANCE_S, (
                f"the sidecar says the clocks were {meta['meter_minus_pc_s']:.1f} s apart, expected about "
                f"{_CLOCK_AHEAD_S:g} s")

            channels = meta["channels"]
            starts = [datetime.fromisoformat(entry["meter_start"]) for entry in channels.values()
                      if entry.get("meter_start")]
            assert len(starts) == len(channels), f"an input's first sample has no time at all: {channels}"
            origin, shift = min(starts), timedelta(seconds=meta["meter_minus_pc_s"])

            header, cells = _read_csv(csv_path)
            assert header[:2] == ["time", "elapsed_s"], header
            assert cells, f"{csv_path.name} has no rows: has TrendPlot been running for 60 s?"
            timed = [row for row in cells if row["time"]]
            assert timed, f"none of the {len(cells)} rows has a time: {channels}"
            worst_s, worst_row = 0.0, timed[0]
            for row in timed:
                # the meter's own sample time, as the sidecar describes it: naive, like the meter's clock.
                # The CSV's time carries this machine's offset, so put the two on one footing.
                sample = (origin + timedelta(seconds=float(row["elapsed_s"])) - shift).astimezone()
                off_s = abs((datetime.fromisoformat(row["time"]) - sample).total_seconds())
                if off_s > worst_s:
                    worst_s, worst_row = off_s, row
            assert worst_s <= 1.0, (
                f"{worst_row['time']} is not its meter sample time "
                f"{(origin + timedelta(seconds=float(worst_row['elapsed_s']))).isoformat()} less "
                f"{meta['meter_minus_pc_s']:.1f} s: it is out by {worst_s:.2f} s")

            tell(f"{csv_path.name}: {len(cells)} rows ({len(timed)} with a time), times are the PC's, the "
                 f"meter was {meta['meter_minus_pc_s']:.1f} s ahead, worst offset {worst_s:.3f} s, grids "
                 + ", ".join(f"{channel} every {entry['step_s']:g} s" for channel, entry in channels.items()))
        finally:
            try:
                was = meter.sync_clock()
                tell(f"the meter's clock is back at the PC's: it had been {was.isoformat()}")
            except Exception as e:  # noqa: BLE001 - nothing else may be left changed, so say how to fix it
                tell(f"COULD NOT SET THE METER'S CLOCK BACK: {e}. Run "
                     f"`freescope-cli fluke --port {meter_entry.port} clock --sync` on the bench")
    finally:
        meter.close()
