"""`CsvLogWriter`: committed rows across the CSV and the journal, the atomic sidecar, and the naming."""
import builtins
import contextlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from metrideck.datalog import writer as writer_module
from metrideck.datalog import CsvLogWriter, LogDefinition, LogWriteError, ReadingRef
from metrideck.datalog.trend import save_trend_log
from metrideck.desk.library_tab import log_sidecar

from .test_trend import START, FakeMeter, record, stats

STARTED = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
ROW1_TIME = datetime(2026, 11, 29, 9, 0, 5, tzinfo=timezone.utc)
ROW2_TIME = datetime(2026, 11, 29, 9, 0, 10, tzinfo=timezone.utc)

REF_HZ = ReadingRef("hantek", "ch1.freq")
REF_MAIN = ReadingRef("fluke123", "A.main")
REF_MAXTIME = ReadingRef("fluke123", "A.max_time")

ROW1 = {REF_HZ: 1.0, REF_MAIN: 2.0, REF_MAXTIME: 3.0}
ROW2 = {REF_HZ: 9.0, REF_MAIN: 9.0, REF_MAXTIME: 9.0}


def make_definition(name: str = "My Log") -> LogDefinition:
    return LogDefinition(name=name, readings=(REF_HZ, REF_MAIN, REF_MAXTIME), interval_s=1.0)


class FakeSource:
    """The `Source` protocol, without instruments. `asked` counts what the writer was able to ask it."""

    def __init__(self, id: str, model: str, units_map: dict):  # noqa: A002
        self.id, self.model, self._units = id, model, units_map
        self.asked = {"identity": 0, "units": 0}

    def identity(self) -> str:
        self.asked["identity"] += 1
        return f"{self.id} identity"

    def units(self, readings):
        self.asked["units"] += 1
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


def make_units() -> dict:
    """What a caller would have read from those sources: the header's column suffixes."""
    return {"hantek": {"ch1.freq": "Hz"}, "fluke123": {"A.main": None, "A.max_time": "s"}}


class FlakyFile:
    """Wraps one of the writer's open files; every call delegates, except the named one which fails.

    `fail="write"`: the first `fail_after_write` writes go through in full; the failing one writes
    `prefix` bytes to the real file first and only then raises, so there are real partial bytes for
    the writer to roll back. `fail="flush"`: the real `flush` happens, and the failure comes after
    it, with the bytes already landed. `fail="tell"`: asking the file where it is fails, before any
    byte of the row is written. `bytes_written` and `real_flushed` say what really reached the file.
    """

    def __init__(self, real, fail: str, error: OSError | BaseException | None = None,
                 fail_after_write: int = 0, prefix: int = 8):
        self._real, self._fail = real, fail
        self.error = error if error is not None else OSError(28, "No space left on device")
        self._writes_left = fail_after_write
        self._prefix = prefix
        self.bytes_written = 0
        self.real_flushed = False

    def write(self, s):
        if self._fail == "write":
            if self._writes_left <= 0:
                head = s[:self._prefix]           # partial bytes land for real, then the failure
                if head:
                    self.bytes_written += self._real.write(head)
                raise self.error
            self._writes_left -= 1
        n = self._real.write(s)
        self.bytes_written += n
        return n

    def flush(self):
        if self._fail == "flush":
            self._real.flush()                    # the bytes land, and only then the failure
            self.real_flushed = True
            raise self.error
        return self._real.flush()

    def tell(self):
        if self._fail == "tell":
            raise self.error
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
    return cls(tmp_path, make_definition(name), make_sources(), started=STARTED, units=make_units())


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


def test_sidecar_never_bumps_a_stem_while_its_log_is_open(tmp_path):
    """A stem whose CSV and journal are still there is taken with or without a sidecar beside it -
    finishing a log writes that sidecar, so the next log in the same second must not dodge it."""
    w1 = make_writer(tmp_path)
    w1.write_sidecar(force=True)
    w1.close("stopped")
    assert (tmp_path / "2026-11-29_090000_My Log.json").exists()
    w2 = make_writer(tmp_path)
    assert w2.csv_path.name == "2026-11-29_090000_My Log_2.csv"
    w2.close("stopped")


