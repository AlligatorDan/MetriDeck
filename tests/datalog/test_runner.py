"""`LogRunner`: the per-row loop - the cadence, one bounded hold per instrument, notes, a clean end.

Scripted fake sources drive almost all of it: their holds can be refused or gated, their reads can burn
the run's clock, fail, or come back empty. The clock handed to the runner is a real monotonic one, so
the wait between rows is a real wait, but `row_work_s` says how long a row is made to take - which is
what decides whether the next one starts on time, late, or a whole interval after the row that ran long.
`test_held_instrument_does_not_stall_others` is the one that goes through a real broker: the in-process
fake service of the service tests, with a second client holding one of its slots."""
from __future__ import annotations

import contextlib
import json
import threading
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest

from metrideck.datalog import CsvLogWriter, LogDefinition, LogWriteError, ReadingRef
from metrideck.datalog import runner as runner_module
from metrideck.datalog import writer as writer_module
from metrideck.datalog.runner import LogRunner, header_units
from metrideck.errors import Preempted, ProtocolError, ScopeBusy, ScopeTimeout
from metrideck.instruments.fluke import Fluke123
from metrideck.service import launch
from metrideck.service.client import RemoteTransport

from service import test_slots                            # the in-process fake service bench
from service.conftest import make_service, wait_until     # noqa: F401 - fixtures `rig` needs

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses

STARTED = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
INTERVAL = 0.2
TOL = 0.05                      # how far a real wake-up may lag the schedule it was asked for

REF_HZ = ReadingRef("hantek", "ch1.freq")
REF_VPP = ReadingRef("hantek", "ch1.vpp")
REF_MAIN = ReadingRef("fluke123", "A.main")


def make_definition(readings=(REF_HZ, REF_MAIN), interval_s: float = INTERVAL, **kw) -> LogDefinition:
    return LogDefinition(name="Run", readings=tuple(readings), interval_s=interval_s, **kw)


class RunClock:
    """The run's time as the test controls it: a real monotonic clock (so the wait between rows really
    waits), plus `row_work_s` of simulated work that each row's read burns. A row that takes longer than
    the interval is what makes the next one late; the wake-up's own few milliseconds are the jitter."""

    def __init__(self) -> None:
        self.base = time.monotonic()
        self.extra = 0.0
        self.row_work_s = 0.0

    def now(self) -> float:
        return (time.monotonic() - self.base) + self.extra

    def pc(self) -> datetime:
        """The same time as a PC clock, for the CSV's `time` column."""
        return STARTED + timedelta(seconds=self.now())


class _VirtualClock(RunClock):
    """Pure virtual clock, with a stop event to match (`make_log`): for tests of the cadence, and for those that look at
    the whole journal. A slow machine must not make a row late there."""

    def __init__(self) -> None:
        super().__init__()
        self.t = 0.0

    def now(self) -> float:
        return self.t + self.extra


class _VirtualStop:
    def __init__(self, clock: _VirtualClock, wakes_late_s: float = 0.0) -> None:
        self._clock = clock
        self._late = wakes_late_s
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def wait(self, timeout: float | None = None) -> bool:
        if not self._set and timeout is not None and timeout > 0:
            self._clock.t += timeout + self._late
        return self._set


class FakeSource:
    """A scripted `Source`: gated and refusible holds, snapshots that change, reads that burn the run's
    clock, fail, or come back empty, and a capture that records whether it was taken under a hold."""

    def __init__(self, id: str, readings: list[str], *, model: str = "dso2d15",  # noqa: A002
                 units: dict[str, str] | None = None, identity: str = "who",
                 snapshot: dict[str, str] | None = None, clock: RunClock | None = None,
                 burns: bool = False):
        self.id, self.model = id, model
        self.readings = list(readings)
        self.clock, self.burns = clock, burns
        self._units = units or {}
        self._identity = identity
        self._snapshot = dict(snapshot if snapshot is not None else {"CH1 scale": "10"})
        # scripted behaviour, by call number (call 0 of each kind is the startup one, except `read`)
        self.snapshots_at: dict[int, dict[str, str]] = {}    # what that snapshot() returns
        self.long_reads: dict[int, float] = {}               # that read takes this many seconds
        self.empty: dict[int, dict[str, str]] = {}           # that read: {reading: why it is missing}
        self.faults: dict[int, BaseException] = {}           # that read raises this
        self.identity_fails: set[int] = set()
        self.snapshot_fails: set[int] = set()
        self.capture_fails: set[int] = set()
        self.values: dict[str, float | None] = {name: 1.0 for name in readings}
        # holds
        self.held_by: str | None = None                      # refuses every hold as held by that name
        self.refused: set[int] = set()                       # those hold calls are refused
        self.gate: threading.Event | None = None             # that hold waits until it is set
        self.gate_calls: set[int] | None = None              # which hold calls the gate holds (default: first)
        self.entered = threading.Event()                     # set when a gated hold has been entered
        self.after: dict[str, Callable[[], None]] = {}       # run this after that kind of call returns
        self.holds = 0
        self.holds_asked = 0                           # how many holds this source was asked for at all
        self.max_holds = 0
        self.hold_waits: list[float | None] = []
        # what was asked, and under how many holds were open when it was
        self.calls: dict[str, list] = {name: [] for name in
                                      ("identity", "units", "snapshot", "read", "capture")}
        self.asked: dict[str, int] = {name: 0 for name in self.calls}
        self.identity_holds: list[int] = []
        self.units_holds: list[int] = []
        self.snapshot_holds: list[int] = []
        self.capture_holds: list[int] = []
        self.record = True          # off for the 100 000-row test: recording 100 000 calls is the test's
        self._gate_used = False

    def _next_call(self, kind: str) -> int:
        index = self.asked[kind]
        self.asked[kind] += 1
        if self.record:
            self.calls[kind].append(None)
        return index

    def _under_hold(self, where: list[int]) -> None:
        if self.record:
            where.append(self.holds)

    def _after(self, kind: str) -> None:
        """What the test wants to do at exactly this point - usually press Stop."""
        hook = self.after.get(kind)
        if hook is not None:
            hook()

    def asked_of_the_instrument(self) -> dict[str, int]:
        """What was asked of the instrument itself. `units()` is left out: it is answered from the
        model's tables, with no traffic, and the CSV header needs it whether or not a run starts."""
        return {kind: count for kind, count in self.asked.items() if kind != "units"}

    def identity(self) -> str:
        call = self._next_call("identity")
        self._under_hold(self.identity_holds)
        if call in self.identity_fails:
            raise RuntimeError("*IDN? answered nothing")
        answer = self._identity
        self._after("identity")
        return answer

    def units(self, readings: list[str]) -> dict[str, str | None]:
        self._next_call("units")
        self._under_hold(self.units_holds)
        answer = {name: self._units.get(name) for name in readings}
        self._after("units")
        return answer

    def snapshot(self) -> dict[str, str]:
        call = self._next_call("snapshot")
        self._under_hold(self.snapshot_holds)
        if call in self.snapshot_fails:
            raise RuntimeError("no QS block from the meter")
        if call in self.snapshots_at:
            self._snapshot = dict(self.snapshots_at[call])
        answer = dict(self._snapshot)
        self._after("snapshot")
        return answer

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        call = self._next_call("read")
        if self.clock is not None and self.burns:
            seconds = self.long_reads.get(call, self.clock.row_work_s)
            if seconds:
                self.clock.extra += seconds
        if call in self.faults:
            raise self.faults[call]
        missing = self.empty.get(call, {})
        out: dict[str, tuple[float | None, str | None]] = {}
        for name in readings:
            if name in missing:
                out[name] = (None, missing[name])
            elif self.values.get(name) is None:
                out[name] = (None, "no reading")
            else:
                out[name] = (self.values[name], None)
        return out

    def capture(self) -> tuple[object, dict[str, str]]:
        call = self._next_call("capture")
        self.capture_holds.append(self.holds)
        if call in self.capture_fails:
            raise RuntimeError("no trace came back")
        return (f"capture-{self.id}-{call}", dict(self._snapshot))

    @contextlib.contextmanager
    def hold(self, wait_s: float | None):
        call = self.holds_asked
        self.holds_asked += 1
        if self.record:
            self.hold_waits.append(wait_s)
        if self.held_by is not None or call in self.refused:
            raise ScopeBusy(f"scope busy: held by {self.held_by or 'pytest'} (PID 7)",
                            holder={"name": self.held_by or "pytest", "pid": 7})
        if self.gate is not None and not self._gate_used \
                and (self.gate_calls is None or call in self.gate_calls):
            self._gate_used = True
            self.entered.set()
            assert self.gate.wait(20), "the test never let the hold go"
        self.holds += 1
        self.max_holds = max(self.max_holds, self.holds)
        try:
            yield
        finally:
            self.holds -= 1


def make_sources(clock: RunClock | None = None) -> dict:
    """The two instruments of these tests. Only the Hantek burns the run's clock, so one row's work is
    exactly what the test set it to."""
    hantek = FakeSource("hantek", ["ch1.freq", "ch1.vpp"], model="dso2d15",
                        units={"ch1.freq": "Hz", "ch1.vpp": "V"},
                        identity="Hantek DSO2D15 CN000123 (firmware 2.3.1)",
                        snapshot={"CH1 scale": "10", "trigger level": "1.5"}, clock=clock, burns=True)
    fluke = FakeSource("fluke123", ["A.main"], model="fluke123", units={},
                       identity="Fluke 123, sn 1234567", snapshot={"AC range": "100 V"}, clock=clock)
    return {"hantek": hantek, "fluke123": fluke}


def make_log(tmp_path, definition: LogDefinition, sources: dict, *, clock: RunClock | None = None,
             started: datetime = STARTED, **runner_kw) -> tuple[CsvLogWriter, LogRunner]:
    """One log's writer and runner, both on the run's own clock (ruling L6), the writer labelled with
    the units the runner's own helper read (ruling L5)."""
    units = header_units(definition, sources)
    if clock is None:
        writer = CsvLogWriter(tmp_path, definition, sources, started=started, units=units)
        runner = LogRunner(definition, sources, writer, **runner_kw)
    else:
        writer = CsvLogWriter(tmp_path, definition, sources, started=started, clock=clock.now, units=units)
        runner = LogRunner(definition, sources, writer, clock=clock.now, **runner_kw)
        if isinstance(clock, _VirtualClock):
            runner.stop_event = _VirtualStop(clock)
    return writer, runner


