"""A TrendPlot recording saved as a log (`datalog.trend.save_trend_log`) and `fluke trend download --log`.

The meter is scripted for the rows, the two channels' own grids and the clock: what matters there is the
arithmetic, not what the simulator happens to have recorded. The two CLI tests drive the real simulated
meter in trend mode (`FREESCOPE_FLUKE_FAKE_MODE=trend`) through the real `Fluke123`, and
`test_single_hold_for_sequence` puts the sequence behind a real lock so a second client's command really
does get kept out (a recorded call order would not prove anything)."""
from __future__ import annotations

import contextlib
import csv
import json
import math
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from click.testing import CliRunner

from freescope import cli_fluke
from freescope.cli import main
from freescope.cli_fluke import _write_trend_csv
from freescope.datalog import trend as trend_module
from freescope.datalog.trend import save_trend_log
from freescope.datalog.writer import COUNT_KEYS
from freescope.instruments.fluke import Fluke123, sim123
from freescope.instruments.fluke.f123 import TrendRecord
from freescope.instruments.registry import add_instrument

from service import test_slots                            # the in-process fake service bench
from service.conftest import make_service                 # noqa: F401 - the fixture `rig` needs

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses

START = datetime(2026, 11, 29, 9, 0, 0)          # the meter clock of the first sample
STAT_ITEMS = ("max", "avg", "min", "max_time", "avg_time", "min_time")


def record(channel: str, *, step_s: float = 1.0, meter_start: datetime | None = START,
           minimum, maximum, unit: str = "V") -> TrendRecord:
    """A `TrendRecord` as `Fluke123.trend` hands one back, stamp derived from its first pair."""
    pairs = len(minimum)
    stamp = None if meter_start is None else meter_start + timedelta(seconds=(pairs - 1) * step_s)
    return TrendRecord(channel, unit, step_s, meter_start, np.array(minimum, dtype=float),
                       np.array(maximum, dtype=float), stamp)


def stats(**values: float | None) -> dict[str, float | None]:
    """The meter's statistics as `readings()` answers them: `stats(A_max=1.0, A_max_time=3600.0)`."""
    out: dict[str, float | None] = {}
    for key, value in values.items():
        channel, item = key.split("_", 1)
        name = f"{channel.upper()}.{item}"
        assert name in {f"{ch}.{i}" for ch in "AB" for i in STAT_ITEMS}, name
        out[name] = value
    return out


class FakeMeter:
    """A scripted TrendPlot meter behind a real lock. Every command takes the meter on its own, as a
    `share=True` client does, and nested takes count depth as the service link does; `pause_before` makes
    it stand between two commands with the meter free, which is where another client would slip in."""

    MODEL = "Fluke 123"
    IDENTITY = "FLUKE 123;V02.04;2019-05-01;English"

    def __init__(self, records: dict[str, TrendRecord], readings: dict[str, float | None],
                 meter_now: datetime, *, pause_before: str | None = None):
        self.records, self.readings_answer, self.meter_now = records, readings, meter_now
        self.pause_before = pause_before
        self.commands: list[tuple[str, int]] = []    # (command, holds already open when it ran)
        self.attempts: list[str] = []                # every command that asked for the meter
        self.paused, self.resume = threading.Event(), threading.Event()
        self._lock = threading.RLock()
        self._depth = 0

    @contextlib.contextmanager
    def hold(self, wait_s: float | None = None):
        with self._lock:
            self.commands.append(("hold", self._depth))      # one acquisition: this line may appear once
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1

    def pc_now(self) -> datetime:
        """This computer's clock, as the caller reads it: recorded where it ran, because the times of the
        whole log hang off the one read made just after the meter's own clock."""
        self.commands.append(("pc clock", self._depth))
        return self.meter_now

    @contextlib.contextmanager
    def _taken(self, name: str):
        self.attempts.append(name)
        with self._lock:                      # the meter: one client's command at a time
            self.commands.append((name, self._depth))     # before this command takes it itself
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1

    def _between_commands(self, name: str) -> None:
        if self.pause_before == name:
            self.paused.set()
            assert self.resume.wait(20), "the test never let go of the meter"

    @property
    def identity(self) -> str:
        """What the meter says it is - a command of its own, because a client of the service asks for it only
        when something wants it, which is exactly when it can land after a hold has been given back."""
        with self._taken("identity"):
            return self.IDENTITY

    def trend(self, channel: str) -> TrendRecord:
        self._between_commands(f"trend {channel}")
        with self._taken(f"trend {channel}"):
            return self.records[channel]

    def readings(self, names) -> dict[str, float | None]:
        self._between_commands("readings")
        with self._taken("readings"):
            return {name: self.readings_answer.get(name) for name in names}

    def clock(self) -> datetime:
        self._between_commands("clock")
        with self._taken("clock"):
            return self.meter_now

    def other_client_command(self) -> None:
        """What another client of this meter does with it: it waits its turn, as the service's queue does."""
        with self._taken("other client"):
            pass


class Bg:
    """`fn` on a thread; `get` waits (bounded) for its result."""

    def __init__(self, fn):
        self.value = None
        self.error = None
        self.done = threading.Event()

        def run():
            try:
                self.value = fn()
            except BaseException as e:  # noqa: BLE001
                self.error = e
            finally:
                self.done.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def get(self, timeout: float = 20):
        assert self.done.wait(timeout), "still running"
        if self.error is not None:
            raise self.error
        return self.value


def wait_until(pred, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.005)


def save(meter: FakeMeter, folder: Path, channels: str = "A", *, pc_now: datetime = START,
         notices: list[str] | None = None, **kw) -> Path:
    """`save_trend_log` with this test's PC clock, collecting what it told the caller about the meter."""
    return save_trend_log(meter, channels, folder, pc_now=lambda: pc_now,
                          on_notice=(notices if notices is not None else []).append, **kw)


def table(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def sidecar(csv_path: Path) -> dict:
    return json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))


def local(when: datetime) -> datetime:
    """A naive wall-clock time as an instant with this machine's UTC offset (what the CSV writes)."""
    return when if when.tzinfo else when.astimezone()


# ---- the rows ---------------------------------------------------------------------------------------------

def test_trend_log_rows_and_empty_nan(tmp_path):
    """One row per sample; a pair the meter has no value for leaves its cells empty, not the row."""
    a = record("A", step_s=1.0, minimum=[1.0, np.nan, 3.0], maximum=[2.0, 5.0, np.nan])
    meter = FakeMeter({"A": a}, stats(A_max=1.0, A_max_time=3600.0), START)
    told: list[str] = []

    path = save(meter, tmp_path, "A", notices=told)

    assert path.name == "2026-11-29_090000_TrendPlot.csv"
    journal = path.with_suffix(".events.jsonl")
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name, journal.name,
                                                          path.with_suffix(".json").name]
    rows = table(path)
    assert rows[0] == ["time", "elapsed_s", "fluke123.A.min [V]", "fluke123.A.max [V]"]
    assert [row[1] for row in rows[1:]] == ["0.0", "1.0", "2.0"]
    assert [row[2:] for row in rows[1:]] == [["1.0", "2.0"], ["", "5.0"], ["3.0", ""]]
    assert [datetime.fromisoformat(row[0]) for row in rows[1:]] == [
        local(START + timedelta(seconds=second)) for second in (0, 1, 2)]
    for row in rows:                              # every row has a cell for every column
        assert len(row) == 4

    raw = path.read_bytes()
    assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")    # UTF-8 without a BOM, LF only

    meta = sidecar(path)
    assert meta["format"] == 1 and meta["kind"] == "trendplot"
    assert meta["name"] == "TrendPlot" and meta["rows"] == 3
    assert meta["journal"] == journal.name
    assert journal.read_text(encoding="utf-8") == ""        # nothing to say: the clocks agree
    assert meta["channels"]["A"]["step_s"] == 1.0
    assert meta["channels"]["A"]["unit"] == "V"
    assert meta["channels"]["A"]["meter_start"] == "2026-11-29T09:00:00"
    assert meta["instruments"]["fluke123"]["identity"] == FakeMeter.IDENTITY
    assert [name for name, _ in meter.commands] == ["hold", "identity", "trend A", "readings", "clock"]
    assert told == []                             # the meter clock is this computer's own