def test_stem_skips_a_sidecar_only_stem(tmp_path):
    """A sidecar on its own - no CSV, no journal - still names a log that exists, so the stem bumps."""
    (tmp_path / "2026-11-29_090000_My Log.json").write_text("{}", encoding="utf-8")
    w = make_writer(tmp_path)
    assert w.csv_path.name == "2026-11-29_090000_My Log_2.csv"
    w.close("stopped")


def test_stem_skips_orphan_journal(tmp_path):
    (tmp_path / "2026-11-29_090000_My Log.events.jsonl").write_text("", encoding="utf-8")
    w = make_writer(tmp_path)
    assert w.csv_path.name == "2026-11-29_090000_My Log_2.csv"
    w.close("stopped")


def test_failed_startup_keeps_a_journal_another_process_made(tmp_path, monkeypatch):
    """A journal that lands between the stem check and the exclusive open belongs to someone else.
    Startup fails, that journal stays exactly as it was, and only this writer's own CSV - the file its
    own exclusive create did make - is removed."""
    journal = tmp_path / "2026-11-29_090000_My Log.events.jsonl"
    foreign = '{"kind": "waveform", "row": 3}\n'

    def racing_open(path, *args, **kwargs):
        if str(path).endswith(".events.jsonl") and not journal.exists():
            journal.write_text(foreign, encoding="utf-8")      # another process wins the race
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(writer_module, "open", racing_open, raising=False)
    with pytest.raises(LogWriteError):
        make_writer(tmp_path)

    assert journal.read_text(encoding="utf-8") == foreign       # foreign, still there, untouched
    assert not (tmp_path / "2026-11-29_090000_My Log.csv").exists()     # its own empty CSV is gone
    assert not (tmp_path / "2026-11-29_090000_My Log.json").exists()    # it never wrote a sidecar


def test_failed_startup_removes_the_files_it_did_create(tmp_path, monkeypatch):
    """The other half: when both files are this writer's own and the header cannot be written, the
    half-made log is thrown away - CSV and journal both."""
    def refuse(file, line):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(writer_module, "_write_line", refuse)
    with pytest.raises(LogWriteError):
        make_writer(tmp_path)
    assert not (tmp_path / "2026-11-29_090000_My Log.csv").exists()
    assert not (tmp_path / "2026-11-29_090000_My Log.events.jsonl").exists()


# ---- where the log goes, and what it calls that folder -----------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="a drive-relative path is a Windows spelling")
def test_a_folder_spelled_against_another_drive_is_resolved_where_that_drive_is(tmp_path, monkeypatch):
    """`--out D:run-output` is Windows for "run-output in the current folder of drive D": a drive letter with
    no root is not absolute, and it is not relative to the directory this process happens to be standing in
    either. Joining it onto that directory leaves the name exactly as it was, so the log's own files - and the
    path saved beside the waveforms it wrote - carry something that names a folder only to a program already
    on drive D. The folder is spelled out in full when the log is opened, the one moment that knows.

    Drive Z: stands in for another drive: no test may write to a drive of this machine that is not its own,
    and what is being checked here is the name, which resolves whether or not the drive is there. Nothing is
    created there either way: the first filesystem step is stubbed to record the folder it was given and
    refuse, so a machine that does have a Z: is not written to."""
    monkeypatch.chdir(tmp_path)
    asked: list[Path] = []

    def record_and_refuse(folder, started, name):
        asked.append(Path(folder))
        raise OSError(2, "stubbed: nothing is created on another drive")

    monkeypatch.setattr(writer_module, "reserve_stem", record_and_refuse)
    with pytest.raises(LogWriteError):
        make_writer("Z:run-output")

    assert len(asked) == 1, asked
    folder = asked[0]
    assert folder.is_absolute(), f"the writer never resolved the folder: {folder}"
    assert folder.drive.upper() == "Z:" and folder.name == "run-output", folder