def csv_rows(writer) -> list[dict[str, str]]:
    """The CSV as rows of cells, keyed by column name (the header's ` [unit]` left off)."""
    lines = writer.csv_path.read_text(encoding="utf-8").splitlines()
    header = [cell.split(" [")[0] for cell in lines[0].split(",")]
    return [dict(zip(header, line.split(","))) for line in lines[1:]]


def journal_events(writer) -> list[dict]:
    text = writer.journal_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def sidecar(writer) -> dict:
    return json.loads(writer.sidecar_path.read_text(encoding="utf-8"))


def starts_of(writer) -> list[float]:
    return [float(row["elapsed_s"]) for row in csv_rows(writer)]


def make_run(tmp_path, clock: RunClock, definition: LogDefinition, **runner_kw):
    sources = make_sources(clock)
    return make_log(tmp_path, definition, sources, clock=clock, **runner_kw)


# ---- when a run ends ---------------------------------------------------------------------------------------

def test_stops_after_max_rows(tmp_path):
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    writer, runner = make_run(tmp_path, clock, make_definition(max_rows=4))
    assert runner.run() == "rows"
    assert len(csv_rows(writer)) == 4
    meta = sidecar(writer)
    assert meta["rows"] == 4 and meta["stop_reason"] == "rows"


def test_stops_after_duration_never_starts_late_row(tmp_path):
    """A row is never started after the deadline, so a duration cut always lands between rows."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(duration_s=1.0)         # due at 0, 0.2 â€¦ 1.0: the last one never starts
    writer, runner = make_run(tmp_path, clock, definition)
    assert runner.run() == "duration"
    starts = starts_of(writer)
    assert len(starts) == 5
    assert all(start <= 1.0 for start in starts)
    assert all(abs(start - index * INTERVAL) < 0.05 for index, start in enumerate(starts))
    assert sidecar(writer)["stop_reason"] == "duration"


@pytest.mark.parametrize("max_rows, duration_s, expected", [
    (2, 10.0, "rows"),                                  # the row count runs out first
    (50, 0.5, "duration"),                              # the deadline passes after three rows
])
def test_both_limits_first_wins(tmp_path, max_rows, duration_s, expected):
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=max_rows, duration_s=duration_s)
    _, runner = make_run(tmp_path, clock, definition)
    assert runner.run() == expected


def test_stop_from_another_thread_is_immediate(tmp_path):
    """The wait between rows is the stop event's own: Stop does not wait for the next row to be due."""
    definition = make_definition(interval_s=60.0)       # a minute between rows
    sources = make_sources()
    writer = CsvLogWriter(tmp_path, definition, sources, started=STARTED)
    runner = LogRunner(definition, sources, writer)
    timer = threading.Timer(0.1, runner.stop)
    timer.start()
    started = time.monotonic()
    try:
        assert runner.run() == "stopped"
    finally:
        timer.cancel()
    took = time.monotonic() - started
    assert took < 4, f"Stop took {took:.2f} s"           # (the next row: after 60 s)
    assert sidecar(writer)["stop_reason"] == "stopped"
    assert len(csv_rows(writer)) == 1


def test_a_stop_before_the_run_does_no_startup_work(tmp_path):
    """A Stop that arrives before the first hold means no hold at all: the instruments are never asked
    anything, and the log still closes with its reason."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    runner.stop()
    assert runner.run() == "stopped"

    for source in sources.values():
        assert source.holds_asked == 0 and source.max_holds == 0
        assert source.asked_of_the_instrument() == {"identity": 0, "snapshot": 0, "read": 0,
                                                   "capture": 0}, f"{source.id}: {source.asked}"
    meta = sidecar(writer)
    assert meta["stop_reason"] == "stopped" and meta["rows"] == 0
    assert journal_events(writer) == []


def test_stop_while_a_startup_hold_is_waiting_ends_the_run(tmp_path):
    """Stop pressed while the first hold is still being waited for: the hold is released and nothing is
    asked under it, and the other instrument's startup never begins."""
    clock = RunClock()
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    hantek, fluke = sources["hantek"], sources["fluke123"]
    hantek.gate = threading.Event()                      # the very first hold waits for the test

    def stop_while_waiting():
        assert hantek.entered.wait(5), "the runner never asked for the startup hold"
        runner.stop()
        hantek.gate.set()

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    threading.Thread(target=stop_while_waiting, daemon=True).start()
    assert runner.run() == "stopped"

    assert hantek.holds_asked == 1 and hantek.max_holds == 1     # the hold it was in, and it was released
    blank = {"identity": 0, "snapshot": 0, "read": 0, "capture": 0}
    assert hantek.asked_of_the_instrument() == blank, f"work started under a held Stop: {hantek.asked}"
    assert fluke.holds_asked == 0 and fluke.asked_of_the_instrument() == blank
    assert sidecar(writer)["stop_reason"] == "stopped"


def test_stop_between_the_startup_calls_stops_the_rest(tmp_path):
    """Stop is checked between the startup asks: the identity that had already been read is kept, and
    the settings, the second instrument and the first row never happen."""
    clock = RunClock()
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    hantek, fluke = sources["hantek"], sources["fluke123"]

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    hantek.after["identity"] = runner.stop               # Stop pressed just after that answer came back
    assert runner.run() == "stopped"

    assert hantek.asked["identity"] == 1
    assert hantek.asked["snapshot"] == 0 and hantek.asked["read"] == 0
    assert fluke.holds_asked == 0
    assert fluke.asked_of_the_instrument() == {"identity": 0, "snapshot": 0, "read": 0, "capture": 0}
    assert sidecar(writer)["rows"] == 0 and sidecar(writer)["stop_reason"] == "stopped"


def test_stop_from_a_row_callback_does_not_capture(tmp_path):
    """Stop is checked before waveform work: the row whose publication pressed Stop has no capture, and
    the run ends there."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3, waveform_every=1)
    sources = make_sources(clock)
    saved: list[str] = []

    def on_row(info):
        saved.append(f"row {info['row']}")
        runner.stop()                                    # the user pressed Stop as this row appeared

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, on_row=on_row,
                              save_capture=lambda capture, settings, instrument, row: Path(
                                  tmp_path / f"{instrument}-{row}.npz"))
    assert runner.run() == "stopped"

    assert saved == ["row 0"]                            # one row, then Stop
    for source in sources.values():
        assert source.asked["capture"] == 0
    assert sidecar(writer)["counts"]["waveforms"] == 0
    assert not (Path(tmp_path) / "hantek-0.npz").exists()


def test_scheduled_waveforms_skip_a_first_column_that_cannot_capture(tmp_path):
    """Review finding 12: an LCR meter's column first in the run cannot give a waveform. The scheduled one
    comes from the first column that can, with no error note per row for the meter that cannot."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((ReadingRef("openlcr", "primary"), REF_HZ), max_rows=2, waveform_every=1)
    sources = make_sources(clock)
    sources["openlcr"] = FakeSource("openlcr", ["primary"], model="openlcr", units={"primary": "F"},
                                    identity="OpenLCR v1.0.0", snapshot={"freq": "1 kHz"}, clock=clock)
    del sources["fluke123"]
    saved: list = []

    def save(capture, settings, instrument, row):
        saved.append((instrument, row))
        return tmp_path / f"{instrument}-{row}.npz"

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, save_capture=save)
    assert runner.run() == "rows"

    assert saved == [("hantek", 0), ("hantek", 1)]
    assert sources["openlcr"].asked["capture"] == 0
    assert [e for e in journal_events(writer) if e["kind"] == "error"] == []


def test_stop_while_the_waveform_hold_is_being_waited_for_does_not_capture(tmp_path):
    """Stop pressed while the runner is still waiting for the waveform hold: the hold is granted and
    released, but nothing is captured under it and no waveform is noted."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2, waveform_every=1)
    sources = make_sources(clock)
    hantek = sources["hantek"]
    hantek.gate = threading.Event()
    hantek.gate_calls = {2}                     # its holds: startup, row 0, then the waveform one
    saved: list = []

    def save(capture, settings, instrument, row):
        saved.append((instrument, row))
        return tmp_path / f"{instrument}-{row}.npz"

    def stop_while_waiting():
        assert hantek.entered.wait(5), "the runner never asked for the waveform hold"
        runner.stop()
        hantek.gate.set()

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, save_capture=save)
    threading.Thread(target=stop_while_waiting, daemon=True).start()
    assert runner.run() == "stopped"

    assert hantek.asked["capture"] == 0, f"captured under a stopped run: {hantek.asked}"
    assert saved == []
    assert hantek.max_holds == 1                        # the hold it was waiting in, and it was released
    assert [(e["row"], e["instrument"]) for e in journal_events(writer)
            if e["kind"] == "waveform"] == []
    assert sidecar(writer)["counts"]["waveforms"] == 0


def test_what_startup_learned_survives_a_run_that_never_reaches_a_row(tmp_path):
    """An instrument that answered at startup is in the log's record from then on: a Stop during the *next*
    instrument's startup hold leaves no rows, and still reports the first one's identity and settings."""
    clock = RunClock()
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    hantek, fluke = sources["hantek"], sources["fluke123"]
    fluke.gate = threading.Event()
    fluke.gate_calls = {0}                              # the meter's startup hold is the one it waits in

    def stop_while_waiting():
        assert fluke.entered.wait(5), "the runner never asked for the meter's startup hold"
        runner.stop()
        fluke.gate.set()

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    threading.Thread(target=stop_while_waiting, daemon=True).start()
    assert runner.run() == "stopped"

    assert hantek.asked_of_the_instrument() == {"identity": 1, "snapshot": 1, "read": 0, "capture": 0}
    assert fluke.asked_of_the_instrument() == {"identity": 0, "snapshot": 0, "read": 0, "capture": 0}
    meta = sidecar(writer)
    assert meta["rows"] == 0 and meta["stop_reason"] == "stopped"
    assert meta["instruments"]["hantek"]["identity"] == "Hantek DSO2D15 CN000123 (firmware 2.3.1)"
    assert meta["instruments"]["hantek"]["settings_at_start"] == {"CH1 scale": "10",
                                                                  "trigger level": "1.5"}
    assert meta["instruments"]["fluke123"]["identity"] == ""
    assert meta["instruments"]["fluke123"]["settings_at_start"] == {}


# ---- the cadence -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("read_call, row_work", [
    (0, 1.9 * INTERVAL),       # the first row's work outlasts the next row's due time
    (2, 3.0 * INTERVAL),       # one read takes three intervals (a Hantek measure really acquiring)
])
def test_overrun_reschedules_without_burst(tmp_path, read_call, row_work):
    """A row that ran long never pulls the next one after it: one delay note, and the next row starts a
    whole interval after that row started, so the cadence picks up from there."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=5)
    sources = make_sources(clock)
    sources["hantek"].long_reads = {read_call: row_work}
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    runner.stop_event = _VirtualStop(clock)
    assert runner.run() == "rows"

    starts = starts_of(writer)
    assert len(starts) == 5
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    for gap in gaps:
        assert gap >= INTERVAL / 2 - TOL, f"two rows started {gap:.3f} s apart"
    odd = [gap for gap in gaps if abs(gap - INTERVAL) > TOL]
    assert len(odd) == 1 and abs(odd[0] - row_work) < TOL

    delays = [e for e in journal_events(writer) if e["kind"] == "delay"]
    assert len(delays) == 1
    assert delays[0]["row"] == read_call + 1
    assert abs(delays[0]["late_s"] - (row_work - INTERVAL)) < TOL


