"""`CsvLogWriter`: committed rows across the CSV and the journal, the atomic sidecar, and the naming."""
import contextlib
import json
import os
from datetime import datetime, timezone

import pytest

from freescope.datalog import CsvLogWriter, LogDefinition, LogWriteError, ReadingRef

STARTED = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
ROW1_TIME = datetime(2026, 11, 29, 9, 0, 5, tzinfo=timezone.utc)
ROW2_TIME = datetime(2026, 11, 29, 9, 0, 10, tzinfo=timezone.utc)

REF_HZ = ReadingRef("hantek", "ch1.freq")
REF_MAIN = ReadingRef("fluke123", "A.main")
REF_MAXTIME = ReadingRef("fluke123", "A.max_time")


def make_definition(name: str = "My Log") -> LogDefinition:
    return LogDefinition(name=name, readings=(REF_HZ, REF_MAIN, REF_MAXTIME), interval_s=1.0)


class FakeSource:
    """The `Source` protocol, without instruments."""

    def __init__(self, id: str, model: str, units_map: dict):  # noqa: A002
        self.id, self.model, self._units = id, model, units_map

    def identity(self) -> str:
        return f"{self.id} identity"

    def units(self, readings):
        return {r: self._units.get(r) for r in readings}

    def hold(self, wait_s):
        return contextlib.nullcontext()

    def read(self, readings):
        return {r: (1.0, None) for r in readings}

    def snapshot(self):
        return {"setting": "one"}

    def capture(self):
        raise AssertionError("this test does not capture")


def make_sources() -> dict:
    return {"hantek": FakeSource("hantek", "dso2d15", {"ch1.freq": "Hz"}),
            "fluke123": FakeSource("fluke123", "fluke123", {"A.max_time": "s"})}


class FlakyFile:
    """Wraps one of the writer's open files; every call delegates, except the named one which fails.
    `fail_after_write=n` lets the first n writes through and fails the (n+1)-th."""

    def __init__(self, real, fail: str, error: OSError | BaseException | None = None,
                 fail_after_write: int = 0):
        self._real, self._fail = real, fail
        self.error = error if error is not None else OSError(28, "No space left on device")
        self._writes_left = fail_after_write

    def write(self, s):
        if self._fail == "write":
            if self._writes_left <= 0:
                raise self.error
            self._writes_left -= 1
        return self._real.write(s)

    def flush(self):
        if self._fail == "flush":
            self._real.flush()      # the bytes land, and only then the failure: the writer must roll back
            raise self.error
        return self._real.flush()

    def tell(self):
        return self._real.tell()

    def truncate(self, size=None):
        return self._real.truncate(size)

    def seek(self, *args):
        return self._real.seek(*args)

    def close(self):
        self._real.close()


class InterruptAfterPublish(CsvLogWriter):
    """Raises `KeyboardInterrupt` the moment after the publishing assignment of the second row's commit:
    the setter fires exactly when a new state publishes rows 2 from rows 1 with no staged events, which
    only that assignment does (the first commit and every `stage`/`note`/`set_snapshot` pass through)."""

    @property
    def _state(self):
        return self.__dict__["_state"]

    @_state.setter
    def _state(self, value):
        old = self.__dict__.get("_state")
        self.__dict__["_state"] = value
        if old is not None and (old.rows, value.rows, value.staged) == (1, 2, ()):
            raise KeyboardInterrupt


def make_writer(tmp_path, cls: type = CsvLogWriter, name: str = "My Log") -> CsvLogWriter:
    return cls(tmp_path, make_definition(name), make_sources(), started=STARTED)


def csv_lines(writer) -> list[str]:
    return writer.csv_path.read_text(encoding="utf-8").splitlines()


def journal_lines(writer) -> list[dict]:
    return [json.loads(line) for line in writer.journal_path.read_text(encoding="utf-8").splitlines()]


def sidecar(writer) -> dict:
    writer.write_sidecar(force=True)
    return json.loads(writer.sidecar_path.read_text(encoding="utf-8"))


