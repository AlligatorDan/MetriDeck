"""`freescope-cli fluke ...`, run with CliRunner against the simulated meter. The meter behind each run
is the real `Fluke123` on a real `SerialLink`; only the serial port is simulated. Time is simulated too."""
import csv
import json
import math
import os
import time
from importlib.resources import files
from pathlib import Path

import numpy as np
import pytest
from click.testing import CliRunner

from freescope import cli_fluke
from freescope.cli import main
from freescope.errors import Preempted
from freescope.instruments.fluke import Fluke123, sim123
from freescope.instruments.fluke.codec import edit_setup
from freescope.waveform import Capture


class SimClock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    sim = SimClock()
    monkeypatch.setattr(time, "sleep", sim.sleep)
    monkeypatch.setattr(time, "monotonic", sim.monotonic)
    return sim


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    """No bench settings leak in: every test says what it wants."""
    monkeypatch.delenv("FREESCOPE_FLUKE_PORT", raising=False)
    monkeypatch.delenv("FREESCOPE_FLUKE_FAKE_MODE", raising=False)


@pytest.fixture
def ports(monkeypatch):
    """Every simulated meter port the CLI opens, in order, to see what the meter received."""
    made = []

    class RecordedPort(sim123.FakeFluke123Port):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(sim123, "FakeFluke123Port", RecordedPort)
    return made


@pytest.fixture
def faulty(monkeypatch):
    """Set a fault on the simulated port before the CLI uses it: faulty(interrupt_after="IS")."""
    wanted = {}

    def set_faults(**faults):
        wanted.update(faults)

    original = sim123.FakeFluke123Port.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        for name, value in wanted.items():
            setattr(self, name, value)

    monkeypatch.setattr(sim123.FakeFluke123Port, "__init__", init)
    return set_faults


def run(*args):
    return CliRunner().invoke(main, ["fluke", "--fake", *args])