def test_small_jitter_keeps_cadence(tmp_path):
    """A row that wakes a few milliseconds late never resets the schedule, so 100 rows never drift."""
    interval_s = 1.0
    clock = _VirtualClock()                             # one stall of the disk must not count as drift
    clock.row_work_s = 0.9 * interval_s
    definition = make_definition(interval_s=interval_s, max_rows=100)
    writer, runner = make_run(tmp_path, clock, definition)
    runner.stop_event = _VirtualStop(clock, wakes_late_s=0.02)
    assert runner.run() == "rows"

    starts = starts_of(writer)
    assert len(starts) == 100
    drift = [start - index * interval_s for index, start in enumerate(starts)]
    assert max(drift) == pytest.approx(0.02, abs=2e-3) and min(drift) >= 0     # the jitter, never accumulating
    assert not [e for e in journal_events(writer) if e["kind"] == "delay"]


def test_the_row_wait_is_bounded(tmp_path):
    """Every hold is asked for at most `min(0.5, interval_s / 4)`: one instrument's turn never waits long."""
    clock = RunClock()
    clock.row_work_s = 0.01
    for interval_s, expected in ((0.2, 0.05), (4.0, 0.5)):
        definition = make_definition(interval_s=interval_s, max_rows=1)
        sources = make_sources(clock)
        _, runner = make_log(tmp_path / f"wait-{interval_s}", definition, sources, clock=clock)
        assert runner.run() == "rows"
        for source in sources.values():
            assert set(source.hold_waits) == {expected}     # startup and the row, both bounded


# ---- one instrument held by someone else -------------------------------------------------------------------

@pytest.fixture
def never_the_real_service(tmp_path, monkeypatch):
    """No test here may find the owner's own service, or start one."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))

    def popen(*args, **kwargs):
        raise AssertionError("a test tried to start a real scope service")

    monkeypatch.setattr(launch.subprocess, "Popen", popen)


@pytest.mark.parametrize("held", ["hantek", "fluke123"])
def test_held_instrument_does_not_stall_others(tmp_path, rig, held, never_the_real_service):
    """Through a real broker: a second client holds one slot, and the log keeps the other instrument's
    cadence, leaves the held one's cells empty with "held by â€¦", and never blocks at startup."""
    from metrideck.datalog.sources import FlukeSource, HantekSource
    from metrideck.scope import Scope

    def close_quietly(client) -> None:
        with contextlib.suppress(Exception):
            client.close()

    # everything this test connects is put in the list the moment it is acquired, and all of that happens
    # inside the scope that puts them down: a setup that fails halfway still closes what it opened
    clients: list = []

    def open_client(make):
        client = make()
        clients.append(client)
        return client

    try:
        open_client(lambda: rig.fluke("pytest", share=False) if held == "fluke123"
                    else rig.scope("pytest", share=False))
        scope_transport = open_client(lambda: RemoteTransport.connect(rig.ep, name="log", share=True))
        meter = open_client(lambda: Fluke123.connect("fluke123", name="log", share=True))
        sources = {"hantek": HantekSource(Scope(scope_transport)),
                   "fluke123": FlukeSource(meter, "fluke123")}
        definition = make_definition(max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, sources, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz", "ch1.vpp": "V"},
                                     "fluke123": {"A.main": None}})
        # the runner's first clock() call is the end of its startup, so this bounds startup on its own
        real_clock = time.monotonic
        startup_done: list[float] = []
        before = real_clock()

        def clock() -> float:
            now = real_clock()
            if not startup_done:
                startup_done.append(now)
            return now - before

        runner = LogRunner(definition, sources, writer, clock=clock)
        assert runner.run() == "rows"
        startup_s = startup_done[0] - before

        rows = csv_rows(writer)
        assert len(rows) == 3
        held_column, free_column = (("hantek.ch1.freq", "fluke123.A.main") if held == "hantek"
                                    else ("fluke123.A.main", "hantek.ch1.freq"))
        assert all(row[held_column] == "" for row in rows)         # the held instrument: empty cells
        assert all(row[free_column] != "" for row in rows)         # the other one still reads

        # the cadence, row by row: `elapsed_s` is the run's own monotonic clock
        starts = [float(row["elapsed_s"]) for row in rows]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        assert len(gaps) == 2
        for gap in gaps:
            # (the other one is held for ever, so nobody may wait for it; a slow machine may be late)
            assert INTERVAL / 2 - 0.01 <= gap <= INTERVAL + 2, f"two rows started {gap:.3f} s apart"

        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e["reading"]) for e in errors if e["row"] is not None] == [
            (0, held_column), (1, held_column), (2, held_column)]
        assert [e["instrument"] for e in errors if e["row"] is None] == [held]   # startup said so once too
        for error in errors:
            assert "held by" in error["reason"] and "pytest" in error["reason"]

        # startup never queued for the held instrument: two instruments, at most a row wait each
        assert startup_s <= 2 * runner.row_wait_s + 2, f"startup took {startup_s:.2f} s"
        wait_until(lambda: rig.status()["waiting"] == [] and rig.meter_status()["waiting"] == [])
    finally:
        for client in clients:
            close_quietly(client)

    rig.service.stop()
    # and the session ends the way a real one does: the meter is back at the baud it listens at, and no
    # link to it is left open - whether the log read through it or never got the slot at all
    assert rig.port.meter_baud == 1200
    assert rig.slot.state == "closed"
    if held == "hantek":
        assert rig.port.opens >= 1 and rig.port.is_open is False   # opened for the log, closed again at the end
    else:
        assert rig.port.opens == 0                                 # the held meter's port was never opened


# ---- the service the log works through going away (I2) -------------------------------------------------------

def test_a_lost_service_ends_the_log_instead_of_blanking_it(tmp_path, rig, never_the_real_service):
    """Ruling L11: a log never picks the service back up by itself. When the connection it works through
    dies, the log ends then and there and says which instrument it lost. Running on with that instrument's
    cells empty, to its row limit, and calling the result a finished log, is the failure this rules out."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = HantekSource(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=6)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})
        seen: list[int] = []

        def lose_the_service(row: dict) -> None:
            if len(seen) == 1:
                rig.service.stop()          # the service goes away mid-log, as an idle stop or a crash would
            seen.append(row["row"])

        runner = LogRunner(definition, {"hantek": source}, writer, on_row=lose_the_service)
        reason = runner.run()
        assert reason == "failed: lost connection to hantek", reason

        rows = csv_rows(writer)
        assert [row["hantek.ch1.freq"] != "" for row in rows] == [True, True, False]
        meta = sidecar(writer)
        assert meta["stop_reason"] == reason and meta["rows"] == 3
        assert meta["counts"]["errors"] == 2
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e.get("reading")) for e in errors] == [(2, "hantek.ch1.freq"), (None, None)]
        assert errors[-1]["instrument"] == "hantek" and "lost connection" in errors[-1]["reason"]
    finally:
        with contextlib.suppress(Exception):
            transport.close()


def test_a_meter_that_goes_quiet_mid_log_only_blanks_its_cells(tmp_path, rig, never_the_real_service):
    """The other half of the same rule: the service is up and the meter is not. That is one instrument's
    fault, so the log keeps going - the meter's cells go empty with what the service said, and the log
    ends at its row limit, not as a lost connection."""
    from metrideck.datalog.sources import FlukeSource

    meter = Fluke123.connect("fluke123", name="log", share=True)
    seen: list[int] = []
    try:
        source = FlukeSource(meter, "fluke123")
        definition = make_definition((REF_MAIN,), max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, {"fluke123": source}, started=datetime.now().astimezone(),
                              units={"fluke123": {"A.main": None}})

        def unplug_the_meter(row: dict) -> None:
            seen.append(row["row"])
            if len(seen) == 1:
                rig.port.meter_baud = 2400      # unplugged, as far as the host can tell

        runner = LogRunner(definition, {"fluke123": source}, writer, on_row=unplug_the_meter)
        assert runner.run() == "rows"

        rows = csv_rows(writer)
        assert rows[0]["fluke123.A.main"] != ""
        assert all(row["fluke123.A.main"] == "" for row in rows[1:])
        meta = sidecar(writer)
        assert meta["stop_reason"] == "rows" and meta["rows"] == 3
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e["reading"]) for e in errors if e["row"] is not None] == [
            (1, "fluke123.A.main"), (2, "fluke123.A.main")]
        assert not [e for e in errors if e["row"] is None]      # nothing here ended the log
    finally:
        rig.port.meter_baud = 1200
        with contextlib.suppress(Exception):
            meter.close()


def test_a_service_that_is_gone_before_the_first_row_ends_the_log(tmp_path, rig, never_the_real_service):
    """The connection can go before this run has read anything. Saying "that instrument was not there at
    startup" and blanking every row to the row limit is the failure here: the service this log works
    through is not coming back (ruling L11), so the log ends and says which instrument it lost."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = HantekSource(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})
        rig.service.stop()                            # idle-stopped between connecting and starting

        runner = LogRunner(definition, {"hantek": source}, writer)
        reason = runner.run()
        assert reason == "failed: lost connection to hantek", reason

        assert csv_rows(writer) == []
        meta = sidecar(writer)
        assert meta["stop_reason"] == reason and meta["rows"] == 0
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e.get("instrument")) for e in errors] == [(None, "hantek")]
        assert "the log cannot reach it again" in errors[0]["reason"]
    finally:
        with contextlib.suppress(Exception):
            transport.close()