# ---- naming -----------------------------------------------------------------------------------------------

def test_stem_reserved_exclusively(tmp_path):
    w1 = make_writer(tmp_path)
    w2 = make_writer(tmp_path)
    assert w1.csv_path.name == "2026-11-29_090000_My Log.csv"
    assert w2.csv_path.name == "2026-11-29_090000_My Log_2.csv"
    w1.close("stopped")
    w2.close("stopped")
    # an existing sibling sidecar, with no CSV of its own, also bumps the suffix
    (tmp_path / "2026-11-29_090000_My Log.json").write_text("{}", encoding="utf-8")
    w3 = make_writer(tmp_path)
    assert w3.csv_path.name == "2026-11-29_090000_My Log_3.csv"
    w3.close("stopped")


def test_stem_skips_orphan_journal(tmp_path):
    (tmp_path / "2026-11-29_090000_My Log.events.jsonl").write_text("", encoding="utf-8")
    w = make_writer(tmp_path)
    assert w.csv_path.name == "2026-11-29_090000_My Log_2.csv"
    w.close("stopped")


# ---- header, rows and the sidecar -------------------------------------------------------------------------

def test_header_units(tmp_path):
    w = make_writer(tmp_path)
    try:
        assert csv_lines(w)[0] == ("time,elapsed_s,hantek.ch1.freq [Hz],fluke123.A.main,"
                                   "fluke123.A.max_time [s]")
    finally:
        w.close("stopped")


def test_rows_visible_while_open(tmp_path):
    w = make_writer(tmp_path)
    try:
        w.stage("error", {"row": 0, "reading": "fluke123.A.max_time", "reason": "none"})
        assert w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1000.0, REF_MAIN: 0.361, REF_MAXTIME: None}) == 1
        assert w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 999.0, REF_MAIN: 0.362, REF_MAXTIME: 1.5}) == 2
        lines = csv_lines(w)                       # readable and complete while the log is still open
        assert len(lines) == 3
        assert lines[1].startswith("2026-11-29T09:00:05.000+00:00,5.0,1000.0,0.361,")
        assert lines[2].endswith(",10.0,999.0,0.362,1.5")
        assert [e["kind"] for e in journal_lines(w)] == ["error"]
        meta = sidecar(w)
        assert meta["format"] == 1 and meta["name"] == "My Log"
        assert meta["rows"] == 2
        assert meta["counts"] == {"errors": 1, "settings_changes": 0, "delays": 0, "waveforms": 0}
        assert meta["recent"]["error"] == [{"row": 0, "reading": "fluke123.A.max_time", "reason": "none"}]
        assert meta["journal"] == "2026-11-29_090000_My Log.events.jsonl"
        assert meta["definition"]["readings"] == ["hantek:ch1.freq", "fluke123:A.main",
                                                  "fluke123:A.max_time"]
        assert set(meta["instruments"]) == {"hantek", "fluke123"}
        fluke = meta["instruments"]["fluke123"]
        assert fluke["model"] == "fluke123" and fluke["identity"] == "fluke123 identity"
        w.set_snapshot("hantek", {"CH1 scale": "10"})
        assert sidecar(w)["instruments"]["hantek"]["settings_at_start"] == {"CH1 scale": "10"}
        assert w.note("waveform", {"row": 1, "instrument": "hantek", "npz": "x.npz"}) is None
        assert sidecar(w)["counts"]["waveforms"] == 1
    finally:
        w.close("duration")
    final = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert final["stop_reason"] == "duration" and final["stopped"] is not None
    assert final["rows"] == 2


# ---- rollback of a failed or interrupted row --------------------------------------------------------------

@pytest.mark.parametrize("which,how", [("csv", "write"), ("csv", "flush"),
                                       ("journal", "write"), ("journal", "flush")])