def run_json(*args):
    result = CliRunner().invoke(main, ["--json", "fluke", "--fake", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def sent(ports):
    return [line for port in ports for line in port.log]


def assert_closed(ports):
    """The meter is back at 1200 baud, idle, and the port is closed."""
    assert ports, "no port was opened"
    for port in ports:
        assert port.meter_baud == 1200
        assert not port.busy
        assert not port.is_open


def rows(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


# ---- connection options -------------------------------------------------------------------------------

def test_fluke_id_json(ports):
    data = run_json("id")
    assert data["firmware"] == "V02.04"
    assert data["identity"].startswith("FLUKE 123;V02.04")
    assert set(data) == {"identity", "firmware", "interface"} and data["interface"]
    assert_closed(ports)


def test_fluke_id_text():
    result = run("id")
    assert result.exit_code == 0, result.output
    assert "FLUKE 123" in result.stdout and "V02.04" in result.stdout


def test_global_fake_needs_no_port():
    result = CliRunner().invoke(main, ["--fake", "fluke", "id"])
    assert result.exit_code == 0, result.output
    assert "FLUKE 123" in result.stdout


def test_fluke_missing_port_is_a_usage_error(monkeypatch):
    monkeypatch.setattr(Fluke123, "open", lambda *a, **k: pytest.fail("the meter was opened"))
    result = CliRunner().invoke(main, ["fluke", "id"])
    assert result.exit_code == 2
    assert "--port" in result.stderr and "FREESCOPE_FLUKE_PORT" in result.stderr


@pytest.mark.parametrize("args, env, expected", [
    (["--port", "COM42"], None, "COM42"),
    ([], "COM43", "COM43"),
    (["--port", "COM42"], "COM43", "COM42"),
])
def test_fluke_port_comes_from_the_option_or_the_environment(monkeypatch, args, env, expected):
    opened = []

    def open_meter(port, **kwargs):
        opened.append((port, kwargs))
        raise ValueError("stop here")

    monkeypatch.setattr(Fluke123, "open", open_meter)
    if env:
        monkeypatch.setenv("FREESCOPE_FLUKE_PORT", env)
    result = CliRunner().invoke(main, ["fluke", *args, "id"])
    assert result.exit_code == 2
    assert opened == [(expected, {"fake": False, "fake_mode": "scope"})]


def test_fluke_help_needs_no_port():
    result = CliRunner().invoke(main, ["fluke", "capture", "--help"])
    assert result.exit_code == 0, result.output
    assert "--minmax" in result.stdout


def test_fluke_unknown_fake_mode_is_an_error(monkeypatch):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "tren")
    result = run("id")
    assert result.exit_code == 2
    assert "FREESCOPE_FLUKE_FAKE_MODE" in result.stderr


def test_fluke_open_failure_is_exit_2_without_a_traceback(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("could not open port 'COM99': FileNotFoundError")

    monkeypatch.setattr(Fluke123, "open", refuse)
    result = CliRunner().invoke(main, ["fluke", "--port", "COM99", "id"])
    assert result.exit_code == 2
    assert "error: could not open port 'COM99'" in result.stderr
    assert "Traceback" not in result.output


# ---- status and readings ------------------------------------------------------------------------------

def test_fluke_status_json(ports):
    data = run_json("status")
    assert data["word"] == 13416
    assert "Triggered" in data["flags"] and "Instrument on" in data["flags"]
    assert data["error_word"] == 0 and data["error"] == "no error"
    assert set(data) == {"word", "flags", "error_word", "error"}
    assert_closed(ports)


def test_fluke_status_text():
    result = run("status")
    assert result.exit_code == 0, result.output
    assert "13416" in result.stdout and "Triggered" in result.stdout and "no error" in result.stdout


def test_fluke_readings_json_has_null_for_missing():
    data = run_json("readings", "A.main", "A.max")        # scope mode: no TrendPlot statistics
    assert data == {"A.main": 0.361, "A.max": None}


def test_fluke_readings_default_set():
    data = run_json("readings")
    assert list(data) == ["A.main", "A.sub", "B.main", "B.sub"]


def test_fluke_readings_text_shows_dashes_for_missing():
    result = run("readings", "A.main", "A.max")
    assert result.exit_code == 0, result.output
    lines = [line.split() for line in result.stdout.splitlines()]
    assert ["A.main", "0.361"] in lines and ["A.max", "--"] in lines


def test_fluke_readings_unknown_name(ports):
    result = run("readings", "C.main")
    assert result.exit_code == 2
    assert "unknown reading 'C.main'" in result.stderr
    assert_closed(ports)


# ---- captures -----------------------------------------------------------------------------------------

def test_fluke_capture_ab_writes_npz(tmp_path):
    path = tmp_path / "ab.npz"
    data = run_json("capture", "AB", "--npz", str(path))
    capture = Capture.load(path)
    assert sorted(capture.traces) == [1, 2]
    assert capture.fresh is None and capture.triggered
    assert list(data["channels"]) == ["A", "B"]
    a = data["channels"]["A"]
    assert a["points"] == 1000 and a["unit"] == "V"
    assert a["srate"] == pytest.approx(200_000)
    assert a["min"] == pytest.approx(capture.ch1.volts.min())
    assert a["max"] == pytest.approx(capture.ch1.volts.max())
    assert data["channels"]["B"]["max"] == pytest.approx(capture.ch2.volts.max())
    assert data["triggered"] is True and data["npz"] == str(path)


def test_fluke_capture_reports_the_npz_file_that_was_written(tmp_path):
    data = run_json("capture", "--npz", str(tmp_path / "rec"))          # numpy adds the suffix
    assert data["npz"] == str(tmp_path / "rec.npz")
    assert Capture.load(data["npz"]).points == 1000


def test_fluke_capture_to_a_missing_folder_creates_nothing(ports, tmp_path):
    result = run("capture", "--csv", str(tmp_path / "no-such-folder" / "a.csv"))
    assert result.exit_code == 2
    assert "error:" in result.stderr and "Traceback" not in result.output
    assert list(tmp_path.iterdir()) == []
    assert_closed(ports)


def test_fluke_capture_with_one_unwritable_file_creates_neither(tmp_path):
    result = run("capture", "--npz", str(tmp_path / "ok.npz"),
                 "--csv", str(tmp_path / "no-such-folder" / "a.csv"))
    assert result.exit_code == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("args, mode", [(["capture"], "scope"), (["trend", "download", "A"], "trend")])
def test_fluke_csv_write_that_fails_part_way_leaves_the_old_file_alone(monkeypatch, tmp_path, args, mode):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", mode)
    out = tmp_path / "a.csv"
    out.write_text("earlier data\n", encoding="utf-8")
    real_writer = csv.writer

    class DiskFull:
        def __init__(self, fh):
            self._writer = real_writer(fh)
            self.rows = 0

        def writerow(self, row):
            self.rows += 1
            if self.rows > 3:
                raise OSError(28, "No space left on device")
            self._writer.writerow(row)

        def writerows(self, rows):
            for row in rows:
                self.writerow(row)

    monkeypatch.setattr(csv, "writer", DiskFull)
    result = run(*args, "--csv", str(out))
    assert result.exit_code == 2
    assert "No space left on device" in result.stderr
    assert list(tmp_path.iterdir()) == [out]
    assert out.read_text(encoding="utf-8") == "earlier data\n"


@pytest.mark.parametrize("npz, csv_", [("out.npz", "out.npz"), ("out", "out.npz"),
                                       ("out.npz", "sub/../out.npz")])
def test_fluke_capture_refuses_two_outputs_that_are_the_same_file(ports, tmp_path, npz, csv_):
    result = run("capture", "--npz", str(tmp_path / npz), "--csv", str(tmp_path / csv_))
    assert result.exit_code == 2
    assert "same file" in result.stderr and "Traceback" not in result.output
    assert ports == []                          # refused before the meter heard anything
    assert list(tmp_path.iterdir()) == []


def test_fluke_capture_accepts_two_different_outputs(tmp_path):
    result = run("capture", "--npz", str(tmp_path / "out"), "--csv", str(tmp_path / "out.csv"))
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv", "out.npz"]


def fail_publishing(monkeypatch, name):
    """os.replace fails when a finished temporary file is moved to its place under `name`."""
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if ".part" in Path(src).name and Path(dst).name == name:
            raise OSError(13, "Permission denied")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)


@pytest.mark.parametrize("fails", ["a.csv", "a.npz"])
def test_fluke_capture_keeps_every_earlier_file_when_a_later_publish_fails(monkeypatch, tmp_path, fails):
    for name in ("a.npz", "a.csv"):
        (tmp_path / name).write_text(f"earlier {name}\n", encoding="utf-8")
    fail_publishing(monkeypatch, fails)
    result = run("capture", "--npz", str(tmp_path / "a.npz"), "--csv", str(tmp_path / "a.csv"))
    assert result.exit_code == 2
    assert "Permission denied" in result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.csv", "a.npz"]
    for name in ("a.npz", "a.csv"):
        assert (tmp_path / name).read_text(encoding="utf-8") == f"earlier {name}\n"


def test_fluke_capture_removes_a_new_file_when_a_later_publish_fails(monkeypatch, tmp_path):
    fail_publishing(monkeypatch, "a.csv")
    result = run("capture", "--npz", str(tmp_path / "a.npz"), "--csv", str(tmp_path / "a.csv"))
    assert result.exit_code == 2
    assert list(tmp_path.iterdir()) == []


def test_fluke_capture_publishing_replaces_earlier_files_and_leaves_no_leftovers(tmp_path):
    for name in ("a.npz", "a.csv"):
        (tmp_path / name).write_text("earlier\n", encoding="utf-8")
    result = run("capture", "--npz", str(tmp_path / "a.npz"), "--csv", str(tmp_path / "a.csv"))
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.csv", "a.npz"]
    assert Capture.load(tmp_path / "a.npz").points == 1000 and rows(tmp_path / "a.csv")[0][0] == "A time_s"


def test_publishing_never_uses_a_name_that_another_output_may_have(monkeypatch, tmp_path):
    """Staging and backup files are reserved siblings, not predictable names such as capture.<pid>.old.npz:
    with that output also being written, the rollback restored the first original and lost the second."""
    first, second = tmp_path / "capture.npz", tmp_path / f"capture.{os.getpid()}.old.npz"
    for path in (first, second):
        path.write_text(f"earlier {path.name}\n", encoding="utf-8")
    fail_publishing(monkeypatch, second.name)
    result = run("capture", "--npz", str(first), "--csv", str(second))
    assert result.exit_code == 2 and "Permission denied" in result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([first.name, second.name])
    for path in (first, second):
        assert path.read_text(encoding="utf-8") == f"earlier {path.name}\n"


def test_publishing_succeeds_with_the_other_output_named_like_the_old_backup(tmp_path):
    first, second = tmp_path / "capture.npz", tmp_path / f"capture.{os.getpid()}.old.npz"
    for path in (first, second):
        path.write_text("earlier\n", encoding="utf-8")
    result = run("capture", "--npz", str(first), "--csv", str(second))
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([first.name, second.name])
    assert Capture.load(first).points == 1000 and rows(second)[0][0] == "A time_s"


def test_a_reserved_name_is_never_another_output_that_does_not_exist_yet(monkeypatch, tmp_path):
    """Sol, final review round 3: mkstemp avoids existing files only, so it could pick the name of an output
    not written yet; a successful publish then deleted that output while cleaning up its backups."""
    other = tmp_path / "capture.forced.part.npz"
    real = cli_fluke.tempfile.mkstemp
    calls = []

    def mkstemp(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:                                  # the system happens to choose the other output
            return os.open(other, os.O_CREAT | os.O_EXCL | os.O_RDWR), str(other)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli_fluke.tempfile, "mkstemp", mkstemp)
    reserved = cli_fluke._reserve(tmp_path / "capture.npz", "part", [tmp_path / "capture.npz", other])
    assert reserved != other and not other.exists() and len(calls) == 2


@pytest.mark.skipif(os.name != "nt", reason="Windows drops a trailing dot from a file name")
def test_a_reserved_name_is_never_an_output_spelled_differently(monkeypatch, tmp_path):
    """Sol, final review round 4: the CSV `capture.forced.old.npz.` is the file `capture.forced.old.npz` on
    Windows, but only resolves to it once that file exists."""
    candidate = tmp_path / "capture.forced.old.npz"
    real = cli_fluke.tempfile.mkstemp
    calls = []

    def mkstemp(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_RDWR), str(candidate)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli_fluke.tempfile, "mkstemp", mkstemp)
    reserved = cli_fluke._reserve(tmp_path / "capture.npz", "old", [Path(str(candidate) + ".")])
    assert reserved != candidate and not candidate.exists() and len(calls) == 2


def test_a_second_ctrl_c_while_putting_a_set_aside_file_back_keeps_track_of_it(monkeypatch, tmp_path, caplog):
    """Sol, final review round 4: a second Ctrl-C before the restoring rename left the earlier file in its
    backup with no warning, and hid the first interrupt."""
    earlier = tmp_path / "a.csv"
    earlier.write_text("earlier\n", encoding="utf-8")
    new = tmp_path / "new.tmp"
    new.write_text("new\n", encoding="utf-8")
    real = os.replace
    first = KeyboardInterrupt("first")

    def replace(src, dst, *args, **kwargs):
        if Path(dst) == earlier:
            raise KeyboardInterrupt("second")               # before the restoring rename
        real(src, dst, *args, **kwargs)
        if Path(src) == earlier:
            raise first                                     # the set-aside rename happened; no return

    monkeypatch.setattr(os, "replace", replace)
    with caplog.at_level("WARNING"), pytest.raises(KeyboardInterrupt) as raised:
        cli_fluke._publish([(new, earlier)])
    assert raised.value is first
    backups = [p for p in tmp_path.iterdir() if ".old" in p.name]
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "earlier\n"
    assert str(backups[0]) in caplog.text


def test_a_backup_that_cannot_be_checked_is_still_named_and_the_first_ctrl_c_raised(monkeypatch, tmp_path, caplog):
    """Sol, a31b443 check: when checking the backup failed after a failed restore, that error replaced the
    first interrupt and the backup went unnamed."""
    earlier = tmp_path / "a.csv"
    earlier.write_text("earlier\n", encoding="utf-8")
    new = tmp_path / "new.tmp"
    new.write_text("new\n", encoding="utf-8")
    real_replace, real_exists = os.replace, Path.exists
    first = KeyboardInterrupt("first")

    def replace(src, dst, *args, **kwargs):
        if Path(dst) == earlier:
            raise KeyboardInterrupt("second")               # the restoring rename
        real_replace(src, dst, *args, **kwargs)
        if Path(src) == earlier:
            raise first                                     # the set-aside rename happened; no return

    def exists(self, *args, **kwargs):
        if ".old" in self.name:
            raise PermissionError(13, "access denied", str(self))
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "exists", exists)
    with caplog.at_level("WARNING"), pytest.raises(KeyboardInterrupt) as raised:
        cli_fluke._publish([(new, earlier)])
    monkeypatch.undo()
    assert raised.value is first
    backups = [p for p in tmp_path.iterdir() if ".old" in p.name]
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "earlier\n"
    assert str(backups[0]) in caplog.text