def test_a_lost_service_at_a_scheduled_capture_ends_the_log(tmp_path, rig, never_the_real_service):
    """A periodic waveform is a request like any other, and the connection can go on the last row of the
    log: reducing that to one missed-waveform note and then reporting the row limit as a finished log is
    the failure here. The rows are the log's; the connection is not coming back."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = HantekSource(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=2, waveform_every=2)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})
        seen: list[int] = []

        def lose_the_service(row: dict) -> None:
            seen.append(row["row"])
            if len(seen) == 2:
                rig.service.stop()                    # the service goes on the row the capture is due for

        runner = LogRunner(definition, {"hantek": source}, writer, on_row=lose_the_service,
                           save_capture=lambda capture, settings, instrument, row: tmp_path / "w.npz")
        reason = runner.run()
        assert reason == "failed: lost connection to hantek", reason

        meta = sidecar(writer)
        assert meta["stop_reason"] == reason and meta["rows"] == 2
        assert not [e for e in journal_events(writer) if e["kind"] == "waveform"]
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e.get("instrument")) for e in errors] == [(1, "hantek"), (None, "hantek")]
        assert "the log cannot reach it again" in errors[-1]["reason"]
    finally:
        with contextlib.suppress(Exception):
            transport.close()


def test_a_lost_reply_to_the_hold_release_ends_the_log(tmp_path, rig, never_the_real_service):
    """The row came back complete and the hold was given back - only the reply to giving it back never
    arrived, because the connection went in that moment. Nothing else in this run asks the service
    anything, so a log that ends at its row limit here never learns the connection is gone."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope

    class GoneAfterTheRead(HantekSource):
        """The connection goes between the row's last read and the release that follows it."""

        def read(self, readings: list[str]):
            values = super().read(readings)
            transport._sock.close()       # the service idle-stopping or dying here is what this looks like
            return values

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = GoneAfterTheRead(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=1)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})

        runner = LogRunner(definition, {"hantek": source}, writer)
        reason = runner.run()
        assert reason == "failed: lost connection to hantek", reason

        rows = csv_rows(writer)
        assert len(rows) == 1 and rows[0]["hantek.ch1.freq"] != ""      # the row it did read is kept
        meta = sidecar(writer)
        assert meta["stop_reason"] == reason and meta["rows"] == 1
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e.get("instrument")) for e in errors] == [(None, "hantek")]
        assert "the log cannot reach it again" in errors[0]["reason"]
    finally:
        with contextlib.suppress(Exception):
            transport.close()


def test_a_takeover_latched_behind_a_complete_row_ends_the_log(tmp_path, rig, never_the_real_service):
    """Ruling F-b: the row came back complete, and the connection was taken over as its hold was given back -
    the release swallows the `Preempted` its reply carried, so nothing this row raised says so. The client
    latched it, and a log that ends at its row limit here reports a finished log over a connection it can
    never use again. The run asks the transport what it latched and ends with the take-over."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.errors import Preempted
    from metrideck.scope import Scope

    why = "pre-empted by other (PID 9999)"

    class TakenOverAfterTheRead(HantekSource):
        def read(self, readings: list[str]):
            values = super().read(readings)
            transport._preempted = Preempted(why)       # what the client keeps once a reply said so
            return values

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = TakenOverAfterTheRead(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=1)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})

        runner = LogRunner(definition, {"hantek": source}, writer)
        reason = runner.run()
        assert reason == f"failed: hantek was taken over: {why}", reason
        assert sidecar(writer)["stop_reason"] == reason
    finally:
        with contextlib.suppress(Exception):
            transport._preempted = None
            transport.close()


def test_a_hantek_read_that_is_taken_over_is_not_one_channels_blank():
    """A take-over is not one channel's failed measurement: it reaches the run, which ends the log."""
    from types import SimpleNamespace

    from metrideck.datalog.sources import HantekSource
    from metrideck.errors import Preempted

    def measure(channel, *items, invalid):
        raise Preempted("pre-empted by other (PID 9999)")

    source = HantekSource(SimpleNamespace(measure=measure, transport=None))
    with pytest.raises(Preempted):
        source.read(["ch1.freq"])


@pytest.mark.parametrize("stop_too", [False, True], ids=["nothing else", "a Stop at the same moment"])
def test_a_lost_reply_to_the_first_hold_ends_the_log_before_any_row(tmp_path, rig, never_the_real_service,
                                                                   stop_too):
    """Startup's own work was answered and the connection went in the reply to giving the hold back, which
    the client swallows: nothing startup raised says the session is over, and the only thing that knows is
    the transport it worked through. Writing a blank first row for an instrument this run can never reach
    again - and with Stop pressed at that same moment, ending as `stopped` with nothing in the journal at
    all - is the failure here. Startup asks the transport what it recorded, on every way out of the hold,
    and stops asking the service anything."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope

    class GoneOnTheRelease(HantekSource):
        """The connection goes between the startup snapshot and the release that follows it. What this source
        is asked after that is the witness that startup stopped rather than tried the row."""

        def __init__(self, scope) -> None:
            super().__init__(scope)
            self.reads = 0

        def snapshot(self) -> dict[str, str]:
            settings = super().snapshot()
            transport._sock.close()              # what the service idle-stopping at this moment looks like
            if stop_too:
                runner.stop()                    # the person pressed Stop as this hold was being given back
            return settings

        def read(self, readings: list[str]):
            self.reads += 1
            return super().read(readings)

    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = GoneOnTheRelease(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})

        runner = LogRunner(definition, {"hantek": source}, writer)
        reason = runner.run()
        assert reason == "failed: lost connection to hantek", reason

        assert source.reads == 0, "startup asked the service for a row after the connection went"
        assert csv_rows(writer) == [], "a row was written for an instrument this run can never reach again"
        meta = sidecar(writer)
        assert meta["stop_reason"] == reason and meta["rows"] == 0
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e.get("instrument")) for e in errors] == [(None, "hantek")]
        assert "the log cannot reach it again" in errors[0]["reason"]
    finally:
        with contextlib.suppress(Exception):
            transport.close()


@pytest.mark.parametrize("stop_too", [False, True], ids=["nothing else", "a Stop at the same moment"])
def test_a_startup_deadline_that_dropped_the_connection_ends_the_log(tmp_path, stop_too):
    """The Fluke client gives every meter operation a budget: when the service does not finish one it started,
    the client drops the socket to stay in step with it and raises `ScopeTimeout`. Startup's own handler sees
    an instrument that did not answer, which is that instrument's blank cells, and goes on to the next row -
    an hour of them, for a meter that is not coming back. The transport knows the session ended, and startup
    has to ask it before it asks the service anything else."""
    from metrideck.errors import ScopeTimeout

    clock = RunClock()
    definition = make_definition((REF_MAIN,), max_rows=3)
    sources = make_sources(clock)
    meter = sources["fluke123"]
    why = "the MetriDeck service did not finish fluke_exchange within 8 s of starting it"

    def drop_the_socket() -> None:
        """The client's own order of events: the socket goes, then the caller is handed its budget's error."""
        meter.lost = why
        if stop_too:
            runner.stop()
        raise ScopeTimeout(why)

    meter.after["identity"] = drop_the_socket          # the startup hold's second ask is the one that fails

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    reason = runner.run()
    assert reason == "failed: lost connection to fluke123", reason

    assert meter.asked["read"] == 0, f"the run asked the meter anyway: {meter.asked}"
    assert csv_rows(writer) == [], "rows were written for a connection this run knows is gone"
    meta = sidecar(writer)
    assert meta["stop_reason"] == reason and meta["rows"] == 0
    errors = [e for e in journal_events(writer) if e["kind"] == "error"]
    assert [(e["row"], e.get("instrument")) for e in errors] == [(None, "fluke123")]
    assert why in errors[0]["reason"] and "the log cannot reach it again" in errors[0]["reason"]


def test_a_row_that_ends_with_its_connection_gone_ends_the_log(tmp_path):
    """A row can be answered and its connection still be finished: the service did not finish an operation
    it had started within its budget, and the client had to drop the socket to stay in step with it. The
    readings are the log's, the connection is not coming back, and the log says so on that row - not at
    the next cadence, and not by reaching its row limit first."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    why = "the MetriDeck service did not finish fluke_exchange within 8 s of starting it"
    meter = sources["fluke123"]
    def gone_at_the_end_of_the_row() -> None:
        """The startup snapshot is call 1: this is the one of the row being read, after its readings came
        back. Startup has its own look for a connection that went, and a row that ends with one gone is what
        this test is about."""
        if meter.asked["snapshot"] >= 2:
            meter.lost = why

    meter.after["snapshot"] = gone_at_the_end_of_the_row     # gone part-way through the row

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    reason = runner.run()
    assert reason == "failed: lost connection to fluke123", reason

    rows = csv_rows(writer)
    assert len(rows) == 1 and all(cell != "" for cell in rows[0].values())   # the row it read is kept
    meta = sidecar(writer)
    assert meta["stop_reason"] == reason and meta["rows"] == 1
    errors = [e for e in journal_events(writer) if e["kind"] == "error"]
    assert [(e["row"], e.get("instrument")) for e in errors] == [(None, "fluke123")]
    assert why in errors[0]["reason"] and "the log cannot reach it again" in errors[0]["reason"]