def test_channels_on_different_grids(tmp_path):
    """A every 0.5 s and B every 1 s: one row per distinct sample time, B's cells empty on A's own times."""
    a = record("A", step_s=0.5, minimum=[1.0, 2.0, 3.0, 4.0], maximum=[1.5, 2.5, 3.5, 4.5])
    b = record("B", step_s=1.0, minimum=[10.0, 20.0, 30.0], maximum=[11.0, 21.0, 31.0])
    meter = FakeMeter({"A": a, "B": b}, stats(), START)

    path = save(meter, tmp_path, "AB")

    rows = table(path)
    assert rows[0] == ["time", "elapsed_s", "fluke123.A.min [V]", "fluke123.A.max [V]",
                       "fluke123.B.min [V]", "fluke123.B.max [V]"]
    assert [row[1] for row in rows[1:]] == ["0.0", "0.5", "1.0", "1.5", "2.0"]
    assert [row[2] for row in rows[1:]] == ["1.0", "2.0", "3.0", "4.0", ""]
    assert [row[4] for row in rows[1:]] == ["10.0", "", "20.0", "", "30.0"]
    meta = sidecar(path)["channels"]
    assert (meta["A"]["step_s"], meta["B"]["step_s"]) == (0.5, 1.0)
    assert [name for name, _ in meter.commands] == ["hold", "identity", "trend A", "trend B", "readings", "clock"]


def test_missing_start_relative_only(tmp_path):
    """A record whose stamp the meter could not read: `elapsed_s` from its own first sample, no time."""
    a = record("A", step_s=1.0, meter_start=None, minimum=[1.0, 2.0, 3.0], maximum=[2.0, 3.0, 4.0])
    meter = FakeMeter({"A": a}, stats(), START)

    path = save(meter, tmp_path, "A")

    rows = table(path)
    assert [row[0] for row in rows[1:]] == ["", "", ""]
    assert [row[1] for row in rows[1:]] == ["0.0", "1.0", "2.0"]
    assert [row[2:] for row in rows[1:]] == [["1.0", "2.0"], ["2.0", "3.0"], ["3.0", "4.0"]]
    meta = sidecar(path)["channels"]["A"]
    assert meta["meter_start"] is None and meta["times"] == "relative"