def test_a_second_ctrl_c_during_rollback_names_the_backup_and_rolls_back_the_rest(monkeypatch, tmp_path, caplog):
    """Sol, a31b443 check: a second Ctrl-C while rolling back escaped, so the first interrupt was lost, the
    backup went unnamed and earlier destinations were not put back."""
    a, b = tmp_path / "a.csv", tmp_path / "b.npz"
    a.write_text("earlier a\n", encoding="utf-8")
    b.write_text("earlier b\n", encoding="utf-8")
    new_a, new_b = tmp_path / "a.tmp", tmp_path / "b.tmp"
    new_a.write_text("new a\n", encoding="utf-8")
    new_b.write_text("new b\n", encoding="utf-8")
    real = os.replace
    first = KeyboardInterrupt("first")

    def replace(src, dst, *args, **kwargs):
        if Path(src) == new_b:
            raise first                                     # publishing b is interrupted
        if Path(dst) == b and ".old" in Path(src).name:
            raise KeyboardInterrupt("second")               # and so is putting b's earlier file back
        real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    with caplog.at_level("WARNING"), pytest.raises(KeyboardInterrupt) as raised:
        cli_fluke._publish([(new_a, a), (new_b, b)])
    monkeypatch.undo()
    assert raised.value is first
    assert a.read_text(encoding="utf-8") == "earlier a\n"   # the rest of the rollback still ran
    backups = [p for p in tmp_path.iterdir() if p.name.startswith("b.") and ".old" in p.name]
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "earlier b\n"
    assert str(backups[0]) in caplog.text