def test_partial_row_rolled_back(tmp_path, monkeypatch, which, how):
    w = make_writer(tmp_path)
    try:
        w.stage("error", {"row": 0, "reading": "hantek.ch1.freq", "reason": "held"})
        w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0})
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()

        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "boom"})
        w.stage("delay", {"row": 1, "late_s": 0.4})
        monkeypatch.setattr(w, f"_{which}", FlakyFile(getattr(w, f"_{which}"), how))
        with pytest.raises(LogWriteError):
            w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0})

        # both files end at the last committed row; the row's events are in neither file nor counts
        assert w.csv_path.read_bytes() == good_csv
        assert w.journal_path.read_bytes() == good_journal
        meta = sidecar(w)
        assert meta["rows"] == 1
        assert meta["counts"] == {"errors": 1, "settings_changes": 0, "delays": 0, "waveforms": 0}
        assert "delay" not in meta["recent"]
        assert len(meta["recent"]["error"]) == 1
    finally:
        w.close("stopped")


def test_journal_failure_rolls_back_row(tmp_path, monkeypatch):
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0})
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        before = sidecar(w)

        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "one"})
        w.stage("error", {"row": 1, "reading": "fluke123.A.main", "reason": "two"})
        # the journal write fails after the first of the two staged events landed
        monkeypatch.setattr(w, "_journal", FlakyFile(w._journal, "write", fail_after_write=1))
        with pytest.raises(LogWriteError):
            w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0})

        assert w.journal_path.read_bytes() == good_journal   # the first event's bytes are gone too
        assert w.csv_path.read_bytes() == good_csv           # and so is the CSV row
        after = sidecar(w)
        assert after["counts"] == before["counts"]
        assert after["recent"] == before["recent"]
    finally:
        w.close("stopped")


@pytest.mark.parametrize("after_publish", [False, True])
def test_interrupt_before_publish_rolls_back_row(tmp_path, monkeypatch, after_publish):
    cls = InterruptAfterPublish if after_publish else CsvLogWriter
    w = make_writer(tmp_path, cls=cls)
    w.stage("error", {"row": 0, "reading": "hantek.ch1.freq", "reason": "one"})
    w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0})
    good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()

    w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "two"})
    if not after_publish:
        # the interrupt lands after the CSV flush and before the state is published
        monkeypatch.setattr(w, "_csv", FlakyFile(w._csv, "flush", error=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0})
    w.close("interrupted")

    meta = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    if after_publish:      # the interrupt came after the commit point: the row stays everywhere
        assert meta["rows"] == 2
        assert len(csv_lines(w)) == 3
        assert len(journal_lines(w)) == 2
    else:                  # rolled back: both files end at the last committed row
        assert meta["rows"] == 1
        assert w.csv_path.read_bytes() == good_csv
        assert w.journal_path.read_bytes() == good_journal
        assert meta["counts"] == {"errors": 1, "settings_changes": 0, "delays": 0, "waveforms": 0}
        assert meta["recent"]["error"] == [{"row": 0, "reading": "hantek.ch1.freq", "reason": "one"}]


def test_interrupt_during_commit_rolled_back(tmp_path, monkeypatch):
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0})
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        w.stage("delay", {"row": 1, "late_s": 0.2})
        monkeypatch.setattr(w, "_journal", FlakyFile(w._journal, "write", error=KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0})
        assert w.csv_path.read_bytes() == good_csv
        assert w.journal_path.read_bytes() == good_journal
    finally:
        w.close("interrupted")
    assert json.loads(w.sidecar_path.read_text(encoding="utf-8"))["rows"] == 1


# ---- a failed final sidecar -------------------------------------------------------------------------------

def test_final_sidecar_failure_keeps_previous(tmp_path, monkeypatch):
    w = make_writer(tmp_path)
    w.commit_row(ROW1_TIME, 5.0, {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0})
    w.write_sidecar()
    good = w.sidecar_path.read_bytes()
    w.commit_row(ROW2_TIME, 10.0, {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0})

    original = RuntimeError("the disk went away")

    def refuse(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(RuntimeError) as caught:
        w.close("write error: disk full", original)
    assert caught.value is original
    assert w.sidecar_path.read_bytes() == good          # the previous sidecar is intact