def test_a_local_meter_that_misremembers_its_baud_is_not_a_lost_connection(tmp_path):
    """`SerialLink.lost` is that link's baud state: a failed recovery means host and meter may no longer agree,
    and only a new session can be trusted. It is not a connection to the MetriDeck service, and a meter on a
    serial cable this program opened itself has no such connection to lose. Reading the one as the other ended
    a healthy log with `failed: lost connection to fluke123` - and the reason the journal carried was the
    literal `True`, which names nothing."""
    from metrideck.datalog.sources import FlukeSource
    from metrideck.instruments.fluke.sim123 import fake_link

    meter = Fluke123(fake_link())
    try:
        # what a resync that found the meter but not its speed leaves behind; the path that sets it is in
        # tests/fluke/test_link_recovery.py
        meter._link._uncertain = True
        assert meter._link.lost, "the link is not saying what a failed baud recovery says"

        source = FlukeSource(meter, "fluke123")
        assert source.lost is None, "the source called the meter's baud state a lost service connection"
        definition = make_definition((REF_MAIN,), max_rows=2)
        writer = CsvLogWriter(tmp_path, definition, {"fluke123": source}, started=datetime.now().astimezone(),
                              units={"fluke123": {"A.main": None}})

        runner = LogRunner(definition, {"fluke123": source}, writer)
        assert runner.run() == "rows", "a baud the link is unsure of ended the log as a lost connection"

        rows = csv_rows(writer)
        assert len(rows) == 2 and all(row["fluke123.A.main"] != "" for row in rows)
        assert sidecar(writer)["stop_reason"] == "rows"
        assert not [e for e in journal_events(writer) if e["kind"] == "error" and e["row"] is None]
    finally:
        with contextlib.suppress(Exception):
            meter.close()


# ---- a connection taken over while the log works through it (ruling F-b) -------------------------------

REF_190 = ReadingRef("fluke190", "R1")


def make_190_source(clock: RunClock | None = None):
    """A Series II in the scripted-fake bench: its readings are display slots, and it shares the service
    client every other instrument does, so a take-over latches on it the same way."""
    return FakeSource("fluke190", ["R1"], model="fluke190", units={},
                      identity="Fluke-190-504 sn 1234567", snapshot={"setup sha256": "ab12"}, clock=clock)


@pytest.mark.parametrize("model,instrument,reading", [
    ("fluke123", "fluke123", "A.main"),
    ("fluke190", "fluke190", "R1"),
], ids=["a 123", "a 190"])
def test_a_taken_over_connection_ends_the_log_after_its_row(tmp_path, model, instrument, reading):
    """Ruling F-b, L11 extended: the service client latches `Preempted` and re-raises it on every later
    request, so a log whose instrument is taken over can never read it again. Blanking that instrument's
    cells to the row limit and calling the result a finished log is the failure here. The row it was reading
    is committed with its blank cells, the run stops after it, and the ending names the take-over."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((ReadingRef(instrument, reading),), max_rows=6)
    source = (make_sources(clock)["fluke123"] if model == "fluke123" else make_190_source(clock))
    why = "pre-empted by other (PID 9999)"
    source.faults[2] = Preempted(why)          # taken over as row 2 is being read

    writer, runner = make_log(tmp_path, definition, {instrument: source}, clock=clock)
    reason = runner.run()
    assert reason == f"failed: {instrument} was taken over: {why}", reason

    rows = csv_rows(writer)
    column = f"{instrument}.{reading}"
    # rows 0 and 1 read; row 2 is committed with a blank cell; the run stops there, not at its row limit
    assert [row[column] != "" for row in rows] == [True, True, False], rows
    meta = sidecar(writer)
    assert meta["stop_reason"] == reason and meta["rows"] == 3
    errors = [e for e in journal_events(writer) if e["kind"] == "error"]
    assert [(e["row"], e.get("instrument")) for e in errors] == [(2, None), (None, instrument)]
    assert why in errors[-1]["reason"] and "the log cannot reach it again" in errors[-1]["reason"]


def test_a_one_row_log_whose_only_row_is_taken_over_is_not_a_success(tmp_path):
    """A one-row log that is taken over on that row does not report `rows`: the takeover ending says why it
    never finished, and the single row is kept with its blank cell."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((REF_MAIN,), max_rows=1)
    sources = make_sources(clock)
    why = "pre-empted by other (PID 9999)"
    sources["fluke123"].faults[0] = Preempted(why)

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    reason = runner.run()
    assert reason == f"failed: fluke123 was taken over: {why}", reason
    assert sidecar(writer)["stop_reason"] == reason and sidecar(writer)["rows"] == 1


def test_a_taken_over_connection_at_startup_ends_the_log_before_any_row(tmp_path):
    """The take-over can be latched before this run reads anything: the startup hold's first ask raises it.
    Writing a blank first row for an instrument this run can never reach again is the failure here."""
    clock = RunClock()
    definition = make_definition((REF_MAIN,), max_rows=3)
    sources = make_sources(clock)
    why = "pre-empted by other (PID 9999)"

    def taken_over() -> None:
        raise Preempted(why)

    sources["fluke123"].after["identity"] = taken_over      # the startup hold's first ask

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    reason = runner.run()
    assert reason == f"failed: fluke123 was taken over: {why}", reason
    assert csv_rows(writer) == []
    assert sidecar(writer)["stop_reason"] == reason and sidecar(writer)["rows"] == 0


def test_a_socket_keeping_timeout_still_blanks_its_row_and_the_log_goes_on(tmp_path):
    """A `ScopeTimeout` that keeps the socket is one instrument's row error, not the log's connection going
    (unlike the deadline that dropped the socket): its cells go empty with the reason and the run reaches its
    row limit."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((REF_MAIN,), max_rows=3)
    sources = make_sources(clock)
    meter = sources["fluke123"]
    meter.faults[1] = ScopeTimeout("the meter did not answer in time")   # socket kept: `lost` stays None

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    reason = runner.run()
    assert reason == "rows", reason

    rows = csv_rows(writer)
    assert [row["fluke123.A.main"] != "" for row in rows] == [True, False, True]
    assert sidecar(writer)["stop_reason"] == "rows" and sidecar(writer)["rows"] == 3
    assert not [e for e in journal_events(writer) if e["kind"] == "error" and e["row"] is None]


# ---- a slot's reported input and unit, journalled by the runner (I5) -----------------------------------

class SlotSource(FakeSource):
    """A source that, like a Series II log source, also says which input and unit each reading slot showed,
    through `slot_sources()`; `change_after_read[row]` is the slot table that row reads."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots: dict[str, tuple[str, str | None]] = {}
        self.change_after_read: dict[int, dict[str, tuple[str, str | None]]] = {}

    def slot_sources(self) -> dict[str, tuple[str, str | None]]:
        return dict(self.slots)

    def read(self, readings):
        call = self.asked["read"]
        if call in self.change_after_read:
            self.slots = dict(self.change_after_read[call])
        return super().read(readings)


def test_slot_sources_are_journaled_when_first_read_and_when_they_change(tmp_path):
    """The runner journals each slot's reported source and unit on the first row it is read, and again whenever
    either changes - and nothing for a row whose slot table is the same. The events reach the journal and the
    sidecar's `recent`, the way every other event does."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((ReadingRef("fluke190", "R1"), ReadingRef("fluke190", "R2")), max_rows=3)
    source = SlotSource("fluke190", ["R1", "R2"], model="fluke190", clock=clock)
    source.slots = {"R1": ("A", "V"), "R2": ("B", "A")}
    source.change_after_read = {2: {"R1": ("A", "V"), "R2": ("C", "Watt")}}   # before row 2, R2 moves to C

    writer, runner = make_log(tmp_path, definition, {"fluke190": source}, clock=clock)
    assert runner.run() == "rows"

    events = [e for e in journal_events(writer) if e["kind"] == "slot_source"]
    assert [(e["row"], e["reading"], e["source"], e["unit"]) for e in events] == [
        (0, "R1", "A", "V"), (0, "R2", "B", "A"), (2, "R2", "C", "Watt")]   # row 1 unchanged journals nothing
    for event in events:
        assert event["instrument"] == "fluke190"
    recent = sidecar(writer)["recent"]["slot_source"]
    assert [(e["row"], e["reading"], e["source"], e["unit"]) for e in recent] == [
        (0, "R1", "A", "V"), (0, "R2", "B", "A"), (2, "R2", "C", "Watt")]


def test_a_slot_table_that_moved_twice_is_a_row_error_not_the_end(tmp_path):
    """A `ProtocolError` from the bracketing - the meter moved its display slots twice - is that instrument's
    row error: its cells go empty with the reason, the journal gets no slot_source for it, and the log goes on."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((ReadingRef("fluke190", "R1"),), max_rows=3)
    source = SlotSource("fluke190", ["R1"], model="fluke190", clock=clock)
    source.slots = {"R1": ("A", "V")}
    source.faults[1] = ProtocolError("R1's display slots changed while they were being read")

    writer, runner = make_log(tmp_path, definition, {"fluke190": source}, clock=clock)
    assert runner.run() == "rows"

    rows = csv_rows(writer)
    assert [row["fluke190.R1"] != "" for row in rows] == [True, False, True]
    journalled = [(e["row"], e["reading"]) for e in journal_events(writer) if e["kind"] == "slot_source"]
    assert journalled == [(0, "R1")]   # row 1 read nothing, and row 2 is the same slot: nothing new journalled