def test_a_ctrl_c_just_after_an_earlier_file_was_set_aside_puts_it_back(monkeypatch, tmp_path):
    """Sol, final review round 3: Ctrl-C after os.replace(path, aside) took effect but before it returned made
    the handler delete the only copy of the earlier file."""
    earlier = tmp_path / "a.csv"
    earlier.write_text("earlier\n", encoding="utf-8")
    new = tmp_path / "new.tmp"
    new.write_text("new\n", encoding="utf-8")
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        real(src, dst, *args, **kwargs)
        if Path(src) == earlier and ".old" in Path(dst).name:
            monkeypatch.setattr(os, "replace", real)
            raise KeyboardInterrupt                         # the rename happened; the call never returned

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        cli_fluke._publish([(new, earlier)])
    assert earlier.read_text(encoding="utf-8") == "earlier\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.csv", "new.tmp"]


def test_fluke_capture_refuses_a_destination_that_is_a_folder_before_opening_the_meter(ports, tmp_path):
    (tmp_path / "shot.npz").mkdir()
    result = run("capture", "--npz", str(tmp_path / "shot"))
    assert result.exit_code == 2
    assert "directory" in result.stderr and "Traceback" not in result.output
    assert ports == []                          # refused before the meter heard anything
    assert [p.name for p in tmp_path.iterdir()] == ["shot.npz"] and (tmp_path / "shot.npz").is_dir()


def test_fluke_capture_refuses_a_csv_destination_that_is_a_folder(ports, tmp_path):
    (tmp_path / "shot.csv").mkdir()
    result = run("capture", "--csv", str(tmp_path / "shot.csv"))
    assert result.exit_code == 2 and ports == []


def test_publishing_rechecks_that_a_destination_is_not_a_folder_before_moving_anything_aside(tmp_path):
    """A folder that appeared after the first check is neither renamed nor replaced, and the earlier files
    of the same command are put back."""
    earlier, folder = tmp_path / "a.npz", tmp_path / "b.npz"
    earlier.write_text("earlier\n", encoding="utf-8")
    folder.mkdir()
    (folder / "keep.txt").write_text("keep\n", encoding="utf-8")
    first, second = tmp_path / "first.tmp", tmp_path / "second.tmp"
    first.write_text("new a\n", encoding="utf-8")
    second.write_text("new b\n", encoding="utf-8")
    with pytest.raises(OSError, match="directory"):
        cli_fluke._publish([(first, earlier), (second, folder)])
    assert earlier.read_text(encoding="utf-8") == "earlier\n"
    assert (folder / "keep.txt").read_text(encoding="utf-8") == "keep\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.npz", "b.npz", "first.tmp", "second.tmp"]


def test_a_failed_cleanup_does_not_hide_the_original_error(tmp_path, monkeypatch):
    def stuck(self, *args, **kwargs):
        raise PermissionError("the file is in use")

    with pytest.raises(RuntimeError, match="the real error"):
        with cli_fluke._output_files() as part:
            part(str(tmp_path / "a.csv")).write_text("x", encoding="utf-8")
            monkeypatch.setattr(Path, "unlink", stuck)
            raise RuntimeError("the real error")


def test_a_failed_publish_and_a_failed_cleanup_report_the_publish_error(tmp_path, monkeypatch):
    fail_publishing(monkeypatch, "a.csv")
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(OSError, match="Permission denied"):
        with cli_fluke._output_files() as part:
            part(str(tmp_path / "a.csv")).write_text("x", encoding="utf-8")


def test_fluke_capture_defaults_to_a_and_accepts_lower_case(ports):
    assert list(run_json("capture")["channels"]) == ["A"]
    assert list(run_json("capture", "b")["channels"]) == ["B"]
    assert_closed(ports)


def test_fluke_capture_text_summary():
    result = run("capture", "AB")
    assert result.exit_code == 0, result.output
    assert "A: 1000 points" in result.stdout and "B: 1000 points" in result.stdout


def test_fluke_capture_minmax_summary_covers_the_envelope(tmp_path):
    path = tmp_path / "mm.npz"
    data = run_json("capture", "A", "--minmax", "--npz", str(path))
    low, high = Capture.load(path).ch1.envelope
    assert data["channels"]["A"]["min"] == pytest.approx(low.min())
    assert data["channels"]["A"]["max"] == pytest.approx(high.max())