def test_relative_channel_kept_apart_from_an_absolute_one(tmp_path):
    """B has no clock reference while A does: B's samples get their own rows, with the time left empty."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    b = record("B", step_s=1.0, meter_start=None, minimum=[10.0, 20.0, 30.0],
               maximum=[11.0, 21.0, 31.0])
    meter = FakeMeter({"A": a, "B": b}, stats(), START)

    path = save(meter, tmp_path, "AB")

    rows = table(path)
    assert [row[0] != "" for row in rows[1:]] == [True, True, False, False, False]
    assert [row[1] for row in rows[1:]] == ["0.0", "1.0", "0.0", "1.0", "2.0"]
    assert [row[4] for row in rows[1:3]] == ["", ""]                    # B: no sample at A's times
    assert [row[2:4] for row in rows[3:]] == [["", ""], ["", ""], ["", ""]]
    assert [row[4] for row in rows[3:]] == ["10.0", "20.0", "30.0"]
    meta = sidecar(path)["channels"]
    assert meta["B"]["times"] == "relative" and "times" not in meta["A"]


def test_two_relative_channels_never_share_a_row(tmp_path):
    """Neither record has a clock reference, so nothing says their 0.5 s marks are the same instant: each
    channel's rows are its own, and they are never merged."""
    a = record("A", step_s=1.0, meter_start=None, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    b = record("B", step_s=1.0, meter_start=None, minimum=[10.0, 20.0, 30.0],
               maximum=[11.0, 21.0, 31.0])
    meter = FakeMeter({"A": a, "B": b}, stats(), START)

    path = save(meter, tmp_path, "AB")

    rows = table(path)
    assert [row[0] for row in rows[1:]] == [""] * 5                  # nothing on the meter's clock at all
    assert [row[1] for row in rows[1:]] == ["0.0", "1.0", "0.0", "1.0", "2.0"]
    assert [row[2:4] for row in rows[1:]] == [["1.0", "2.0"], ["2.0", "3.0"],
                                              ["", ""], ["", ""], ["", ""]]
    assert [row[4:] for row in rows[1:]] == [["", ""], ["", ""],
                                             ["10.0", "11.0"], ["20.0", "21.0"], ["30.0", "31.0"]]
    meta = sidecar(path)["channels"]
    assert meta["A"]["times"] == meta["B"]["times"] == "relative"
    assert sidecar(path)["rows"] == 5


# ---- the meter clock ---------------------------------------------------------------------------------------

def test_uses_pc_time_when_synced(tmp_path):
    """The meter clock within a minute of this computer: the times are put on this computer's clock."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(minutes=5, seconds=10))
    told: list[str] = []

    path = save(meter, tmp_path, "A", pc_now=START + timedelta(minutes=5), notices=told)

    rows = table(path)
    assert [datetime.fromisoformat(row[0]) for row in rows[1:]] == [
        local(START - timedelta(seconds=10)), local(START - timedelta(seconds=9))]
    meta = sidecar(path)
    assert meta["time_source"] == "pc" and meta["meter_minus_pc_s"] == 10.0
    assert told == []


def test_keeps_meter_time_when_unsynced(tmp_path):
    """Further off than a minute: nothing is invented, the times stay the meter's own, and the caller is
    told."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(minutes=20, seconds=34))
    told: list[str] = []

    path = save(meter, tmp_path, "A", pc_now=START, notices=told)

    rows = table(path)
    times = [datetime.fromisoformat(row[0]) for row in rows[1:]]
    assert times == [START, START + timedelta(seconds=1)]      # the meter's own faces, and nothing else
    assert all(when.tzinfo is None for when in times)          # no offset made up from this computer
    meta = sidecar(path)
    assert meta["time_source"] == "meter" and meta["meter_minus_pc_s"] == 1234.0
    assert told == ["the meter clock is off by 20 min 34 s; times are the meter's"]


def test_the_journal_keeps_the_clock_notice(tmp_path):
    """The log's journal is the complete history on disk: the clock warning is one `notice` line there, in
    the same shape as the runner's events, and a download with nothing to say leaves an empty journal."""
    a = record("A", step_s=1.0, minimum=[1.0], maximum=[2.0])

    off = FakeMeter({"A": a}, stats(), START + timedelta(minutes=20, seconds=34))
    path = save(off, tmp_path, "A", pc_now=START)
    lines = [json.loads(line) for line in
             path.with_suffix(".events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines == [{"kind": "notice", "instrument": "fluke123",
                      "reason": "the meter clock is off by 20 min 34 s; times are the meter's"}]
    assert sidecar(path)["journal"] == path.with_suffix(".events.jsonl").name

    same = FakeMeter({"A": a}, stats(), START)
    path = save(same, tmp_path, "A", pc_now=START)
    assert path.with_suffix(".events.jsonl").read_text(encoding="utf-8") == ""


def test_pc_time_sign(tmp_path):
    """The meter is 20 s ahead, so a meter time becomes 20 s earlier on this computer's clock."""
    a = record("A", step_s=1.0, minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(seconds=20))

    path = save(meter, tmp_path, "A", pc_now=START)

    assert sidecar(path)["meter_minus_pc_s"] == 20.0
    assert datetime.fromisoformat(table(path)[1][0]) == local(START - timedelta(seconds=20))


def test_meter_start_is_the_meter_s_own_time(tmp_path):
    """The sidecar keeps each channel's own first-pair time, unconverted, beside its step."""
    a = record("A", step_s=0.5, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(seconds=30))

    meta = sidecar(save(meter, tmp_path, "A", pc_now=START))

    assert meta["channels"]["A"]["meter_start"] == START.isoformat()
    assert meta["channels"]["A"]["step_s"] == 0.5


# ---- a download that does not finish --------------------------------------------------------------------------

def test_interrupted_row_write_leaves_no_log(tmp_path, monkeypatch):
    """Ctrl-C part-way through the CSV: the log this call started is taken back, and the interrupt is what
    comes out."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0, 3.0], maximum=[2.0, 3.0, 4.0])
    meter = FakeMeter({"A": a}, stats(), START)
    written: list[str] = []
    real = trend_module._write_line

    def interrupted(file, line: str) -> None:
        written.append(line)
        if len(written) == 3:                    # the header and one row got through; this one is cut short
            raise KeyboardInterrupt
        real(file, line)

    monkeypatch.setattr(trend_module, "_write_line", interrupted)

    with pytest.raises(KeyboardInterrupt):
        save(meter, tmp_path, "A")

    assert len(written) == 3                     # it really did stop part-way
    assert list(tmp_path.iterdir()) == []        # no half log left in the log folder


def test_failed_sidecar_leaves_no_log(tmp_path, monkeypatch):
    """A sidecar that cannot be written: the CSV and journal written before it are taken back too."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)

    def refuse(path, obj):
        raise OSError(28, "the disk is full")

    monkeypatch.setattr(trend_module, "write_json_atomic", refuse)

    with pytest.raises(OSError, match="the disk is full"):
        save(meter, tmp_path, "A")
    assert list(tmp_path.iterdir()) == []


def test_a_cleanup_that_cannot_remove_keeps_the_original_error(tmp_path, monkeypatch):
    """Taking the files back can itself fail: the error that started it is still the one reported."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)

    def refuse(path, obj):
        raise OSError(28, "the disk is full")

    def cannot_unlink(self, missing_ok=False, follow_symlinks=True):
        raise OSError(13, "another program has the file")

    monkeypatch.setattr(trend_module, "write_json_atomic", refuse)
    monkeypatch.setattr(Path, "unlink", cannot_unlink)

    with pytest.raises(OSError) as raised:
        save(meter, tmp_path, "A")
    assert "the disk is full" in str(raised.value)
    assert "another program" not in str(raised.value)


def test_a_journal_that_will_not_open_takes_the_reserved_csv_back(tmp_path, monkeypatch):
    """The journal's exclusive create can fail after the CSV has been reserved and opened. On Windows a file
    cannot be deleted while a handle to it is open, so every handle this call opened must be closed before the
    files are taken back - otherwise the reserved CSV is stranded in the log folder."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    real_open = open

    def refuse_journal(path, *args, **kwargs):
        if str(path).endswith(".events.jsonl"):
            raise OSError(13, "the journal would not open")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse_journal)

    with pytest.raises(OSError, match="the journal would not open"):
        save(meter, tmp_path, "A")

    assert list(tmp_path.iterdir()) == []        # the CSV reserve_stem made is gone, not left open and half-named


def test_interrupted_after_the_sidecar_is_published_leaves_no_log(tmp_path, monkeypatch):
    """The sidecar appears in the folder in one `os.replace`, and a Ctrl-C can land right after it: the path
    is registered for cleanup before it is written, so an interrupt between publishing and returning takes
    the whole log back, sidecar included."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    published = trend_module.write_json_atomic

    def interrupt_after_publishing(path, obj):
        published(path, obj)                     # the sidecar is on disk: os.replace has happened
        raise KeyboardInterrupt

    monkeypatch.setattr(trend_module, "write_json_atomic", interrupt_after_publishing)

    with pytest.raises(KeyboardInterrupt):
        save(meter, tmp_path, "A")

    assert list(tmp_path.iterdir()) == []        # no orphan sidecar, and no CSV or journal either


class StubbornClose:
    """The CSV as `reserve_stem` hands it over, except its `close()` raises: a full disk can fail in the flush
    `close` starts with. The real handle is closed first, so cleanup can still unlink - which is what the file
    is only worth reporting for when nothing else went wrong."""

    def __init__(self, file, *, why: str = "the close failed", interrupt: bool = False):
        self._file, self._why, self._interrupt = file, why, interrupt

    def write(self, data) -> int:
        return self._file.write(data)

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()
        if self._interrupt:                          # Ctrl-C pressed while this file was being closed
            raise KeyboardInterrupt
        raise OSError(5, self._why)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_a_close_error_does_not_replace_the_interrupt(tmp_path, monkeypatch):
    """Ctrl-C part-way through the CSV, and the CSV's close then fails too: the person pressing Ctrl-C is told
    what they did, not what the close cost. Both closes are still attempted, so nothing is left behind."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0, 3.0], maximum=[2.0, 3.0, 4.0])
    meter = FakeMeter({"A": a}, stats(), START)
    real_reserve = trend_module.reserve_stem
    real_write = trend_module._write_line
    written: list[str] = []

    def reserve_with_a_bad_close(folder, started, name):
        stem, file = real_reserve(folder, started, name)
        return stem, StubbornClose(file)

    def interrupted(file, line: str) -> None:
        written.append(line)
        if len(written) == 3:                        # the header and one row got through; this one is cut short
            raise KeyboardInterrupt
        real_write(file, line)

    monkeypatch.setattr(trend_module, "reserve_stem", reserve_with_a_bad_close)
    monkeypatch.setattr(trend_module, "_write_line", interrupted)

    with pytest.raises(KeyboardInterrupt):           # not LogWriteError from the close
        save(meter, tmp_path, "A")

    assert len(written) == 3
    assert list(tmp_path.iterdir()) == []