def test_a_meter_plugged_back_in_mid_log_is_read_again(tmp_path, rig, never_the_real_service):
    """The other half of the same rule, with the meter back on the cable before the log ends: one
    instrument going quiet and coming back is its own fault, not the log's connection. Its cells go empty
    for the rows it was not there and fill in again, and nothing in the journal says the log lost it."""
    from metrideck.datalog.sources import FlukeSource

    meter = Fluke123.connect("fluke123", name="log", share=True)
    seen: list[int] = []
    try:
        source = FlukeSource(meter, "fluke123")
        definition = make_definition((REF_MAIN,), max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, {"fluke123": source}, started=datetime.now().astimezone(),
                              units={"fluke123": {"A.main": None}})

        def unplug_and_replug(row: dict) -> None:
            seen.append(row["row"])
            rig.port.powered = len(seen) != 1     # the meter is off after the first row, back on before the third

        runner = LogRunner(definition, {"fluke123": source}, writer, on_row=unplug_and_replug)
        assert runner.run() == "rows"

        rows = csv_rows(writer)
        assert [row["fluke123.A.main"] != "" for row in rows] == [True, False, True]
        meta = sidecar(writer)
        assert meta["stop_reason"] == "rows" and meta["rows"] == 3
        errors = [e for e in journal_events(writer) if e["kind"] == "error"]
        assert [(e["row"], e["reading"]) for e in errors if e["row"] is not None] == [
            (1, "fluke123.A.main")]
        assert not [e for e in errors if e["row"] is None]            # nothing here ended the log
    finally:
        rig.port.powered = True
        with contextlib.suppress(Exception):
            meter.close()


# ---- Ctrl-C in the middle of a real Hantek read (I1) ---------------------------------------------------------

@pytest.mark.parametrize("panel_first", [False, True])
def test_ctrl_c_in_a_hantek_read_ends_the_log_and_gives_the_panel_back(tmp_path, rig, panel_first,
                                                                       never_the_real_service, monkeypatch):
    """Ctrl-C during a Hantek read, through a real broker: the interrupt is the log's ending, not a blank
    cell, and a measurement panel this log borrowed is given back.

    The panel part is the service's to do: the interrupt drops the client's socket (a late reply would be
    read as the next request), so `measure` cannot write the restore over the connection that borrowed the
    panel. It keeps the interrupt as its own failure and the service puts the panel back when that client's
    session ends. A panel that was already on when the row started is left on."""
    from metrideck.datalog.sources import HantekSource
    from metrideck.scope import Scope
    from metrideck.service import client as client_module

    rig.hantek.state["MEAS:ENAB"] = panel_first
    transport = RemoteTransport.connect(rig.ep, name="log", share=True)
    try:
        source = HantekSource(Scope(transport))
        definition = make_definition((REF_HZ,), max_rows=3)
        writer = CsvLogWriter(tmp_path, definition, {"hantek": source}, started=datetime.now().astimezone(),
                              units={"hantek": {"ch1.freq": "Hz"}})
        runner = LogRunner(definition, {"hantek": source}, writer)

        real_send = client_module.send_msg
        items: list[str] = []

        def interrupt_at_the_second_item(sock, header, payload=b""):
            """The item query is the read's own work: the panel has been turned on before it is asked for."""
            if str(header.get("cmd", "")).startswith(":MEASure:CHANnel"):
                items.append(str(header["cmd"]))
                if len(items) == 2:
                    raise KeyboardInterrupt
            return real_send(sock, header, payload)

        monkeypatch.setattr(client_module, "send_msg", interrupt_at_the_second_item)
        try:
            with pytest.raises(KeyboardInterrupt):
                runner.run()
        finally:
            monkeypatch.setattr(client_module, "send_msg", real_send)

        assert len(items) == 2, f"the interrupt never reached an item query: {items}"
        rows = csv_rows(writer)
        assert len(rows) == 1 and rows[0]["hantek.ch1.freq"] != ""    # the log stopped, it did not go blank
        meta = sidecar(writer)
        assert meta["stop_reason"] == "interrupted" and meta["rows"] == 1
        assert writer.journal_path.read_text(encoding="utf-8") == ""  # nothing of the failed row is left
        wait_until(lambda: rig.hantek.state["MEAS:ENAB"] is panel_first, timeout=5.0)
    finally:
        with contextlib.suppress(Exception):
            transport.close()


# ---- what a row says when it is not all there ---------------------------------------------------------------

def test_none_values_noted(tmp_path):
    """A reading that comes back without a value leaves an empty cell and one error event."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((REF_HZ, REF_VPP, REF_MAIN), max_rows=3)
    sources = make_sources(clock)
    sources["fluke123"].empty[2] = {"A.main": "no reading (meter shows none)"}
    sources["hantek"].values["ch1.vpp"] = None
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    rows = csv_rows(writer)
    assert rows[1]["fluke123.A.main"] != "" and rows[2]["fluke123.A.main"] == ""
    assert all(row["hantek.ch1.vpp"] == "" for row in rows)
    assert [(e["row"], e["reading"], e["reason"]) for e in journal_events(writer)] == [
        (0, "hantek.ch1.vpp", "no reading"),
        (1, "hantek.ch1.vpp", "no reading"),
        (2, "hantek.ch1.vpp", "no reading"),
        (2, "fluke123.A.main", "no reading (meter shows none)"),
    ]
    assert sidecar(writer)["counts"]["errors"] == 4


def test_read_fault_empties_only_that_instrument(tmp_path):
    """An instrument that answers nothing: its cells are empty with the reason, and the other one's row
    is still written."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2)
    sources = make_sources(clock)
    sources["hantek"].faults[1] = RuntimeError("USB I/O error: unplugged")
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    rows = csv_rows(writer)
    assert rows[0]["hantek.ch1.freq"] != ""
    assert rows[1]["hantek.ch1.freq"] == "" and rows[1]["fluke123.A.main"] != ""
    assert [(e["row"], e["reading"], e["reason"]) for e in journal_events(writer)] == [
        (1, "hantek.ch1.freq", "USB I/O error: unplugged"),
    ]


def test_settings_change_recorded_with_diff(tmp_path):
    """Someone moves a control between rows: the change is noted with only the keys that differ."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    sources["hantek"].snapshots_at[2] = {"CH1 scale": "2", "trigger level": "1.5"}
    sources["fluke123"].snapshots_at[3] = {"AC range": "10 V"}
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    changes = [e for e in journal_events(writer) if e["kind"] == "settings_change"]
    assert [(c["row"], c["instrument"], c["before"], c["after"]) for c in changes] == [
        (1, "hantek", {"CH1 scale": "10"}, {"CH1 scale": "2"}),
        (2, "fluke123", {"AC range": "100 V"}, {"AC range": "10 V"}),
    ]
    meta = sidecar(writer)
    assert meta["counts"]["settings_changes"] == 2
    assert meta["instruments"]["hantek"]["settings_at_start"] == {"CH1 scale": "10",
                                                                  "trigger level": "1.5"}


def test_identity_and_snapshot_come_from_the_startup_hold(tmp_path):
    """Ruling L5: the runner reads `identity()` inside the startup hold and hands it to the writer, which
    never asks a source for it."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2)
    sources = make_sources(clock)
    sources["hantek"].identity_fails.add(1)             # a later ask would fail; nothing asks again
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    assert sources["hantek"].identity_holds == [1]     # asked once, under the startup hold
    meta = sidecar(writer)
    assert meta["instruments"]["hantek"]["identity"] == "Hantek DSO2D15 CN000123 (firmware 2.3.1)"
    assert meta["instruments"]["hantek"]["settings_at_start"] == {"CH1 scale": "10",
                                                                  "trigger level": "1.5"}


def test_an_instrument_not_ready_at_startup_is_described_on_its_first_good_row(tmp_path):
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    fluke = sources["fluke123"]
    fluke.gate = threading.Event()                     # the first hold asked for waits for the test
    fluke.snapshot_fails.add(0)                        # and at startup its settings did not answer

    def release():
        assert fluke.entered.wait(5), "the runner never asked for the first hold"
        fluke.gate.set()

    threading.Thread(target=release, daemon=True).start()
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    assert fluke.snapshot_holds == [1, 1, 1, 1]        # startup (which failed), then one per row
    assert fluke.identity_holds == [1, 1]              # startup, then the row that described it
    startup = [e for e in journal_events(writer) if e["row"] is None]
    assert [(e["instrument"], e["reason"]) for e in startup] == [("fluke123", "no QS block from the meter")]
    assert sidecar(writer)["instruments"]["fluke123"]["settings_at_start"] == {"AC range": "100 V"}


def test_an_unreachable_instrument_leaves_the_sidecar_blank(tmp_path):
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2)
    sources = make_sources(clock)
    sources["fluke123"].held_by = "pytest"
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    fluke = sources["fluke123"]
    assert fluke.snapshot_holds == [] and fluke.identity_holds == []
    assert all(row["fluke123.A.main"] == "" for row in csv_rows(writer))
    events = journal_events(writer)
    assert [(e["instrument"], e["reason"]) for e in events if e["row"] is None] == [
        ("fluke123", "held by pytest (PID 7)"),
    ]
    assert [
        (e["row"], e["reading"], e["reason"])
        for e in events
        if e["row"] is not None and e.get("kind") != "delay"
    ] == [
        (0, "fluke123.A.main", "held by pytest (PID 7)"),
        (1, "fluke123.A.main", "held by pytest (PID 7)"),
    ]
    meta = sidecar(writer)
    assert meta["instruments"]["fluke123"]["settings_at_start"] == {}
    assert meta["instruments"]["fluke123"]["identity"] == ""


def test_the_snapshot_of_a_failed_row_is_never_the_baseline(tmp_path):
    """An instrument that was not there at startup is described by its first *committed* row. A row whose
    read failed leaves nothing behind: the sidecar says what the instrument said when it first answered,
    and the settings that row found are not reported as a change."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2)
    sources = make_sources(clock)
    fluke = sources["fluke123"]
    fluke.refused.add(0)                                 # startup: another program had the meter
    fluke.faults[0] = RuntimeError("USB I/O error: unplugged")   # row 0 reached it, but the read failed
    fluke.snapshots_at[1] = {"AC range": "10 V"}         # and by the good row its range had changed

    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    meta = sidecar(writer)
    assert meta["instruments"]["fluke123"]["settings_at_start"] == {"AC range": "10 V"}
    assert meta["instruments"]["fluke123"]["identity"] == "Fluke 123, sn 1234567"
    events = journal_events(writer)
    assert [e for e in events if e["kind"] == "settings_change"] == []
    assert [(e["row"], e["reading"], e["reason"]) for e in events
            if e["kind"] == "error" and e["row"] is not None] == [
        (0, "fluke123.A.main", "USB I/O error: unplugged"),
    ]
    assert [(e["instrument"], e["reason"]) for e in events if e["row"] is None] == [
        ("fluke123", "held by pytest (PID 7)"),
    ]


def test_a_failed_first_commit_publishes_no_metadata(tmp_path, monkeypatch):
    """The identity and starting settings of an instrument that only answered at its first row go out with
    that row: when its commit fails, neither of them reaches the sidecar."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition((REF_MAIN,), max_rows=2)
    sources = make_sources(clock)
    sources["fluke123"].refused.add(0)                   # startup: not there
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)

    def refusing_commit(*args, **kwargs):
        raise LogWriteError("the CSV row could not be written")

    monkeypatch.setattr(writer, "commit_row", refusing_commit)
    assert runner.run() == "write error: the CSV row could not be written"

    meta = sidecar(writer)
    assert meta["rows"] == 0
    assert meta["instruments"]["fluke123"]["identity"] == ""
    assert meta["instruments"]["fluke123"]["settings_at_start"] == {}