def test_fluke_capture_csv_columns(tmp_path):
    out, npz = tmp_path / "a.csv", tmp_path / "a.npz"
    result = run("capture", "AB", "--csv", str(out), "--npz", str(npz))
    assert result.exit_code == 0, result.output
    table = rows(out)
    assert table[0] == ["A time_s", "A [V]", "B time_s", "B [V]"]
    assert len(table) == 1001
    trace = Capture.load(npz).ch1
    assert float(table[1][0]) == pytest.approx(trace.time_from_trigger[0])
    assert float(table[1][1]) == pytest.approx(trace.volts[0], rel=1e-5)


def test_fluke_capture_ab_minmax_csv_columns(tmp_path):
    out = tmp_path / "mm.csv"
    result = run("capture", "AB", "--minmax", "--csv", str(out))
    assert result.exit_code == 0, result.output
    table = rows(out)
    assert table[0] == ["A time_s", "A [V]", "A min [V]", "A max [V]",
                        "B time_s", "B [V]", "B min [V]", "B max [V]"]
    assert len(table) == 251
    _, mid, low, high = (float(cell) for cell in table[1][:4])
    assert low <= mid <= high


def test_write_fluke_csv_pads_the_shorter_channel_and_names_each_unit(tmp_path):
    from freescope.cli_fluke import write_fluke_csv
    from freescope.waveform import Trace

    a = Trace(1, np.array([1.0, 2.0, 3.0]), 10.0, 0.0, 0.0, trigger_offset=1, unit="A")
    b = Trace(2, np.array([4.0]), 10.0, 0.0, 0.0, trigger_offset=0)
    out = tmp_path / "x.csv"
    write_fluke_csv(Capture({2: b, 1: a}, True, fresh=None), out)
    assert rows(out) == [["A time_s", "A [A]", "B time_s", "B [V]"],
                         ["-0.1", "1", "0", "4"],
                         ["0", "2", "", ""],
                         ["0.1", "3", "", ""]]


def test_fluke_rejection_message_explains_state(monkeypatch, ports, tmp_path):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "roll")
    result = run("capture", "--npz", str(tmp_path / "x.npz"), "--csv", str(tmp_path / "x.csv"))
    assert result.exit_code == 2
    assert "present state" in result.stderr
    assert "Traceback" not in result.output
    assert list(tmp_path.iterdir()) == []
    assert_closed(ports)


# ---- TrendPlot ----------------------------------------------------------------------------------------

def test_fluke_trend_download_csv_header_has_unit(monkeypatch, tmp_path):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    out = tmp_path / "trend.csv"
    data = run_json("trend", "download", "A", "--csv", str(out))
    table = rows(out)
    assert table[0] == ["time_s", "min [V]", "max [V]"]
    assert len(table) == 241 and data["pairs"] == 240
    assert [float(row[0]) for row in table[1:4]] == [0.0, 0.5, 1.0]
    blank = [row for row in table[1:] if row[1] == "" and row[2] == ""]
    assert len(blank) == data["nan"] == 58
    assert all(cell == "" or math.isfinite(float(cell)) for row in table[1:] for cell in row)


def test_fluke_trend_download_json(monkeypatch):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    data = run_json("trend", "download", "b")
    assert data == {"channel": "B", "unit": "V", "step_s": 0.5, "meter_start": "1995-01-01T06:00:37.500000",
                    "meter_stamp": "1995-01-01T06:02:10", "pairs": 240, "nan": 55}


def test_fluke_trend_download_unreadable_stamp_is_null(monkeypatch):
    from freescope.instruments.fluke.f123 import TrendRecord

    record = TrendRecord("A", "V", 2.0, None, np.array([1.0, np.nan]), np.array([2.0, np.nan]), None)
    monkeypatch.setattr(Fluke123, "trend", lambda self, channel: record)
    data = run_json("trend", "download", "A")
    assert data["meter_start"] is None and data["meter_stamp"] is None
    assert data["pairs"] == 2 and data["nan"] == 1


def test_fluke_ohms_on_a_pipe_that_cannot_encode_them(monkeypatch, tmp_path):
    """Windows pipes use cp1252, which has no ohm sign: the text says "ohm", the CSV keeps the sign."""
    from freescope.instruments.fluke.f123 import TrendRecord

    record = TrendRecord("A", "Ω", 1.0, None, np.array([1000.0]), np.array([1001.0]), None)
    monkeypatch.setattr(Fluke123, "trend", lambda self, channel: record)
    out = tmp_path / "r.csv"
    result = CliRunner(charset="cp1252").invoke(main, ["fluke", "--fake", "trend", "download", "A",
                                                       "--csv", str(out)])
    assert result.exit_code == 0, result.output
    assert "in ohm" in result.stdout
    assert rows(out)[0] == ["time_s", "min [Ω]", "max [Ω]"]


def test_fluke_trend_download_without_trendplot(ports, tmp_path):
    result = run("trend", "download", "A", "--csv", str(tmp_path / "t.csv"))
    assert result.exit_code == 2
    assert "TrendPlot is not on" in result.stderr
    assert list(tmp_path.iterdir()) == []
    assert_closed(ports)


def test_fluke_trend_stats(monkeypatch):
    monkeypatch.setenv("FREESCOPE_FLUKE_FAKE_MODE", "trend")
    data = run_json("trend", "stats")
    assert list(data) == [f"{ch}.{name}" for ch in "AB"
                          for name in ("max", "avg", "min", "max_time", "avg_time", "min_time")]
    assert data["B.max"] == 4.947