def test_a_relative_folder_is_resolved_to_the_directory_it_was_asked_in(tmp_path, monkeypatch):
    """The ordinary spelling of the same thing: `--out run-output` is a folder under wherever the command was
    run from, and the writer's paths have to say so, because whatever reads them later - the Library, a
    person with a different working directory - is standing somewhere else."""
    monkeypatch.chdir(tmp_path)
    writer = make_writer("run-output")
    try:
        assert writer.csv_path == tmp_path / "run-output" / writer.csv_path.name, writer.csv_path
        assert writer.csv_path.is_absolute() and writer.csv_path.exists()
    finally:
        writer.close("stopped")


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
        assert meta["instruments"]["fluke123"]["identity"] == ""     # nothing is asked of a source
        w.set_identity("fluke123", "Fluke 123, sn 1234567")
        fluke = sidecar(w)["instruments"]["fluke123"]
        assert fluke["model"] == "fluke123" and fluke["identity"] == "Fluke 123, sn 1234567"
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
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()

        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "boom"})
        w.stage("delay", {"row": 1, "late_s": 0.4})
        flaky = FlakyFile(getattr(w, f"_{which}"), how)
        monkeypatch.setattr(w, f"_{which}", flaky)
        with pytest.raises(LogWriteError):
            w.commit_row(ROW2_TIME, 10.0, ROW2)

        # the failing call put bytes on disk for real first: this proves the rollback has something
        # to cut, rather than a stub that refused before writing anything
        assert flaky.bytes_written > 0
        if how == "flush":
            assert flaky.real_flushed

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


def test_files_are_unbuffered_binary_so_truncate_is_exact(tmp_path):
    """Both streams are raw binary with no buffering layer. A buffered text stream keeps a row's bytes
    in its buffer when a flush fails, and the rollback's `truncate` then has to flush those same bytes
    itself - and can fail again, silently leaving the uncommitted tail behind."""
    w = make_writer(tmp_path)
    try:
        for stream in (w._csv, w._journal):
            assert isinstance(stream, io.FileIO), stream       # no TextIOWrapper, no BufferedWriter
        assert w.csv_path.read_bytes().startswith(b"time,elapsed_s")     # the header is bytes on disk
        offset = w._journal.tell()
        w._journal.write(b"an event line\n")
        assert w.journal_path.read_bytes().endswith(b"an event line\n")  # it landed without a flush
        w._journal.truncate(offset)
        w._journal.seek(offset)
        assert w.journal_path.read_bytes() == b""                        # and truncating undid it
    finally:
        w.close("stopped")


def test_real_write_failure_rolls_back_row(tmp_path, monkeypatch):
    """The CSV's own descriptor is closed under the writer at the moment it is asked to write, so the
    real `write` call fails inside the operating system. The row's journal bytes are cut back, and the
    writer says out loud that it could not cut the CSV back instead of hiding it."""
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "boom"})
        w.stage("delay", {"row": 1, "late_s": 0.3})

        class PullThePlug(FlakyFile):
            """Closes the real descriptor as the write is asked for: the write, and the rollback that
            follows it, both fail in the OS rather than in a stub."""

            def write(self, s):
                os.close(self._real.fileno())
                return self._real.write(s)

        monkeypatch.setattr(w, "_csv", PullThePlug(w._csv, "write"))
        with pytest.raises(LogWriteError) as caught:
            w.commit_row(ROW2_TIME, 10.0, ROW2)
        assert "roll back" in str(caught.value)    # the CSV could not be restored: reported
        assert w.journal_path.read_bytes() == good_journal
        assert w.csv_path.read_bytes() == good_csv
    finally:
        w.close("stopped")