# ---- waveforms ---------------------------------------------------------------------------------------------

def test_the_header_units_come_from_the_runner(tmp_path):
    """The writer is *told* the column suffixes rather than asking for them (ruling L5): `header_units`
    reads each source's table once - no instrument traffic, so outside every hold - and the writer labels
    its columns from what it was given."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2)
    sources = make_sources(clock)
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"

    header = writer.csv_path.read_text(encoding="utf-8").splitlines()[0]
    assert header == "time,elapsed_s,hantek.ch1.freq [Hz],fluke123.A.main"
    for source in sources.values():
        assert source.asked["units"] == 1, f"{source.id} was asked twice: {source.asked}"
        assert source.units_holds == [0], f"{source.id} was asked for units under a hold"


def test_waveform_saved_after_hold_released(tmp_path):
    """`capture()` is inside the instrument's hold; saving the file is outside every hold."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=4, waveform_every=2)
    sources = make_sources(clock)
    saved = []

    def save(capture, settings, instrument, row):
        saved.append({"capture": capture, "settings": settings, "instrument": instrument, "row": row,
                      "holds": [source.holds for source in sources.values()]})
        return tmp_path / f"{instrument}-{row}.npz"

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, save_capture=save)
    assert runner.run() == "rows"

    assert [s["instrument"] for s in saved] == ["hantek", "hantek"]
    assert [s["row"] for s in saved] == [1, 3]                 # every 2nd committed row
    assert [s["capture"] for s in saved] == ["capture-hantek-0", "capture-hantek-1"]
    assert [s["settings"] for s in saved] == [{"CH1 scale": "10", "trigger level": "1.5"}] * 2
    assert all(all(counts == 0 for counts in s["holds"]) for s in saved)
    assert sources["hantek"].capture_holds == [1, 1]           # capture() itself is under the hold
    assert [(w["row"], w["instrument"], w["npz"])
            for w in journal_events(writer) if w["kind"] == "waveform"] == [
        (1, "hantek", "hantek-1.npz"), (3, "hantek", "hantek-3.npz")]
    assert sidecar(writer)["counts"]["waveforms"] == 2


def test_a_waveform_that_lost_its_metadata_is_journaled_beside_it(tmp_path):
    """A capture whose metadata sidecar could not be written is kept on disk - the waveform is the part worth
    recovering - and the saver says so. The runner must not note that as an ordinary success: the warning
    goes on the line after the waveform it belongs to, naming the same row and the same file, so the log
    itself says which capture has no group and no settings."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2, waveform_every=1)
    sources = make_sources(clock)
    why = "metadata sidecar was not saved (denied); group and settings metadata were not written"

    def save(capture, settings, instrument, row):
        return runner_module.Waveform(tmp_path / f"{instrument}-{row}.npz", why)

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, save_capture=save)
    assert runner.run() == "rows"

    events = journal_events(writer)
    assert [e["kind"] for e in events] == ["waveform", "warning", "waveform", "warning"]
    assert [(e["row"], e["npz"]) for e in events if e["kind"] == "waveform"] == [
        (0, "hantek-0.npz"), (1, "hantek-1.npz")]
    assert [(e["row"], e["npz"], e["reason"]) for e in events if e["kind"] == "warning"] == [
        (0, "hantek-0.npz", why), (1, "hantek-1.npz", why)]
    assert sidecar(writer)["counts"]["waveforms"] == 2      # the capture is there; only its metadata is not


def test_waveform_failure_is_a_note_not_a_stop(tmp_path):
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=2, waveform_every=1)
    sources = make_sources(clock)
    sources["hantek"].capture_fails.add(0)
    saved: list = []

    def save(*args):
        saved.append(args)
        return tmp_path / "x.npz"

    writer, runner = make_log(tmp_path, definition, sources, clock=clock, save_capture=save)
    assert runner.run() == "rows"
    assert len(saved) == 1                                    # the second row's capture worked
    assert [(e["row"], e["instrument"], e["reason"]) for e in journal_events(writer)
            if e["kind"] == "error"] == [(0, "hantek", "no trace came back")]
    assert sidecar(writer)["counts"]["waveforms"] == 1


def test_without_a_save_callback_nothing_is_captured(tmp_path):
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3, waveform_every=1)
    sources = make_sources(clock)
    _, runner = make_log(tmp_path, definition, sources, clock=clock)
    assert runner.run() == "rows"
    assert sources["hantek"].calls["capture"] == []


# ---- ending badly ------------------------------------------------------------------------------------------

def test_keyboard_interrupt_closes_writer(tmp_path):
    """Ctrl-C in the middle of a row: the files end at the last committed row, with the reason."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=10)
    sources = make_sources(clock)
    sources["hantek"].faults[2] = KeyboardInterrupt
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    with pytest.raises(KeyboardInterrupt):
        runner.run()

    assert len(csv_rows(writer)) == 2                         # rows 0 and 1; the third is gone
    assert writer.journal_path.read_text(encoding="utf-8") == ""
    meta = sidecar(writer)
    assert meta["rows"] == 2
    assert meta["stop_reason"] == "interrupted" and meta["stopped"] is not None


def test_write_error_stops_cleanly(tmp_path, monkeypatch):
    """A failed write ends the run: the reason says so, and the log ends at the last committed row."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=10)
    sources = make_sources(clock)
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    real_commit = writer.commit_row
    calls = iter(range(100))

    def flaky(*args, **kwargs):
        if next(calls) == 1:
            raise LogWriteError("writing row 2 to the log: [Errno 28] No space left on device")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(writer, "commit_row", flaky)
    reason = runner.run()
    assert reason == "write error: writing row 2 to the log: [Errno 28] No space left on device"
    assert len(csv_rows(writer)) == 1
    meta = sidecar(writer)
    assert meta["rows"] == 1 and meta["stop_reason"] == reason


def test_a_writer_that_refuses_writes_ends_the_run(tmp_path, monkeypatch):
    """A writer whose rollback failed refuses everything else: that is a write error like any other."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=10)
    sources = make_sources(clock)
    sources["fluke123"].empty[0] = {"A.main": "no reading"}     # something to stage on the first row
    writer, runner = make_log(tmp_path, definition, sources, clock=clock)
    refusal = LogWriteError("the log could not be rolled back; it is not written to again")

    def refuse(*args):
        raise refusal

    monkeypatch.setattr(writer, "stage", refuse)
    assert runner.run() == f"write error: {refusal}"
    assert sidecar(writer)["stop_reason"] == f"write error: {refusal}"


def test_row_events_are_published_only_with_the_row(tmp_path, monkeypatch):
    """`on_row` and `on_notice` hear a row's events after it is committed; a row that fails says nothing,
    even one that had events staged. It fails inside the real writer - the disk runs out as its CSV line
    is written - so what is checked is the rollback: the staged event reaches none of the callbacks, the
    journal, the sidecar's counts or its `recent` tail."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=3)
    sources = make_sources(clock)
    sources["fluke123"].empty[1] = {"A.main": "no reading"}              # row 1: committed
    sources["hantek"].empty[2] = {"ch1.freq": "no valid measurement"}    # staged on the row that fails
    seen_rows: list = []
    seen_notices: list = []
    writer, runner = make_log(tmp_path, definition, sources, clock=clock,
                              on_row=seen_rows.append,
                              on_notice=lambda kind, event: seen_notices.append((kind, event)))
    real_line = writer_module._write_line
    csv_lines = iter(range(100))

    def out_of_space(file, line):
        """The journal's lines are JSON; the CSV's line is not: this fails on the third row's CSV line,
        after `commit_row` has written that row's journal events and before it publishes anything."""
        if not line.startswith("{") and next(csv_lines) == 2:
            raise OSError(28, "No space left on device")
        return real_line(file, line)

    monkeypatch.setattr(writer_module, "_write_line", out_of_space)
    reason = runner.run()
    assert reason.startswith("write error: writing row 3 to "), reason

    assert [row["row"] for row in seen_rows] == [0, 1]
    assert seen_rows[1]["values"][REF_MAIN] is None
    assert seen_notices == [("error", {"row": 1, "reading": "fluke123.A.main", "reason": "no reading"})]
    assert [(e["row"], e["reading"]) for e in journal_events(writer) if e["kind"] == "error"] == [
        (1, "fluke123.A.main")]

    meta = sidecar(writer)
    assert meta["rows"] == 2 and meta["counts"]["errors"] == 1
    assert [e["row"] for e in meta["recent"]["error"]] == [1]