def test_fluke_trend_stats_without_trendplot():
    result = run("trend", "stats")
    assert result.exit_code == 2
    assert "TrendPlot is not on" in result.stderr


# ---- screen -------------------------------------------------------------------------------------------

def test_fluke_screen_writes_png(tmp_path):
    data = run_json("screen", str(tmp_path / "shot"))
    saved = tmp_path / "shot.png"
    assert saved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert data == {"path": str(saved)}


def test_fluke_screen_failure_creates_nothing(faulty, ports, tmp_path):
    faulty(truncate_next_reply=True)
    result = run("screen", str(tmp_path / "shot.png"))
    assert result.exit_code == 2
    assert "error:" in result.stderr
    assert list(tmp_path.iterdir()) == []


# ---- setups -------------------------------------------------------------------------------------------

def test_fluke_setup_show():
    data = run_json("setup", "show")
    assert data["nodes"] == 29 and "AUTO" in data["text"]
    assert set(data) == {"text", "nodes"}
    result = run("setup", "show")
    assert result.exit_code == 0, result.output
    assert "AUTO" in result.stdout and "29 nodes" in result.stdout


def test_fluke_setup_show_raw():
    data = run_json("setup", "show", "--raw")
    assert data["nodes"] == 29 and len(data["raw"]) == 29
    first = data["raw"][0]
    assert first["id"] == 120 and bytes.fromhex(first["hex"])
    result = run("setup", "show", "--raw")
    assert result.exit_code == 0, result.output
    assert f"120  {first['hex']}" in result.stdout


def test_fluke_setup_save_load_roundtrip(ports, tmp_path):
    saved = run_json("setup", "save", str(tmp_path / "bench"))
    path = tmp_path / "bench.fluke-setup.json"
    assert saved == {"path": str(path)}
    raw = bytes.fromhex(json.loads(path.read_text(encoding="utf-8"))["raw_hex"])
    assert run_json("setup", "load", str(path)) == {"loaded": str(path)}
    assert ports[-1].log.count("PS") == 1
    assert ports[-1].setup == edit_setup(raw, {17: b"\x00\x01\x00\x99\x99\xb1", 27: b"\x00\x01\x00\x99\x99\xb1"})
    assert_closed(ports)


def test_fluke_setup_load_missing_file(ports, tmp_path):
    result = run("setup", "load", str(tmp_path / "nope.fluke-setup.json"))
    assert result.exit_code == 2
    assert "error:" in result.stderr and "nope.fluke-setup.json" in result.stderr
    assert "Traceback" not in result.output
    assert "PS" not in sent(ports)


def test_fluke_setup_load_unreadable_path(ports, tmp_path):
    result = run("setup", "load", str(tmp_path))                 # a directory
    assert result.exit_code == 2
    assert "error:" in result.stderr
    assert "Traceback" not in result.output
    assert "PS" not in sent(ports)


def test_fluke_setup_load_refused_file(ports, tmp_path):
    path = tmp_path / "bad.fluke-setup.json"
    path.write_text("{not json", encoding="utf-8")
    result = run("setup", "load", str(path))
    assert result.exit_code == 2
    assert "bad.fluke-setup.json was not sent to the meter" in result.stderr
    assert "PS" not in sent(ports)
    assert_closed(ports)


def test_fluke_setup_save_to_a_missing_folder(ports, tmp_path):
    result = run("setup", "save", str(tmp_path / "no-such-folder" / "x"))
    assert result.exit_code == 2
    assert "error:" in result.stderr
    assert "Traceback" not in result.output
    assert list(tmp_path.iterdir()) == []
    assert_closed(ports)


def test_fluke_setup_store_and_recall(ports):
    assert run_json("setup", "store", "3") == {"command": "setup store", "register": 3}
    assert "SS 3" in ports[-1].log
    result = run("setup", "recall", "4")                         # a fresh simulator: every register empty
    assert result.exit_code == 2
    assert "RS 4" in result.stderr
    assert_closed(ports)


@pytest.mark.parametrize("action", ["store", "recall"])
@pytest.mark.parametrize("register", ["0", "11", "x"])
def test_fluke_setup_register_out_of_range(ports, action, register):
    result = run("setup", action, register)
    assert result.exit_code == 2
    assert "Invalid value for 'N'" in result.stderr
    assert ports == []


# ---- actions ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("args, command", [
    (["auto"], "AS"), (["default"], "DS"), (["arm"], "AT"), (["trigger"], "TA"), (["reset"], "RI"),
    (["keypad", "lock"], "GR"), (["keypad", "unlock"], "GL"), (["power", "on"], "SO"),
    (["power", "off"], "GD"), (["clear-memory", "--yes"], "CM"),
])
def test_fluke_actions(ports, args, command):
    result = run(*args)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip()
    assert command in sent(ports)
    assert_closed(ports)


def test_fluke_action_json():
    assert run_json("auto") == {"command": "auto"}
    assert run_json("keypad", "lock") == {"command": "keypad", "locked": True}
    assert run_json("power", "off") == {"command": "power", "on": False}


def test_fluke_power_off_says_the_meter_was_switched_off():
    result = run("power", "off")
    assert result.exit_code == 0, result.output
    assert "switched off" in result.stdout


def test_fluke_power_off_goes_to_1200_baud_sends_gd_and_then_closes_without_a_restore(ports):
    result = run("power", "off")
    assert result.exit_code == 0, result.output
    (port,) = ports
    assert port.log[-3:] == ["PC 1200", "IS", "GD"] and not port.powered
    assert port.ignored == []
    assert_closed(ports)


def test_fluke_power_on_sends_only_so_to_a_meter_that_is_off(ports):
    result = run("power", "on")
    assert result.exit_code == 0, result.output
    assert "switched on" in result.stdout
    (port,) = ports
    assert port.log == ["SO"] and port.ignored == [] and port.powered
    assert_closed(ports)
    assert run_json("power", "on") == {"command": "power", "on": True}