def test_journal_failure_rolls_back_row(tmp_path, monkeypatch):
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        before = sidecar(w)

        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "one"})
        w.stage("error", {"row": 1, "reading": "fluke123.A.main", "reason": "two"})
        # the journal write fails after the first of the two staged events landed in full, and the
        # second one has written a few bytes before it fails
        flaky = FlakyFile(w._journal, "write", fail_after_write=1)
        monkeypatch.setattr(w, "_journal", flaky)
        with pytest.raises(LogWriteError):
            w.commit_row(ROW2_TIME, 10.0, ROW2)

        assert flaky.bytes_written > 0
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
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()

    w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "two"})
    if not after_publish:
        # the interrupt lands after the CSV flush and before the state is published
        monkeypatch.setattr(w, "_csv", FlakyFile(w._csv, "flush", error=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        w.commit_row(ROW2_TIME, 10.0, ROW2)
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
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        w.stage("delay", {"row": 1, "late_s": 0.2})
        monkeypatch.setattr(w, "_journal", FlakyFile(w._journal, "write", error=KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            w.commit_row(ROW2_TIME, 10.0, ROW2)
        assert w.csv_path.read_bytes() == good_csv
        assert w.journal_path.read_bytes() == good_journal
    finally:
        w.close("interrupted")
    assert json.loads(w.sidecar_path.read_text(encoding="utf-8"))["rows"] == 1


def test_failure_before_any_byte_written_still_clears_staged_events(tmp_path, monkeypatch):
    """The row fails while getting ready - here, asking the journal where it is, before a byte of the
    row has been written. The staged events are dropped all the same, so the next row cannot inherit
    them, and the sidecar still describes only the committed row."""
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv, good_journal = w.csv_path.read_bytes(), w.journal_path.read_bytes()
        before = sidecar(w)

        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "boom"})
        real_journal = w._journal
        monkeypatch.setattr(w, "_journal", FlakyFile(real_journal, "tell"))
        with pytest.raises(LogWriteError):
            w.commit_row(ROW2_TIME, 10.0, ROW2)

        assert w._state.staged == ()
        assert w.csv_path.read_bytes() == good_csv
        assert w.journal_path.read_bytes() == good_journal
        after = sidecar(w)
        assert after["counts"] == before["counts"]
        assert after["recent"] == before["recent"]

        w._journal = real_journal                  # the fault is over: the log carries on
        w.commit_row(ROW2_TIME, 10.0, ROW2)        # and the next row is clean: no leftover event
        assert len(csv_lines(w)) == 3
        assert journal_lines(w) == []              # the dropped event never reached the disk either
        assert sidecar(w)["counts"] == {"errors": 0, "settings_changes": 0, "delays": 0, "waveforms": 0}
    finally:
        w.close("stopped")


def test_failed_rollback_is_reported_and_stops_the_writer(tmp_path, monkeypatch):
    """A rollback that cannot cut the journal back is reported, not swallowed, and the writer will not
    write another row or note into a log it knows is inconsistent."""
    w = make_writer(tmp_path)
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        good_csv = w.csv_path.read_bytes()

        class NoTruncate(FlakyFile):
            def truncate(self, size=None):
                raise OSError(5, "Access is denied")

        monkeypatch.setattr(w, "_journal", NoTruncate(w._journal, "write"))
        w.stage("error", {"row": 1, "reading": "hantek.ch1.freq", "reason": "boom"})
        with pytest.raises(LogWriteError) as caught:
            w.commit_row(ROW2_TIME, 10.0, ROW2)
        assert "roll back" in str(caught.value)
        assert "journal" in str(caught.value)

        for attempt in (lambda: w.commit_row(ROW2_TIME, 10.0, ROW2),
                        lambda: w.note("error", {"row": 1, "reason": "again"}),
                        lambda: w.stage("error", {"row": 1, "reason": "again"})):
            with pytest.raises(LogWriteError, match="not written to again"):
                attempt()
        assert w.csv_path.read_bytes() == good_csv     # nothing more reached the CSV
    finally:
        w.close("stopped")


# ---- events that belong to no row ---------------------------------------------------------------------------

def test_note_keeps_staged_row_events(tmp_path):
    """A standalone note must not swallow what is staged for the row being built: the note and the
    staged event each reach the journal, the counts and `recent` exactly once."""
    w = make_writer(tmp_path)
    try:
        row_event = {"row": 0, "reading": "hantek.ch1.freq", "reason": "held"}
        w.stage("error", row_event)
        w.note("waveform", {"row": 0, "instrument": "hantek", "npz": "x.npz"})
        assert w._state.staged == (("error", row_event),)   # still pending for the row

        assert w.commit_row(ROW1_TIME, 5.0, ROW1) == 1
        assert [e["kind"] for e in journal_lines(w)] == ["waveform", "error"]
        meta = sidecar(w)
        assert meta["rows"] == 1
        assert meta["counts"] == {"errors": 1, "settings_changes": 0, "delays": 0, "waveforms": 1}
        assert meta["recent"]["error"] == [row_event]
        assert meta["recent"]["waveform"] == [{"row": 0, "instrument": "hantek", "npz": "x.npz"}]
    finally:
        w.close("stopped")


# ---- what the runner gives the writer (rulings L5 and L6) ---------------------------------------------------

def test_the_writer_never_asks_a_source_anything(tmp_path):
    """Ruling L5: the writer's only source of an instrument's words is what it is told - `set_identity`
    for the identity, `units=` for the header. It calls nothing on a source itself, and a source that is
    asked by someone else is counted, so a restored lazy lookup could not hide behind a throwing stub."""
    sources = make_sources()
    w = CsvLogWriter(tmp_path, make_definition(), sources, started=STARTED, units=make_units())
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        assert sidecar(w)["instruments"]["fluke123"]["identity"] == ""    # blank until someone says
        w.set_identity("hantek", "Hantek DSO2D15 CN000123 (firmware 2.3.1)")
        meta = sidecar(w)
        assert meta["instruments"]["hantek"]["identity"] == "Hantek DSO2D15 CN000123 (firmware 2.3.1)"
        assert meta["instruments"]["fluke123"]["identity"] == ""
        w.set_snapshot("hantek", {"CH1 scale": "10"})
        w.write_sidecar(force=True)
    finally:
        w.close("stopped")

    asked = {source.id: source.asked for source in sources.values()}
    assert asked == {"hantek": {"identity": 0, "units": 0},
                     "fluke123": {"identity": 0, "units": 0}}, asked


def test_the_header_comes_from_the_units_it_is_given(tmp_path):
    """The column suffixes are prepared metadata, not a question: whatever a source would answer, the
    header says what the caller passed in."""
    sources = make_sources()
    w = CsvLogWriter(tmp_path, make_definition(), sources, started=STARTED,
                     units={"hantek": {"ch1.freq": "kHz"}, "fluke123": {"A.max_time": "s"}})
    try:
        assert csv_lines(w)[0] == ("time,elapsed_s,hantek.ch1.freq [kHz],fluke123.A.main,"
                                   "fluke123.A.max_time [s]")
    finally:
        w.close("stopped")
    assert [source.asked["units"] for source in sources.values()] == [0, 0]


def test_the_sidecar_throttle_follows_the_clock_it_is_given(tmp_path):
    """Ruling L6: the once-a-second rule is in the clock the writer was given, not the wall clock, so a
    caller with its own clock (a test, or a run that outpaces the wall clock) sees the rule it expects."""
    now = [0.0]
    w = CsvLogWriter(tmp_path, make_definition(), make_sources(), started=STARTED, clock=lambda: now[0])
    def described() -> int:
        return json.loads(w.sidecar_path.read_text(encoding="utf-8"))["rows"]
    try:
        w.commit_row(ROW1_TIME, 5.0, ROW1)
        w.write_sidecar()                                  # at 0.0 s: written
        assert described() == 1
        w.commit_row(ROW2_TIME, 10.0, ROW2)
        now[0] = 0.5
        w.write_sidecar()                                  # half a second on: too soon
        assert described() == 1
        now[0] = 1.0
        w.write_sidecar()                                  # a second on: written
        assert described() == 2
    finally:
        w.close("stopped")


# ---- a reader of the sidecar colliding with the writer (I3) -------------------------------------------

def test_a_sidecar_replaced_while_a_reader_holds_it_is_written_anyway(tmp_path, monkeypatch):
    """A Library listing reads a sidecar while a live log rewrites it, and on Windows that read denies the
    replacement for as long as it lasts: `[WinError 5] Access is denied`. A few milliseconds of bad timing
    is not a broken log, so the writer waits for the read to finish and tries again."""
    attempts: list[str] = []
    real_replace = os.replace

    def refused_while_held(src, dst):
        attempts.append(str(dst))
        if len(attempts) < 3:
            error = PermissionError(5, "Access is denied", str(dst))
            error.winerror = 5                        # as Windows reports the file being read
            raise error
        return real_replace(src, dst)

    monkeypatch.setattr(writer_module.os, "replace", refused_while_held)
    path = tmp_path / "2026-11-29_090000_log.json"
    writer_module.write_json_atomic(path, {"rows": 1})

    assert json.loads(path.read_text(encoding="utf-8"))["rows"] == 1
    assert len(attempts) == 3                        # refused twice, written on the third: the log lived
    assert not list(tmp_path.glob("*.tmp"))          # and nothing of the attempts is left behind


@pytest.mark.skipif(os.name != "nt", reason="refusing to replace an open file is Windows' own rule")
def test_a_refusal_that_outlasts_the_tries_is_still_the_writer_failure_it_was(tmp_path, monkeypatch):
    """The retry is bounded, and a refusal that does not go away is the write error it always was: the run
    ends, and the last sidecar that was written is what readers see."""
    attempts = 0
    real_replace = os.replace

    def counting(src, dst):
        nonlocal attempts
        attempts += 1
        return real_replace(src, dst)

    monkeypatch.setattr(writer_module.os, "replace", counting)
    path = tmp_path / "2026-11-29_090000_log.json"
    writer_module.write_json_atomic(path, {"rows": 1})
    attempts = 0

    with path.open("rb"):                        # an ordinary read handle: the refusal, for real
        with pytest.raises(PermissionError) as caught:
            writer_module.write_json_atomic(path, {"rows": 2})

    assert caught.value.winerror in (5, 32), caught.value
    assert 1 < attempts <= 10, f"the writer tried {attempts} times before giving up"
    assert json.loads(path.read_text(encoding="utf-8"))["rows"] == 1     # the sidecar it could not replace
    assert not list(tmp_path.glob("*.tmp"))


# ---- a failed final sidecar -------------------------------------------------------------------------------

def test_final_sidecar_failure_keeps_previous(tmp_path, monkeypatch):
    w = make_writer(tmp_path)
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    w.write_sidecar()
    good = w.sidecar_path.read_bytes()
    w.commit_row(ROW2_TIME, 10.0, ROW2)

    original = RuntimeError("the disk went away")

    def refuse(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(RuntimeError) as caught:
        w.close("write error: disk full", original)
    assert caught.value is original
    assert w.sidecar_path.read_bytes() == good          # the previous sidecar is intact


# ---- an interrupt on either side of the final replacement ----------------------------------------------------

def test_an_interrupt_before_the_final_replacement_says_the_ending_was_not_published(tmp_path, monkeypatch):
    """Ctrl-C while the final sidecar is still being made: what stays on disk is the last good one, which
    says nothing about how the run ended, and the writer must not claim an ending its own files cannot be
    checked against. It can still say what the run ended as - `ending` - because that is the one thing this
    test, and the log line beside it, need."""
    real_atomic = writer_module.write_json_atomic

    def interrupted_before(path, obj):
        """Only the write that carries an ending is interrupted: the periodic ones really happen."""
        if isinstance(obj, dict) and obj.get("stop_reason") is not None:
            raise KeyboardInterrupt("ctrl-c before the replacement")
        real_atomic(path, obj)

    monkeypatch.setattr(writer_module, "write_json_atomic", interrupted_before)
    w = make_writer(tmp_path)
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    w.write_sidecar(force=True)                     # the last good sidecar: rows, and no ending

    with pytest.raises(KeyboardInterrupt):
        w.close("rows")

    on_disk = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert on_disk["stop_reason"] is None and on_disk["rows"] == 1
    assert w.stop_reason is None, "the writer claimed an ending that never reached the disk"
    assert w.ending == "rows"


def test_an_interrupt_after_the_final_replacement_counts_the_ending_as_published(tmp_path, monkeypatch):
    """Ctrl-C the moment after the replacement: the new sidecar - ending and all - is the file on disk, and a
    write that was interrupted after it landed still published what it carried. The writer read its own
    `stop_reason` as nothing in that case, so the window reported a log whose sidecar had just said `rows`,
    and said out loud that the sidecar never got the ending it really did get."""
    real_atomic = writer_module.write_json_atomic

    def interrupted_after(path, obj):
        real_atomic(path, obj)                      # this write, replacement included, really happened
        if isinstance(obj, dict) and obj.get("stop_reason") is not None:
            raise KeyboardInterrupt("ctrl-c after the replacement")

    monkeypatch.setattr(writer_module, "write_json_atomic", interrupted_after)
    w = make_writer(tmp_path)
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    w.write_sidecar(force=True)

    with pytest.raises(KeyboardInterrupt):          # the interruption itself still travels
        w.close("rows")

    on_disk = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert on_disk["stop_reason"] == "rows", "the replacement did not land, and this test lost its meaning"
    assert w.stop_reason == "rows", "the ending was published, and the writer said it was not"
    assert w.ending == "rows"


def test_an_interrupt_at_the_line_that_records_the_ending_still_counts_it_as_published(tmp_path, monkeypatch):
    """The write returned - the new sidecar, ending and all, is on disk - and the signal lands on the very
    next step, the one that records `stop_reason`. That step was outside the region that asks the sidecar
    what it published, so the writer said nothing was published while its own sidecar said `rows`. The trap
    below raises on the first attempt to record an ending, which is exactly that step."""
    tripped: list[str] = []

    class Trap:
        def __get__(self, obj, owner):
            return self if obj is None else obj.__dict__.get("_trapped_stop_reason")

        def __set__(self, obj, value):
            if value is not None and not tripped:
                tripped.append(value)
                raise KeyboardInterrupt("ctrl-c recording the ending")
            obj.__dict__["_trapped_stop_reason"] = value

    monkeypatch.setattr(writer_module.CsvLogWriter, "stop_reason", Trap(), raising=False)
    w = make_writer(tmp_path)
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    w.write_sidecar(force=True)

    with pytest.raises(KeyboardInterrupt):
        w.close("rows")

    assert tripped == ["rows"], "the trap never fired, and this test lost its meaning"
    on_disk = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert on_disk["stop_reason"] == "rows"
    assert w.stop_reason == "rows", "the ending was published, and the writer said it was not"


# ---- one sidecar shape for every log in the folder ---------------------------------------------------------

ENVELOPE = ("format", "name", "definition", "instruments", "started", "stopped", "stop_reason", "rows",
            "counts", "recent", "journal")


def test_a_live_log_and_a_trendplot_log_have_the_same_sidecar_shape(tmp_path):
    """The Library reads every sidecar in the log folder the same way, so the two writers that fill that
    folder have to agree on what a log says about itself: the same envelope, the same instrument entries,
    counts only of the kinds that are counted, and a `recent` tail of the same events the journal holds. One
    sidecar of each is written here by the writer that makes it, and both are read back by the desk's own
    reader."""
    live_folder = tmp_path / "live"
    live_folder.mkdir()
    w = make_writer(live_folder)
    w.set_identity("fluke123", "FLUKE 123;V02.04")
    w.set_snapshot("fluke123", {"setting": "one"})
    w.stage("error", {"row": 0, "reading": "fluke123.A.main", "reason": "no reading"})
    w.commit_row(ROW1_TIME, 5.0, ROW1)
    w.note("waveform", {"row": 0, "path": "x.npz"})
    w.close("stopped")
    live = json.loads(w.sidecar_path.read_text(encoding="utf-8"))

    trend_folder = tmp_path / "trend"
    trend_folder.mkdir()
    meter = FakeMeter({"A": record("A", minimum=[1.0], maximum=[2.0])}, stats(), START)
    trend_csv = save_trend_log(meter, "A", trend_folder, pc_now=lambda: START)
    trend = json.loads(trend_csv.with_suffix(".json").read_text(encoding="utf-8"))

    counts_of_every_kind = {key: 0 for key in writer_module.COUNT_KEYS.values()}
    for meta in (live, trend):
        for key in ENVELOPE:
            assert key in meta, f"{key} is not in every log's sidecar: {sorted(meta)}"
        assert meta["format"] == 1
        for key in ("name", "started", "stopped", "stop_reason", "journal"):
            assert isinstance(meta[key], str), key
        assert type(meta["rows"]) is int
        assert meta["definition"] is None or isinstance(meta["definition"], dict)
        for key in ("instruments", "counts", "recent"):
            assert isinstance(meta[key], dict), key
        assert set(meta["counts"]) <= set(writer_module.COUNT_KEYS.values()), meta["counts"]
        assert all(isinstance(events, list) for events in meta["recent"].values())
        for entry in meta["instruments"].values():
            assert set(entry) == {"model", "identity", "settings_at_start"}, entry

    # the two differ only in what they have to say, never in how they say it
    assert live["counts"] == {**counts_of_every_kind, "errors": 1, "waveforms": 1}
    assert [event["reading"] for event in live["recent"]["error"]] == ["fluke123.A.main"]
    assert live["definition"]["readings"] == ["hantek:ch1.freq", "fluke123:A.main", "fluke123:A.max_time"]
    assert trend["definition"] is None                 # a download asks for no readings list
    assert trend["counts"] == counts_of_every_kind
    assert trend["recent"] == {}
    assert log_sidecar(w.sidecar_path) and log_sidecar(trend_csv.with_suffix(".json"))