@pytest.mark.parametrize("refusals", [1, 2])
def test_a_sidecar_that_cannot_be_replaced_does_not_end_the_log(tmp_path, monkeypatch, refusals):
    """A backup, an antivirus scan or a Library refresh can deny the writer replacing the sidecar (Windows:
    "Access is denied"). The rows are in the CSV, so an overnight log goes on: it says so once, and the
    sidecar is tried again on a later row."""
    clock = _VirtualClock()
    clock.row_work_s = INTERVAL / 5
    definition = make_definition(max_rows=5)
    sources = make_sources(clock)
    seen_rows: list = []
    seen_notices: list = []
    writer, runner = make_log(tmp_path, definition, sources, clock=clock, on_row=seen_rows.append,
                              on_notice=lambda kind, event: seen_notices.append((kind, event)))
    real_write = writer_module.write_json_atomic
    writes = iter(range(100))

    def refused(path, obj):
        if not obj.get("stopped") and next(writes) < refusals:
            raise PermissionError(5, "Access is denied", str(path))
        real_write(path, obj)

    monkeypatch.setattr(writer_module, "write_json_atomic", refused)
    assert runner.run() == "rows"

    assert [row["row"] for row in seen_rows] == [0, 1, 2, 3, 4] and len(csv_rows(writer)) == 5
    assert [kind for kind, _event in seen_notices] == ["error"]
    assert "Access is denied" in seen_notices[0][1]["reason"] and "tried again" in seen_notices[0][1]["reason"]
    meta = sidecar(writer)
    assert meta["rows"] == 5 and meta["stop_reason"] == "rows"


# ---- the log is closed whatever ends the run -----------------------------------------------------------------

def refuse_the_final_write(monkeypatch) -> None:
    """Sidecar writes work up to the one that records the stop - the only one with `stopped` filled in."""
    real_write = writer_module.write_json_atomic

    def except_the_last(path, obj):
        if obj.get("stopped"):
            raise OSError(28, "No space left on device")
        real_write(path, obj)

    monkeypatch.setattr(writer_module, "write_json_atomic", except_the_last)


def test_a_callback_that_raises_still_closes_the_log(tmp_path):
    """A watcher that dies is not the runner's to fix, but the log is still closed: the sidecar says so,
    and the rows before the failure are the whole log."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5

    def broken(info):
        raise RuntimeError("the Log tab died")

    writer, runner = make_run(tmp_path, clock, make_definition(max_rows=5), on_row=broken)
    with pytest.raises(RuntimeError, match="the Log tab died"):
        runner.run()

    meta = sidecar(writer)
    assert meta["stop_reason"] == "failed" and meta["rows"] == 1
    assert len(csv_rows(writer)) == 1


@pytest.mark.parametrize("how", ["write error", "interrupt"])
def test_a_failing_final_write_keeps_the_failure_that_was_already_there(tmp_path, monkeypatch, how):
    """The run was already ending - a row that could not be written, or Ctrl-C - and the last sidecar
    write failed too: what the caller sees is the first failure, not the one that hid it, and the sidecar
    on disk is still the last good one."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    sources = make_sources(clock)
    if how == "interrupt":
        sources["hantek"].faults[1] = KeyboardInterrupt        # the second row was interrupted
    writer, runner = make_log(tmp_path, make_definition(max_rows=3), sources, clock=clock)

    real_commit = writer.commit_row
    calls = iter(range(100))

    def refusing_commit(*args, **kwargs):
        if next(calls) == 1:                        # the first row got through; the second did not
            raise LogWriteError("the CSV row could not be written")
        return real_commit(*args, **kwargs)

    if how == "write error":
        monkeypatch.setattr(writer, "commit_row", refusing_commit)
    refuse_the_final_write(monkeypatch)

    if how == "write error":
        assert runner.run() == "write error: the CSV row could not be written"
    else:
        with pytest.raises(KeyboardInterrupt):
            runner.run()

    on_disk = json.loads(writer.sidecar_path.read_text(encoding="utf-8"))
    assert on_disk["stop_reason"] is None and on_disk["rows"] == 1


def test_a_failure_only_in_the_final_write_returns_the_write_error(tmp_path, monkeypatch):
    """Nothing else went wrong; only the last sidecar rewrite failed. `run()` keeps its promise and
    returns the write-error reason instead of raising, and the previous sidecar stays on disk."""
    clock = RunClock()
    clock.row_work_s = INTERVAL / 5
    writer, runner = make_run(tmp_path, clock, make_definition(max_rows=2))
    refuse_the_final_write(monkeypatch)

    reason = runner.run()
    assert reason.startswith("write error: writing the final sidecar"), reason
    on_disk = json.loads(writer.sidecar_path.read_text(encoding="utf-8"))
    assert on_disk["stop_reason"] is None and on_disk["rows"] == 1
    assert len(csv_rows(writer)) == 2


# ---- a long degraded run -----------------------------------------------------------------------------------

def test_long_degraded_run_bounded(tmp_path, monkeypatch):
    """100 000 rows, every one late and every one with a fault: the run's traced memory never grows more
    than 5 MB above where it started (peak, not what happens to be held at the end), the sidecar is
    rewritten at most once a second of the run's clock and never forced, and the journal keeps every event.

    A degraded log of 100 000 rows spans 30 000 seconds of run time, so the throttle alone asks for some
    30 000 rewrites. The atomic rewrite itself is the writer's, tested in test_writer.py, so only every
    500th one reaches the disk here and all of them are counted: what is measured is the runner's rate."""
    rows, interval_s = 100_000, 0.2
    clock = RunClock()
    clock.row_work_s = 1.55 * interval_s     # every row outlasts the next one's due time: no real waits
    definition = make_definition((REF_HZ,), interval_s=interval_s, max_rows=rows)
    hantek = FakeSource("hantek", ["ch1.freq"], clock=clock, burns=True, units={"ch1.freq": "Hz"})
    hantek.empty = {call: {"ch1.freq": "no valid measurement"} for call in range(rows)}
    hantek.record = False                    # 100 000 recorded calls is the test's memory, not the runner's
    writer = CsvLogWriter(tmp_path, definition, {"hantek": hantek}, started=STARTED, clock=clock.now)

    asked = 0                                # throttled rewrites the run asked for, and the gaps between
    too_close = 0
    last_rewrite_s: float | None = None
    on_disk = 0
    forced = 0
    in_throttled_call = [False]
    real_write = writer_module.write_json_atomic

    def counting(path, obj):
        nonlocal asked, too_close, last_rewrite_s, on_disk, forced
        if in_throttled_call[0]:
            asked += 1
            at = clock.now()
            if last_rewrite_s is not None and at - last_rewrite_s < 1.0:
                too_close += 1
            last_rewrite_s = at
            on_disk += 1
            if on_disk % 500:
                return                       # the rewrite itself is the writer's, tested in test_writer.py
        real_write(path, obj)

    monkeypatch.setattr(writer_module, "write_json_atomic", counting)
    real_sidecar = writer.write_sidecar

    def watching(*, force: bool = False):
        nonlocal forced
        forced += bool(force)
        in_throttled_call[0] = True
        try:
            return real_sidecar(force=force)
        finally:
            in_throttled_call[0] = False

    monkeypatch.setattr(writer, "write_sidecar", watching)

    tracemalloc.start()
    tracemalloc.reset_peak()                 # the peak above this point, not the biggest line still held
    baseline = tracemalloc.get_traced_memory()[0]      # what was already held when the run started
    try:
        runner = LogRunner(definition, {"hantek": hantek}, writer, clock=clock.now)
        assert runner.run() == "rows"
        _current, peak = tracemalloc.get_traced_memory()   # (current, peak): the peak is the second one
    finally:
        tracemalloc.stop()

    grew_by = peak - baseline
    assert grew_by < 5 * 1024 * 1024, f"the run's traced memory peaked {grew_by / 1e6:.1f} MB above its start"

    delays = rows - 1                        # row 0 starts at once, so only the rows after it can be late
    journal = writer.journal_path.read_text(encoding="utf-8")
    assert journal.count("\n") == rows + delays          # the complete history, one line per event
    first, last = journal.splitlines()[0], journal.splitlines()[-1]
    assert json.loads(first) == {"kind": "error", "row": 0, "reading": "hantek.ch1.freq",
                                 "reason": "no valid measurement"}
    assert json.loads(last) == {"kind": "error", "row": rows - 1, "reading": "hantek.ch1.freq",
                                "reason": "no valid measurement"}

    meta = json.loads(writer.sidecar_path.read_text(encoding="utf-8"))
    assert meta["rows"] == rows and meta["stop_reason"] == "rows"
    assert meta["counts"] == {"errors": rows, "settings_changes": 0, "delays": delays, "waveforms": 0}
    assert all(len(meta["recent"][kind]) == 200 for kind in ("error", "delay"))

    # the runner never forces the throttle, and it asks for at most one rewrite per second of the run
    assert asked > rows / 5                               # the sidecar keeps up with the run
    assert too_close == 0 and forced == 0
    assert writer.csv_path.read_text(encoding="utf-8").count("\n") == rows + 1


# ---- the writer's throttle follows the run's clock (ruling L6) ----------------------------------------------

def test_the_sidecar_throttle_follows_the_runners_clock(tmp_path, monkeypatch):
    """The writer is given no clock of its own; the runner's has to be enough. Its throttle must follow
    that clock rather than the wall clock, or a run whose schedule runs ahead would get one sidecar."""
    rows, interval_s = 40, 0.2
    clock = RunClock()
    clock.row_work_s = 2.0 * interval_s
    definition = make_definition((REF_HZ,), interval_s=interval_s, max_rows=rows)
    hantek = FakeSource("hantek", ["ch1.freq"], clock=clock, burns=True, units={"ch1.freq": "Hz"})
    writer = CsvLogWriter(tmp_path, definition, {"hantek": hantek}, started=STARTED)   # no clock given
    written: list[tuple[float, bool]] = []
    in_sidecar_call = [False]
    real_write = writer_module.write_json_atomic

    def counting(path, obj):
        written.append((clock.now(), in_sidecar_call[0]))
        real_write(path, obj)

    monkeypatch.setattr(writer_module, "write_json_atomic", counting)
    real_sidecar = writer.write_sidecar

    def watching(*args, **kwargs):
        in_sidecar_call[0] = True
        try:
            return real_sidecar(*args, **kwargs)
        finally:
            in_sidecar_call[0] = False

    monkeypatch.setattr(writer, "write_sidecar", watching)
    runner = LogRunner(definition, {"hantek": hantek}, writer, clock=clock.now)
    assert runner.run() == "rows"

    throttled = [when for when, by_sidecar in written if by_sidecar]
    assert len(throttled) >= 3, f"only {len(throttled)} throttled rewrites in " \
                                f"{rows * 2 * interval_s:.0f} seconds of run time"
    assert all(b - a >= 1.0 for a, b in zip(throttled, throttled[1:]))