def test_fluke_power_on_that_is_not_answered_says_what_to_check(ports, faulty):
    faulty(meter_baud=19200)                    # not where a meter that is off listens
    result = run("power", "on")
    assert result.exit_code == 2
    assert "power adapter" in result.stderr and "Traceback" not in result.output
    assert not ports[0].is_open


def test_fluke_power_needs_a_port_or_fake(ports):
    result = CliRunner().invoke(main, ["fluke", "power", "on"])
    assert result.exit_code == 2 and "no meter port" in result.stderr
    assert ports == []


def test_fluke_clear_memory_needs_yes(ports):
    result = run("clear-memory")
    assert result.exit_code == 2
    assert "--yes" in result.stderr
    assert "erase" in result.stderr.lower() and "memor" in result.stderr.lower()
    assert "CM" not in sent(ports)
    assert ports == []                          # refused before any connection


def test_fluke_clear_memory_without_yes_never_opens_a_real_port(monkeypatch):
    monkeypatch.setattr(Fluke123, "open", lambda *a, **k: pytest.fail("the meter was opened"))
    result = CliRunner().invoke(main, ["fluke", "--port", "COM42", "clear-memory"])
    assert result.exit_code == 2
    assert "--yes" in result.stderr


# ---- clock --------------------------------------------------------------------------------------------

def test_fluke_clock(ports):
    assert run_json("clock") == {"clock": "1995-01-01T06:02:19"}
    assert not [line for line in sent(ports) if line.startswith(("WD", "WT"))]


def test_fluke_clock_sync(ports):
    data = run_json("clock", "--sync")
    assert data["previous"] == "1995-01-01T06:02:19"
    assert not data["clock"].startswith("1995")
    assert [line.split()[0] for line in sent(ports) if line.startswith(("WD", "WT"))] == ["WD", "WT"]
    assert_closed(ports)


# ---- errors and interrupts ----------------------------------------------------------------------------

def test_fluke_ctrl_c_closes_the_meter_then_exits_130(faulty, ports, tmp_path):
    faulty(interrupt_after="QP 0,0")
    result = run("screen", str(tmp_path / "shot.png"))
    assert result.exit_code == 130
    assert "interrupted" in result.stderr
    assert list(tmp_path.iterdir()) == []
    assert_closed(ports)


def test_fluke_timeout_is_exit_2_and_closes(faulty, ports):
    faulty(truncate_next_reply=True)
    result = run("capture")
    assert result.exit_code == 2
    assert "error:" in result.stderr and "Traceback" not in result.output
    assert_closed(ports)


def test_fluke_unexpected_error_is_exit_2_and_closes(monkeypatch, ports):
    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(Fluke123, "status", boom)
    result = run("status")
    assert result.exit_code == 2
    assert "error: RuntimeError: boom" in result.stderr
    assert_closed(ports)


def test_fluke_setup_show_register(ports, faulty):
    # each run opens a new simulated meter: give it a setup stored in register 3
    faulty(registers={3: (files("freescope.instruments.fluke") / "sim_data/123/qs_scope.bin").read_bytes()})
    data = run_json("setup", "show", "--register", "3")
    assert data["nodes"] == 29 and "AUTO" in data["text"]
    assert "QS 3" in sent(ports)


def test_fluke_setup_show_empty_register_says_so():
    result = run("setup", "show", "--register", "5")
    assert result.exit_code == 2 and "setup register 5 is empty" in result.stderr


@pytest.mark.parametrize("args", [("screen",), ("setup", "save")])
def test_fluke_file_outputs_refuse_a_directory(tmp_path, args):
    result = run(*args, str(tmp_path))
    assert result.exit_code == 2


# ---- fluke set and fluke settings --choices (Task 6; the 123's table from Task 8) ----------------------------

def _own_desk_config(monkeypatch, tmp_path):
    """A desk config of this test's own, with its captures folder in `tmp_path`, so a `set`'s backup is
    never filed under the user's folders (review I6, as the 199C's CLI tests do)."""
    from freescope.desk.config import DeskConfig
    config_path = tmp_path / "freescope.json"
    DeskConfig(path=config_path, captures_dir=tmp_path / "captures").save()
    monkeypatch.setenv("FREESCOPE_DESK_CONFIG", str(config_path))


def test_123_set_writes_one_value_and_files_its_backup(ports, monkeypatch, tmp_path):
    """The 123's table is the bench-verified one (F5c): `set` passes the name check, opens the meter,
    writes one value, and prints the read-back and the backup under the test's own captures folder."""
    _own_desk_config(monkeypatch, tmp_path)
    result = run("set", "Timebase", "200us")
    assert result.exit_code == 0, result.output
    assert "Timebase = 200 µs/div" in result.output
    backup = next(Path(line.removeprefix("backup: "))
                  for line in result.output.splitlines() if line.startswith("backup: "))
    assert backup.exists()
    assert backup.parent == tmp_path / "captures" / "setup-backups" / "fluke123"
    assert ports and "PS" in sent(ports)
    assert_closed(ports)


def _fault_on_qs_count(monkeypatch, count, cause):
    """Raise `cause` when the meter hears its `count`-th QS (the write's verification read is the second:
    the first is the pre-write read)."""
    real_execute = sim123.FakeFluke123Port._execute
    qs_calls = []

    def execute(self, name, argument):
        if name == "QS":
            qs_calls.append(argument)
            if len(qs_calls) == count:
                raise cause
        return real_execute(self, name, argument)

    monkeypatch.setattr(sim123.FakeFluke123Port, "_execute", execute)