def test_a_close_error_on_its_own_is_the_failure_reported(tmp_path, monkeypatch):
    """Nothing else went wrong and only the close failed: that close is the failure, and it is reported as
    the cause of the `LogWriteError`. The half log is taken back all the same."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    real_reserve = trend_module.reserve_stem

    def reserve_with_a_bad_close(folder, started, name):
        stem, file = real_reserve(folder, started, name)
        return stem, StubbornClose(file)

    monkeypatch.setattr(trend_module, "reserve_stem", reserve_with_a_bad_close)

    with pytest.raises(trend_module.LogWriteError, match="the close failed") as raised:
        save(meter, tmp_path, "A")

    assert isinstance(raised.value.__cause__, OSError)
    assert "the close failed" in str(raised.value.__cause__)
    assert list(tmp_path.iterdir()) == []


def test_the_first_of_two_close_failures_is_the_one_reported(tmp_path, monkeypatch):
    """A full disk can fail the last flush of each file, so both closes can fail. Each is still attempted, so
    nothing is left open on Windows, and the first of them is the failure the caller is told about."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    real_reserve = trend_module.reserve_stem
    real_open = open

    def reserve_with_a_bad_close(folder, started, name):
        stem, file = real_reserve(folder, started, name)
        return stem, StubbornClose(file, why="the CSV close failed")

    def open_with_a_bad_journal(path, *args, **kwargs):
        file = real_open(path, *args, **kwargs)
        if str(path).endswith(".events.jsonl"):
            return StubbornClose(file, why="the journal close failed")
        return file

    monkeypatch.setattr(trend_module, "reserve_stem", reserve_with_a_bad_close)
    monkeypatch.setattr("builtins.open", open_with_a_bad_journal)

    with pytest.raises(trend_module.LogWriteError, match="the journal close failed") as raised:
        save(meter, tmp_path, "A")

    assert "the CSV close failed" not in str(raised.value)   # the CSV's close was attempted, and its noise dropped
    assert list(tmp_path.iterdir()) == []                    # both handles were closed, so both files went


def _journal_interrupted_on_close(monkeypatch):
    real_open = open

    def open_with_an_interrupted_journal(path, *args, **kwargs):
        file = real_open(path, *args, **kwargs)
        if str(path).endswith(".events.jsonl"):
            return StubbornClose(file, interrupt=True)
        return file

    monkeypatch.setattr("builtins.open", open_with_an_interrupted_journal)


def test_ctrl_c_during_the_journal_close_still_closes_the_csv(tmp_path, monkeypatch):
    """Ctrl-C lands while the journal is being closed: the CSV is still closed before cleanup, so Windows lets
    it be removed, and the interrupt is what the caller hears."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    _journal_interrupted_on_close(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        save(meter, tmp_path, "A")

    assert list(tmp_path.iterdir()) == []


def test_ctrl_c_during_a_close_does_not_replace_the_first_failure(tmp_path, monkeypatch):
    """The disk fills while the CSV is written, then Ctrl-C lands during the journal close: the full disk is
    still the failure reported, and both files are closed and taken back."""
    a = record("A", minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START)
    real_write = trend_module._write_line

    def disk_full(file, line: str) -> None:
        if line.startswith("time,"):
            raise OSError(28, "no space left on device")
        real_write(file, line)

    _journal_interrupted_on_close(monkeypatch)
    monkeypatch.setattr(trend_module, "_write_line", disk_full)

    with pytest.raises(trend_module.LogWriteError, match="no space left") as raised:
        save(meter, tmp_path, "A")

    assert isinstance(raised.value.__cause__, OSError) and raised.value.__cause__.errno == 28
    assert list(tmp_path.iterdir()) == []


# ---- the clock across a DST change ---------------------------------------------------------------------------

try:
    NEW_YORK = ZoneInfo("America/New_York")            # a zone with both changes, for the two tests below
except Exception:  # noqa: BLE001 - a machine with no tz database cannot run them
    NEW_YORK = None

FALL_BACK = datetime(2026, 11, 1, 1, 0)                # 02:00 EDT becomes 01:00 EST: an hour happens twice
SPRING = datetime(2026, 3, 8, 2, 0)                    # 02:00 EST is skipped: an hour never happens


@pytest.mark.skipif(NEW_YORK is None, reason="needs the tz database to name a zone that changes clock")
def test_a_record_across_the_hour_that_happens_twice(tmp_path):
    """A meter that does not change its own clock keeps counting while this computer's wall time goes back an
    hour, so the two faces can read the same while their instants are an hour apart. The reconstruction is
    anchored to the PC's own aware reading and moved by what the meter's face says the samples were apart, so
    the rows are instants 120 s apart - not 3,720, which is what putting each face in this machine's zone
    makes of them."""
    a = record("A", step_s=120.0, meter_start=datetime(2026, 11, 1, 1, 59), minimum=[1.0, 2.0],
               maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), datetime(2026, 11, 1, 2, 1))     # the meter's face, still counting
    pc = datetime(2026, 11, 1, 2, 1, tzinfo=NEW_YORK)                     # 02:01 EST: the second 02:01

    path = save(meter, tmp_path, "A", pc_now=pc)

    times = [datetime.fromisoformat(row[0]) for row in table(path)[1:]]
    assert [t.utcoffset() for t in times] == [timedelta(hours=-5), timedelta(hours=-5)]
    assert (times[1] - times[0]).total_seconds() == 120.0
    assert [row[1] for row in table(path)[1:]] == ["0.0", "120.0"]        # the meter's own spacing, kept
    assert sidecar(path)["time_source"] == "pc"                           # the faces did agree


@pytest.mark.skipif(NEW_YORK is None, reason="needs the tz database to name a zone that changes clock")
def test_a_record_that_reaches_the_hour_that_never_happened_is_the_meter_s(tmp_path):
    """The hour this computer skipped is a wall time the meter may well report - and then its face and this
    computer's are an hour apart, which the sync rule refuses to invent a bridge over. The rows keep the
    meter's own times, with no offset bolted onto them, and say so: `elapsed_s` is the part that is true."""
    a = record("A", step_s=120.0, meter_start=datetime(2026, 3, 8, 1, 59), minimum=[1.0, 2.0],
               maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), datetime(2026, 3, 8, 2, 1))      # 02:01 on the meter's face
    pc = datetime(2026, 3, 8, 3, 1, tzinfo=NEW_YORK)                      # this computer jumped to 03:01
    told: list[str] = []

    path = save(meter, tmp_path, "A", pc_now=pc, notices=told)

    assert [row[0] for row in table(path)[1:]] == ["2026-03-08T01:59:00.000", "2026-03-08T02:01:00.000"]
    assert [row[1] for row in table(path)[1:]] == ["0.0", "120.0"]
    meta = sidecar(path)
    assert meta["time_source"] == "meter" and meta["meter_minus_pc_s"] == -3600.0
    assert told == ["the meter clock is off by 1 h 0 min 0 s; times are the meter's"]


def test_an_unsynced_time_carries_no_offset_the_meter_never_reported(tmp_path):
    """A row whose time is the meter's own is written as the meter says it: an offset belongs to a zone, and
    the meter was never asked which one it thinks it is in. `time_source: "meter"` and the notice say whose
    wall clock these faces came from."""
    a = record("A", step_s=1.0, meter_start=START, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(minutes=20, seconds=34))

    path = save(meter, tmp_path, "A", pc_now=START)

    assert [row[0] for row in table(path)[1:]] == [f"{START.isoformat()}.000",
                                                   f"{(START + timedelta(seconds=1)).isoformat()}.000"]
    assert not datetime.fromisoformat(table(path)[1][0]).tzinfo