def test_set_ctrl_c_after_an_accepted_ps_keeps_exit_130_and_names_the_phase_and_backup(ports, monkeypatch, tmp_path):
    """Finding 7: Ctrl+C as the verification read starts - the PS was accepted - keeps exit 130 and says
    the phase and the backup before the word "interrupted"."""
    _own_desk_config(monkeypatch, tmp_path)
    _fault_on_qs_count(monkeypatch, 2, KeyboardInterrupt())
    result = run("set", "Timebase", "200us")
    assert result.exit_code == 130
    assert "interrupted" in result.stderr
    assert "write phase: PS sent, not verified" in result.stderr
    backup = next(Path(line.removeprefix("backup: "))
                  for line in result.stderr.splitlines() if line.startswith("backup: "))
    assert backup.exists()


def test_set_override_as_the_ps_goes_out_names_the_phase_and_backup(ports, monkeypatch, tmp_path):
    """The phase fix: an override as the block goes out - the block may be partly on the wire - says the
    outcome is uncertain, with the backup, never "before PS" (which belongs to a guard refusal that sent
    nothing) and never the bare takeover message alone."""
    _own_desk_config(monkeypatch, tmp_path)
    real_execute = sim123.FakeFluke123Port._execute

    def execute(self, name, argument):
        if name == "PS":
            raise Preempted("lost hold", by={"name": "other"})
        return real_execute(self, name, argument)

    monkeypatch.setattr(sim123.FakeFluke123Port, "_execute", execute)
    result = run("set", "Timebase", "200us")
    assert result.exit_code == 2
    assert "lost hold" in result.stderr
    assert "write phase: PS sent or sending, outcome uncertain" in result.stderr
    assert "backup: " in result.stderr


def test_set_ctrl_c_during_the_ps_send_names_the_uncertain_phase(ports, monkeypatch, tmp_path):
    """The phase fix (final-rereview "New breakage"): Ctrl+C after the block was written and acked -
    during the link's post-ack settle, or with the acknowledge lost - keeps exit 130 and names the
    uncertain phase and the backup, never "before PS"."""
    _own_desk_config(monkeypatch, tmp_path)
    real_execute = sim123.FakeFluke123Port._execute

    def execute(self, name, argument):
        result = real_execute(self, name, argument)
        if name == "PS":
            raise KeyboardInterrupt()       # the block went out and was acked: the settle-sleep interrupt
        return result

    monkeypatch.setattr(sim123.FakeFluke123Port, "_execute", execute)
    result = run("set", "Timebase", "200us")
    assert result.exit_code == 130
    assert "interrupted" in result.stderr
    assert "write phase: PS sent or sending, outcome uncertain" in result.stderr
    backup = next(Path(line.removeprefix("backup: "))
                  for line in result.stderr.splitlines() if line.startswith("backup: "))
    assert backup.exists()


def test_set_override_after_the_ps_says_the_setup_waits_verification(ports, monkeypatch, tmp_path):
    """Finding 7: an override after the accepted PS says the setup was sent and not verified, with the
    backup - never the bare takeover message alone."""
    _own_desk_config(monkeypatch, tmp_path)
    _fault_on_qs_count(monkeypatch, 2, Preempted("lost hold", by={"name": "other"}))
    result = run("set", "Timebase", "200us")
    assert result.exit_code == 2
    assert "lost hold" in result.stderr
    assert "write phase: PS sent, not verified" in result.stderr
    backup = next(Path(line.removeprefix("backup: "))
                  for line in result.stderr.splitlines() if line.startswith("backup: "))
    assert backup.exists()


@pytest.mark.parametrize("port", ["com6", "COM6", "\\\\.\\COM6"],
                         ids=["lower case", "upper case", "windows device spelling"])
def test_direct_backup_folder_is_one_folder_for_one_port(ports, monkeypatch, tmp_path, port):
    """Finding 9: the direct-port backup folder comes from the normalized port - `com6`, `COM6` and
    `\\\\.\\COM6` are one meter on one port and file their backups under one folder - with any remaining
    path separator replaced, so the ident is one safe folder-name component."""
    from freescope.instruments.fluke.scopemeter import SetResult
    _own_desk_config(monkeypatch, tmp_path)

    class StubMeter:
        def __init__(self):
            self.dir = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def set_settings(self, changes, backup_dir):
            self.dir = backup_dir
            backup = backup_dir / "20260101-000000.fluke-setup.json"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text("{}", encoding="utf-8")
            return SetResult(settings={"Timebase": "200 µs/div"}, backup=backup)

        def close(self):
            pass

    stub = StubMeter()
    monkeypatch.setattr(cli_fluke, "_direct_meter_for", lambda profile, entry, p: stub)
    result = CliRunner().invoke(main, ["fluke", "--direct", "--port", port, "set", "Timebase", "200us"])
    assert result.exit_code == 0, result.output
    assert stub.dir is not None
    assert stub.dir.name == "fluke123-COM6"               # every spelling lands in the one folder
    assert [p.name for p in (tmp_path / "captures" / "setup-backups").iterdir()] == ["fluke123-COM6"]


def test_123_settings_choices_lists_the_verified_table(ports):
    """`settings --choices` lists the 123's writable settings with their live choices (F5c), reading the
    meter's present setup."""
    result = run("settings", "--choices")
    assert result.exit_code == 0, result.output
    assert "A probe: 1:1, 10:1, 20:1, 100:1, 200:1, 1000:1" in result.output
    assert "Trigger mode: free run, on trigger, single shot" in result.output
    assert "A reading: V DC, V AC, V AC+DC, V peak-to-peak, crest factor, duty cycle +, Hz, " \
           "pulse width +, dB V AC, dB V DC, dBm 50 Ω" in result.output
    assert cli_fluke._NO_WRITABLE not in result.output
    assert ports and "QS" in sent(ports)
    assert_closed(ports)