def test_a_stat_date_the_record_never_reached_is_marked_as_inferred(tmp_path):
    """A statistic is only seconds since midnight, so its date comes from the clock read: the plan's
    one-midnight rule. A record that spans midnight can confirm that rule for the times of day it actually
    covers, and says nothing about the rest - so the sidecar keeps the raw seconds and says which of the two
    it is, rather than leaving a date that might be a day off looking as sure as one the rows prove."""
    a = record("A", step_s=3600.0, meter_start=datetime(2026, 11, 29, 23, 0),
               minimum=[1.0, 2.0, 3.0], maximum=[2.0, 3.0, 4.0])          # 23:00 to 01:00, over midnight
    meter = FakeMeter({"A": a}, stats(A_max=3.0, A_max_time=84600.0,      # 23:30: inside the record
                                      A_min=1.0, A_min_time=72000.0),     # 20:00: the record never says when
                        datetime(2026, 11, 30, 2, 0))

    meta = sidecar(save(meter, tmp_path, "A", pc_now=datetime(2026, 11, 30, 2, 0)))

    assert meta["stats"]["A"]["max"]["meter_seconds_since_midnight"] == 84600.0
    assert meta["stats"]["A"]["max"]["date_verified"] is True
    assert meta["stats"]["A"]["min"]["meter_seconds_since_midnight"] == 72000.0
    assert meta["stats"]["A"]["min"]["date_verified"] is False
    assert datetime.fromisoformat(meta["stats"]["A"]["max"]["time"]) == local(datetime(2026, 11, 29, 23, 30))


def a_repeated_pc_face() -> datetime | None:
    """A wall time this computer's own clock reads twice - the hour a fall-back hands back - or None when this
    machine's clock never changes. `datetime.now()` reads that hour twice without saying which time round it
    is, which is what the test below is about. An hour the clock skips is a different thing: its two readings
    come back as different faces, and the test named for the hour that never happened covers that one."""
    for day in range(1, 366):
        for hour in range(24):
            face = datetime(2026, 1, 1) + timedelta(days=day - 1, hours=hour, minutes=30)
            first, second = face.astimezone(), face.replace(fold=1).astimezone()
            if (first.utcoffset() != second.utcoffset()
                    and first.replace(tzinfo=None) == second.replace(tzinfo=None) == face):
                return face
    return None


REPEATED_PC_FACE = a_repeated_pc_face()


def test_a_stat_time_the_record_meets_on_several_days_certs_no_date(tmp_path):
    """The record's own span confirms a statistic's date only when it leaves one date whose time of day
    falls inside it. A record that runs November 30th through December 3rd meets 09:00 on all four of those
    days, and the sidecar marked the one the clock read happened to infer as verified - a date a day, or
    three, off, presented as one the rows prove."""
    a = record("A", step_s=3600.0, meter_start=datetime(2026, 11, 30, 0, 0),
               minimum=[1.0] * 96, maximum=[2.0] * 96)      # 96 hourly pairs: Nov 30 00:00 to Dec 3 23:00
    meter = FakeMeter({"A": a}, stats(A_max=3.0, A_max_time=32400.0),   # 09:00: met on every one of them
                      datetime(2026, 12, 3, 23, 30))

    meta = sidecar(save(meter, tmp_path, "A", pc_now=datetime(2026, 12, 3, 23, 30)))

    assert meta["stats"]["A"]["max"]["meter_seconds_since_midnight"] == 32400.0
    assert meta["stats"]["A"]["max"]["date_verified"] is False, \
        "a date the record meets four times was marked as one the record proves"


@pytest.mark.skipif(REPEATED_PC_FACE is None, reason="this machine's clock never repeats an hour")
@pytest.mark.parametrize("fold", [0, 1], ids=["first time round", "second time round"])
def test_a_pc_reading_in_the_hour_its_own_clock_repeats_keeps_the_meter_s_times(tmp_path, fold):
    """The hour this computer's clock change hands back is one reading of its own wall clock that cannot be
    tied to one instant: `datetime.now()` says 01:30 twice in a night and does not say which time round. The
    meter's face and this computer's agree exactly, so nothing else here can tell the two apart either, and an
    hour is far too much to pick by guesswork: the rows keep the meter's own times and say so, with
    `elapsed_s` - which neither clock has to be believed for - carrying the spacing.

    The second time round arrives with `fold` already 1 on this platform, so both readings of the face have to
    be asked for by fold: a face taken at its own fold compares with itself, finds one offset, and the log
    anchors an hour away from when it happened."""
    a = record("A", step_s=120.0, meter_start=REPEATED_PC_FACE, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), REPEATED_PC_FACE)          # the two faces read the same
    told: list[str] = []

    path = save(meter, tmp_path, "A", pc_now=REPEATED_PC_FACE.replace(fold=fold), notices=told)

    assert [row[0] for row in table(path)[1:]] == [
        f"{REPEATED_PC_FACE.isoformat()}.000", f"{(REPEATED_PC_FACE + timedelta(seconds=120)).isoformat()}.000"]
    assert [row[1] for row in table(path)[1:]] == ["0.0", "120.0"]
    meta = sidecar(path)
    assert meta["time_source"] == "meter" and meta["meter_minus_pc_s"] == 0.0
    assert meta["time_reason"] == "this computer's clock was in the hour its own clock change repeats"
    assert told == ["this computer's clock was in the hour its own clock change repeats; times are the meter's"]


def test_a_log_says_whose_clock_its_times_came_from(tmp_path):
    """`time_source` on its own leaves a reader guessing when the two clocks agreed but the times are still
    the meter's: the sidecar says why in the same words the notice uses, and the journal keeps that line."""
    a = record("A", step_s=1.0, meter_start=START, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    off = FakeMeter({"A": a}, stats(), START + timedelta(minutes=20, seconds=34))

    meta = sidecar(save(off, tmp_path, "A", pc_now=START))

    assert meta["time_reason"] == "the meter clock is off by 20 min 34 s"


def test_a_log_says_when_its_times_are_the_computer_s(tmp_path):
    """The ordinary case is worth saying too: a reader comparing this log with a capture should not have to
    work out from `meter_minus_pc_s` whose timeline the times sit on."""
    a = record("A", step_s=1.0, meter_start=START, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(seconds=10))

    meta = sidecar(save(meter, tmp_path, "A", pc_now=START))

    assert meta["time_source"] == "pc" and meta["time_reason"] is None


def test_a_log_says_when_it_started_as_an_instant(tmp_path):
    """A log's own start and stop are this computer's instants, offset and all, as the live writer writes
    them: two logs in one folder are compared by when they happened, and a bare wall time is not comparable
    once this computer's clock changes. The meter's own fields - the first pair's time, a statistic's time
    when the clocks disagree - stay the meter's naive faces, which is what they are."""
    a = record("A", step_s=1.0, meter_start=START, minimum=[1.0, 2.0], maximum=[2.0, 3.0])
    meter = FakeMeter({"A": a}, stats(A_max=1.0, A_max_time=3600.0), START + timedelta(minutes=20, seconds=34))

    meta = sidecar(save(meter, tmp_path, "A", pc_now=START))

    assert datetime.fromisoformat(meta["started"]) == local(START)
    assert datetime.fromisoformat(meta["stopped"]).tzinfo is not None
    assert meta["channels"]["A"]["meter_start"] == START.isoformat()      # the meter's face, unchanged
    assert not datetime.fromisoformat(meta["stats"]["A"]["max"]["time"]).tzinfo


# ---- the statistics -----------------------------------------------------------------------------------------

def test_stats_across_midnight(tmp_path):
    """The statistics are seconds since midnight: one later than the clock read's time of day happened on
    the day before it."""
    clock = datetime(2026, 11, 30, 0, 2, 0)
    a = record("A", meter_start=datetime(2026, 11, 29, 23, 0, 0), minimum=[-1.0], maximum=[1.0])
    meter = FakeMeter({"A": a}, stats(A_max=1.0, A_max_time=86300.0, A_avg=0.5, A_avg_time=3600.0,
                                      A_min=-1.0, A_min_time=0.0), clock)

    meta = sidecar(save(meter, tmp_path, "A", pc_now=clock))

    by_item = meta["stats"]["A"]
    assert by_item["max"]["value"] == 1.0 and by_item["max"]["meter_seconds_since_midnight"] == 86300.0
    assert datetime.fromisoformat(by_item["max"]["time"]) == local(datetime(2026, 11, 29, 23, 58, 20))
    # 01:00:00 since midnight is also after the clock read's time of day, so it is the previous day's too
    assert datetime.fromisoformat(by_item["avg"]["time"]) == local(datetime(2026, 11, 29, 1, 0, 0))
    assert datetime.fromisoformat(by_item["min"]["time"]) == local(datetime(2026, 11, 30, 0, 0, 0))


def test_midnight_crossed_during_download(tmp_path):
    """The clock read at the end says the date has already turned over: a statistic 5 s after midnight
    belongs to the new day, not the one the download started on."""
    started = datetime(2026, 11, 30, 23, 59, 58)
    a = record("A", step_s=1.0, meter_start=started, minimum=[1.0, 2.0, 3.0], maximum=[2.0, 3.0, 4.0])
    meter = FakeMeter({"A": a}, stats(A_max=3.0, A_max_time=5.0), datetime(2026, 12, 1, 0, 0, 7))

    path = save(meter, tmp_path, "A", pc_now=datetime(2026, 12, 1, 0, 0, 7))

    assert [datetime.fromisoformat(row[0]) for row in table(path)[1:]] == [
        local(started), local(started + timedelta(seconds=1)), local(started + timedelta(seconds=2))]
    stat = sidecar(path)["stats"]["A"]["max"]
    assert stat["meter_seconds_since_midnight"] == 5.0
    assert datetime.fromisoformat(stat["time"]) == local(datetime(2026, 12, 1, 0, 0, 5))


def test_a_statistic_the_meter_does_not_show(tmp_path):
    """A field the meter answers nothing for: no value, no time, and the row is still written."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(A_max=1.0, A_max_time=3600.0), START)

    meta = sidecar(save(meter, tmp_path, "A"))

    assert meta["stats"]["A"]["max"]["value"] == 1.0
    assert meta["stats"]["A"]["max"]["date_verified"] is False     # 01:00 since midnight, a sample at 09:00
    assert meta["stats"]["A"]["avg"] == {"value": None, "meter_seconds_since_midnight": None, "time": None,
                                         "date_verified": False}   # nothing to verify, and nothing to infer


# ---- the sidecar's shape (the format-1 envelope every log shares) ------------------------------------------

ENVELOPE = ("format", "name", "definition", "instruments", "started", "stopped", "stop_reason", "rows",
            "counts", "recent", "journal")


def test_the_trendplot_sidecar_carries_the_common_envelope(tmp_path):
    """A log's sidecar has one envelope, whoever wrote it: the Logs tab, and anything else that reads a log,
    asks every sidecar in the folder for `counts`, `definition` and `recent`, and a TrendPlot export used to
    answer with a KeyError. Its own fields - the grid of each input, whose clock the times came from, the
    statistics - are added beside the envelope, not instead of it."""
    a = record("A", step_s=1.0, minimum=[1.0, 2.0], maximum=[1.5, 2.5])
    meter = FakeMeter({"A": a}, stats(A_max=2.0, A_max_time=3600.0), START)

    path = save(meter, tmp_path, "A")
    meta = sidecar(path)

    for key in ENVELOPE:
        assert key in meta, f"{key} is missing from a TrendPlot sidecar: {sorted(meta)}"
    assert meta["format"] == 1 and meta["kind"] == "trendplot"
    assert meta["definition"] is None        # nothing was asked for: the meter's own recording is it
    assert meta["counts"] == {key: 0 for key in COUNT_KEYS.values()}   # of the counted kinds, none happened
    assert meta["recent"] == {}                  # and there was nothing to say
    assert meta["stop_reason"] == "downloaded" and meta["rows"] == 2
    assert meta["journal"] == path.with_suffix(".events.jsonl").name
    # what a TrendPlot log knows besides the envelope (ruling L1)
    assert meta["channels"]["A"] == {"unit": "V", "step_s": 1.0, "pairs": 2,
                                     "meter_start": "2026-11-29T09:00:00",
                                     "meter_stamp": "2026-11-29T09:00:01"}
    assert meta["time_source"] == "pc" and meta["stats"]["A"]["max"]["value"] == 2.0


def test_what_the_journal_says_is_in_the_sidecar_too(tmp_path):
    """The clock notice goes to the journal (ruling L8) and to the sidecar's `recent` tail, in the same words:
    a reader of the sidecar alone still learns that these are the meter's times, not this computer's."""
    a = record("A", step_s=1.0, minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START + timedelta(minutes=30))
    told: list[str] = []

    path = save(meter, tmp_path, "A", notices=told)
    meta = sidecar(path)
    (line,) = path.with_suffix(".events.jsonl").read_text(encoding="utf-8").splitlines()
    journal = json.loads(line)

    assert journal["kind"] == "notice"
    assert meta["recent"] == {"notice": [{key: value for key, value in journal.items() if key != "kind"}]}
    assert meta["recent"]["notice"][0]["reason"] == told[0]
    assert meta["time_source"] == "meter"


def test_a_named_meter_is_recorded_under_its_own_id(tmp_path):
    """The columns and the sidecar name the meter the recording came from. Two Fluke 123s on one bench are
    `fluke123` and `fluke123-2` in the instrument list, and a log whose cells say `fluke123` is a log that can
    no longer be traced back to the meter it was taken off."""
    a = record("A", step_s=1.0, minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)

    path = save(meter, tmp_path, "A", instrument="fluke123-2")

    assert table(path)[0] == ["time", "elapsed_s", "fluke123-2.A.min [V]", "fluke123-2.A.max [V]"]
    meta = sidecar(path)
    assert list(meta["instruments"]) == ["fluke123-2"]
    assert meta["instruments"]["fluke123-2"] == {"model": "fluke123", "identity": FakeMeter.IDENTITY,
                                                 "settings_at_start": {}}


# ---- one hold for the whole sequence ---------------------------------------------------------------------------

def test_single_hold_for_sequence(tmp_path):
    """The download is one hold - records, statistics, the meter's clock and the PC clock read that puts them
    in time - and another client of the same meter cannot get a command between its parts."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    b = record("B", minimum=[3.0], maximum=[4.0])
    meter = FakeMeter({"A": a, "B": b}, stats(), START, pause_before="readings")

    download = Bg(lambda: save_trend_log(meter, "AB", tmp_path, pc_now=meter.pc_now))
    assert meter.paused.wait(10), "the download never reached its middle"
    other = Bg(meter.other_client_command)
    wait_until(lambda: "other client" in meter.attempts)

    assert not other.done.wait(0.3), "another client's command came between the download's commands"
    meter.resume.set()
    path = download.get()
    other.get()

    # the whole acquisition, with the hold depth each part ran at: what the meter is, the records, the
    # statistics, the meter's clock and the PC clock that the log's times are moved by, all inside one hold,
    # and the other client's command is nowhere in it
    assert meter.commands[:8] == [("pc clock", 0), ("hold", 0), ("identity", 1), ("trend A", 1), ("trend B", 1),
                                  ("readings", 1), ("clock", 1), ("pc clock", 1)]
    assert [name for name, _ in meter.commands].count("hold") == 1     # one outer acquisition
    assert "other client" in [name for name, _ in meter.commands[8:]]
    assert table(path)[0] == ["time", "elapsed_s", "fluke123.A.min [V]", "fluke123.A.max [V]",
                              "fluke123.B.min [V]", "fluke123.B.max [V]"]


def test_the_identity_the_log_records_is_asked_while_the_meter_is_held(tmp_path, monkeypatch):
    """The other half of ruling L12's hold: a client of the service asks what the meter is only when
    something wants an answer, and what wants one is the sidecar - written after the download, when the meter
    has been handed back and someone else may be holding it for a minute. So the download asks once, inside
    its own hold, and the files are made from what it heard there."""
    a = record("A", minimum=[1.0], maximum=[2.0])
    meter = FakeMeter({"A": a}, stats(), START)
    asked_before_the_files: list = []
    real_reserve = trend_module.reserve_stem

    def watch_the_meter(folder, started, name):
        asked_before_the_files.extend(meter.commands)
        return real_reserve(folder, started, name)

    monkeypatch.setattr(trend_module, "reserve_stem", watch_the_meter)
    path = save_trend_log(meter, "A", tmp_path)

    assert [name for name, _ in asked_before_the_files] == [
        "hold", "identity", "trend A", "readings", "clock"]
    assert all(depth == 1 for _, depth in asked_before_the_files[1:]), asked_before_the_files
    assert sidecar(path)["instruments"]["fluke123"]["identity"] == FakeMeter.IDENTITY
    assert meter.commands == asked_before_the_files       # and nothing asked of the meter after the hold


# ---- freescope-cli fluke trend download ------------------------------------------------------------------------

@pytest.fixture
def ports(monkeypatch):
    """Every simulated meter port the CLI opens, in order, to see what the meter received."""
    made: list[sim123.FakeFluke123Port] = []

    class RecordedPort(sim123.FakeFluke123Port):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(sim123, "FakeFluke123Port", RecordedPort)
    return made


def run_cli(*args, json_output: bool = True):
    """`freescope-cli [--json] fluke --fake …` against the simulated meter."""
    prefix = ["--json"] if json_output else []
    return CliRunner().invoke(main, [*prefix, "fluke", "--fake", *args])


def run_json(*args) -> dict:
    result = run_cli(*args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def assert_closed(ports) -> None:
    """The meter is back at 1200 baud, idle, and the port is closed."""
    assert ports, "no port was opened"
    for port in ports:
        assert port.meter_baud == 1200
        assert not port.busy
        assert not port.is_open


def test_cli_trend_download_log_ab(monkeypatch, tmp_path, ports):
    """`trend download --log AB --out DIR` makes one log: a wide CSV, its sidecar and its journal, in the
    log folder."""
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    logs = tmp_path / "logs"

    data = run_json("trend", "download", "--log", "AB", "--out", str(logs))
    assert data["log"].endswith(".csv")
    path = Path(data["log"])
    journal = path.with_suffix(".events.jsonl")
    assert path.parent == logs
    assert sorted(p.name for p in logs.iterdir()) == [path.name, journal.name,
                                                      path.with_suffix(".json").name]

    rows = table(path)
    assert rows[0] == ["time", "elapsed_s", "fluke123.A.min [V]", "fluke123.A.max [V]",
                       "fluke123.B.min [V]", "fluke123.B.max [V]"]
    assert len(rows) - 1 == data["rows"] >= 240                  # both records share the 0.5 s grid
    assert all(len(row) == 6 for row in rows)
    filled = [row for row in rows[1:] if row[2] != "" and row[4] != ""]
    assert filled and all(math.isfinite(float(cell)) for row in rows[1:] for cell in row[2:] if cell != "")

    meta = sidecar(path)
    assert meta["kind"] == "trendplot" and meta["format"] == 1
    assert meta["journal"] == journal.name
    assert meta["channels"]["A"]["step_s"] == 0.5 and meta["channels"]["B"]["unit"] == "V"
    assert meta["time_source"] in ("pc", "meter")
    assert meta["stats"]["B"]["max"]["value"] == pytest.approx(4.947)

    # the simulated meter's clock is 1995: far from this computer's, so the times stay the meter's and
    # the command says so, in its output and in the log's own journal
    assert meta["time_source"] == "meter"
    notice = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert len(notice) == 1 and notice[0]["kind"] == "notice" and "times are the meter's" in notice[0]["reason"]
    text = run_cli("trend", "download", "--log", "A", "--out", str(logs), json_output=False)
    assert text.exit_code == 0, text.output
    assert "the meter clock is off by" in text.stdout and "times are the meter's" in text.stdout
    assert_closed(ports)


def test_cli_trend_log_refuses_before_the_meter(monkeypatch, tmp_path, ports):
    """The new options are checked before the meter is opened: a wrong combination sends nothing and
    writes nothing, and one command makes one export."""
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    logs = tmp_path / "logs"

    for args, why in [(["trend", "download"], "nothing to download"),
                      (["trend", "download", "--out", str(logs)], "--out is where --log writes"),
                      (["trend", "download", "--log", "AB", "--csv", str(tmp_path / "t.csv")],
                       "two ways to export"),
                      (["trend", "download", "A", "--log", "A", "--csv", str(tmp_path / "t.csv")],
                       "two ways to export"),
                      (["trend", "download", "A", "--log", "AB"], "not the channel given")]:
        result = run_cli(*args)
        assert result.exit_code == 2, result.output
        assert why in result.stderr, result.stderr
    assert ports == []                                # nothing was opened, so nothing was sent
    assert list(tmp_path.iterdir()) == []


def test_cli_trend_log_names_the_meter_it_was_given(monkeypatch, tmp_path, ports):
    """`-i` is not decoration for a log: the cells and the sidecar say which meter the recording came from.
    Two Fluke 123s on one bench are `fluke123` and `fluke123-2`, and a log that names the wrong one cannot be
    traced back to it."""
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    add_instrument("fluke123", "COM7", id="fluke123-2")
    logs = tmp_path / "logs"

    r = CliRunner().invoke(main, ["-i", "fluke123-2", "--json", "fluke", "--fake",
                                  "trend", "download", "--log", "AB", "--out", str(logs)])

    assert r.exit_code == 0, r.output
    (csv_path,) = sorted(logs.glob("*.csv"))
    assert table(csv_path)[0] == ["time", "elapsed_s", "fluke123-2.A.min [V]", "fluke123-2.A.max [V]",
                                  "fluke123-2.B.min [V]", "fluke123-2.B.max [V]"]
    meta = sidecar(csv_path)
    assert list(meta["instruments"]) == ["fluke123-2"]
    assert meta["instruments"]["fluke123-2"]["model"] == "fluke123"
    assert json.loads(r.stdout)["log"] == str(csv_path)
    assert_closed(ports)


# ---- what `trend download --log` may open, and what it holds (ruling L12) ----------------------------------

@pytest.fixture
def no_meter_opened(monkeypatch):
    """Every way the `fluke` group opens a meter, recorded and refused. For these tests the sharpest witness
    that a command was refused in time is that it never asked for a meter at all."""
    asked: list[str] = []

    def refuse(*args, **kwargs):
        asked.append("a meter")
        raise AssertionError("the CLI tried to open a meter")

    monkeypatch.setattr(cli_fluke.Fluke123, "connect", classmethod(refuse))
    monkeypatch.setattr(cli_fluke.Fluke123, "open", classmethod(refuse))
    return asked


def run_fluke(*args, json_output: bool = False):
    """`freescope-cli [--json] fluke …` with no `--fake`: the meter it would open is a real one."""
    prefix = ["--json"] if json_output else []
    return CliRunner().invoke(main, [*prefix, "fluke", *args])


@pytest.mark.parametrize("args, why", [
    (["--direct", "--port", "COM6", "trend", "download", "--log", "AB"], "direct"),
    (["--port", "COM9", "trend", "download", "--log", "AB"], "instrument list"),
])
def test_a_trend_log_refuses_a_meter_it_may_not_open(tmp_path, no_meter_opened, args, why):
    """Ruling L12: a TrendPlot export is a log, so it is written through the service, on a port the
    instrument list knows. `--direct`, and a port no configured meter is on, are refused while nothing has
    been opened - no connection, no meter traffic, no files - which is what the refused openers prove."""
    logs = tmp_path / "logs"
    r = run_fluke(*args, "--out", str(logs))

    assert r.exit_code == 2, r.output
    assert why in r.stderr, r.stderr
    assert no_meter_opened == [], f"the command asked for {no_meter_opened}"
    assert not logs.exists()


def test_a_trend_log_with_no_meter_registered_says_register_one(tmp_path, no_meter_opened):
    """The advice for "no Fluke configured" has to fit the command that asked. With nothing in the instrument
    list, the shared message offers `--port`: a plain `trend download A`, and its `--csv`, take that and open
    the cable themselves, exactly as Plan 1 always did. A `--log` refuses that very port a moment later, so the
    person who followed the advice was refused by the command they were typing. A log is told how to register
    the meter; the plain download keeps the advice it has always had."""
    r = run_fluke("trend", "download", "--log", "AB", "--out", str(tmp_path / "logs"))

    assert r.exit_code == 2, r.output
    assert "instruments add fluke123" in r.stderr, r.stderr
    assert "to open a serial port directly" not in r.stderr, r.stderr
    assert no_meter_opened == [], f"the command asked for {no_meter_opened}"
    assert not (tmp_path / "logs").exists()

    for args in (["trend", "download", "A"],
                 ["trend", "download", "A", "--csv", str(tmp_path / "t.csv")]):
        r = run_fluke(*args)
        assert r.exit_code == 2, r.output
        assert "to open a serial port directly" in r.stderr, r.stderr


def test_a_plain_trend_download_still_opens_the_port_it_is_given(tmp_path, no_meter_opened):
    """The refusal is only for `--log`: Plan 1's plain `trend download`, and its `--csv`, still reach the
    port they are given and open it themselves, as they always did."""
    r = run_fluke("--direct", "--port", "COM6", "trend", "download", "A",
                  "--csv", str(tmp_path / "t.csv"))

    assert r.exit_code != 0                        # it is the refused opener that stopped it
    assert no_meter_opened == ["a meter"]          # the command did ask for the meter, as before


def test_a_trend_log_holds_the_meter_only_while_it_downloads(tmp_path, rig, monkeypatch):
    """Ruling L12 through a real broker: the export shares the meter and holds it for the download alone.
    From the moment its three files begin, another program has the meter - a day of TrendPlot is a long
    write, and a meter held through it is a meter nobody else can use - and the export asks the meter for
    nothing after its own hold ends."""
    add_instrument("fluke123", "COM6")
    rig.port.mode = "trend"                         # the meter is running TrendPlot, as this export needs
    logs = tmp_path / "logs"
    writing = threading.Event()
    go = threading.Event()
    real_reserve = trend_module.reserve_stem

    def watch_the_files(folder, started, name):
        """The CSV is claimed: from here it is file writing, and the meter belongs to everyone else."""
        stem, csv_file = real_reserve(folder, started, name)
        writing.set()
        assert go.wait(20), "the test never let the export finish its files"
        return stem, csv_file

    monkeypatch.setattr(trend_module, "reserve_stem", watch_the_files)
    results: list = []
    thread = threading.Thread(target=lambda: results.append(
        run_fluke("trend", "download", "--log", "AB", "--out", str(logs))),
        daemon=True)                    # a backstop for the interpreter, never a substitute for joining below
    thread.start()
    holder = None
    try:
        assert writing.wait(30), "the export never began writing its files"
        status = rig.meter_status()
        assert status["holder"] is None, f"the export still holds the meter: {status}"
        asked_of_the_meter = len(rig.port.log)
        holder = rig.fluke("other", share=False, wait_s=5)      # a second program takes its turn
        wait_until(lambda: rig.meter_status()["holder"] is not None)
        assert len(rig.port.log) == asked_of_the_meter, "the export asked the meter after its own hold"
    finally:
        go.set()
        thread.join(30)
        if holder is not None:
            with contextlib.suppress(Exception):
                holder.close()

    assert not thread.is_alive(), "the export never finished its files"
    assert results and results[0].exit_code == 0, results[0].output if results else "the export never ran"
    assert len(list(logs.glob("*.csv"))) == 1


def test_cli_trend_csv_single_channel_unchanged(monkeypatch, tmp_path, ports):
    """Plan 1's `trend download A --csv` is untouched: the plain per-channel CSV, byte for byte, and no log."""
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    out = tmp_path / "trend.csv"

    data = run_json("trend", "download", "A", "--csv", str(out))

    assert list(tmp_path.iterdir()) == [out]                      # no log folder, no sidecar
    rows = table(out)
    assert rows[0] == ["time_s", "min [V]", "max [V]"]
    assert len(rows) == 241 and data["pairs"] == 240 and data["nan"] == 58
    assert [float(row[0]) for row in rows[1:4]] == [0.0, 0.5, 1.0]
    assert_closed(ports)

    # the bytes Plan 1 writes for this same simulated record: its `csv` module line endings, its %.9g times
    # and %.6g values, and the pairs it never filled left empty. Pinned as a literal first, so a change to
    # the quoting or the numbers shows up in the test rather than in a parser ...
    assert out.read_bytes().startswith(b"time_s,min [V],max [V]\r\n0,-0.013,-0.012\r\n0.5,-0.012,-0.012\r\n"
                                       b"1,-0.013,-0.012\r\n")
    assert out.read_bytes().endswith(b"118.5,,\r\n119,,\r\n119.5,,\r\n")

    # ... and then compared with what Plan 1's own writer makes of the same record
    plan1 = tmp_path / "plan1.csv"
    with Fluke123.open(None, fake=True, fake_mode="trend") as model:
        _write_trend_csv(model.trend("A"), plan1)
    assert out.read_bytes() == plan1.read_bytes()
