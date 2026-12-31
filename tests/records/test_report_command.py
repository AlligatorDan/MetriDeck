"""`metrideck report`: a report of any saved record, found by name or by file."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck import FakeLCR
from metrideck.cli import main
from metrideck.config import DeskConfig
from metrideck.instruments.openlcr import BatchSpec
from metrideck.records import find

from .conftest import capture_at, write_log

openpyxl = pytest.importorskip("openpyxl")
RUN = {"id": "ab12cd34", "started": "2026-12-01T09:00:00", "instruments": ["hantek", "openlcr"]}


def run(*args, code=0):
    result = CliRunner().invoke(main, ["--json", "report", *map(str, args)])
    assert result.exit_code == code, result.output
    return json.loads(result.stdout) if code == 0 else result.stderr


def summary(answer) -> str:
    book = openpyxl.load_workbook(answer["workbook"])
    return "\n".join(str(cell) for row in book["Summary"].iter_rows(values_only=True) for cell in row if cell is not None)


@pytest.fixture
def lcr(library):
    """A sweep and a batch in the Library."""
    def save(group=None):
        with FakeLCR() as meter:
            sweep = meter.sweep((100, 1000), name="C4 sweep")
            batch = meter.batch_session(BatchSpec(nominal=1e-4, unit="F", param="C", tol_pct=20.0), name="C4 batch")
            batch.record_manual()
            return library.save_lcr_sweep(sweep, group=group), library.save_lcr_batch(batch.result(), group=group)
    return save


def test_a_capture_by_name_goes_into_the_reports_folder(library):
    rec = library.save_capture(capture_at(9), name="Rail 3V3", settings={})
    answer = run("rail 3v3")                                            # upper or lower case
    folder = Path(answer["folder"])
    assert folder.parent == DeskConfig().reports_dir and answer["name"] == "Rail 3V3"
    assert answer["captures"] == [str(rec.npz)] and (folder / rec.npz.name).is_file()
    assert "Rail 3V3" in summary(answer)


def test_every_kind_of_record_goes_into_one_report(library, logs_dir, lcr, tmp_path):
    library.save_capture(capture_at(9), name="Rail", settings={})
    sweep, batch = lcr()
    log = write_log(logs_dir)
    answer = run("Rail", "C4 sweep", "C4 batch", "Bench log", "--name", "Board 7", "--out", tmp_path / "out")
    assert Path(answer["folder"]).parent == tmp_path / "out" and Path(answer["workbook"]).name == "Board 7.xlsx"
    assert (answer["sweeps"], answer["batches"], answer["logs"]) == ([str(sweep.path)], [str(batch.path)], [str(log)])
    text = summary(answer)
    for name in ("Rail", "C4 sweep", "C4 batch", log.name):
        assert name in text


def test_any_file_of_a_record_stands_for_it(library, logs_dir, lcr):
    rec = library.save_capture(capture_at(9), name="Rail", settings={})
    sweep, batch = lcr()
    log = write_log(logs_dir)
    answer = run(rec.sidecar, rec.npz, sweep.csv_path, sweep.path, batch.csv_path, log.with_suffix(".events.jsonl"),
                 log.with_suffix(".json"), log)
    assert answer["captures"] == [str(rec.npz)], "the same record named twice is in the report once"
    assert (answer["sweeps"], answer["batches"], answer["logs"]) == ([str(sweep.path)], [str(batch.path)], [str(log)])


def test_group_adds_what_was_taken_in_the_same_run(library, lcr):
    first = library.save_capture(capture_at(9), name="Scope", settings={}, group=RUN)
    second = library.save_capture(capture_at(10), name="Meter", settings={}, group=RUN)
    library.save_capture(capture_at(11), name="Other", settings={})
    sweep, batch = lcr(RUN)
    assert run("Scope")["captures"] == [str(first.npz)]
    answer = run("Scope", "--group")
    assert set(answer["captures"]) == {str(first.npz), str(second.npz)}
    assert (answer["sweeps"], answer["batches"]) == ([str(sweep.path)], [str(batch.path)])
    assert "no group to add" in run("Other", "--group", code=2)


def test_a_log_and_its_captures_find_each_other(library, logs_dir):
    log = write_log(logs_dir)
    group = {"id": log.stem, "started": "2026-12-01T08:00:00", "instruments": ["hantek"], "log": str(log)}
    rec = library.save_capture(capture_at(9), name="Bench log row 0 hantek", settings={}, group=group)
    assert run("Bench log row 0 hantek")["logs"] == [str(log)], "the log comes along, as in the Report tab"
    assert run("Bench log")["captures"] == []
    assert run("Bench log", "--group")["captures"] == [str(rec.npz)]


def test_what_a_group_cannot_give_is_said(library):
    library.save_capture(capture_at(9), name="Scope", settings={}, group=RUN)
    broken = library.save_capture(capture_at(10), name="Meter", settings={}, group=RUN)
    records = library.list_captures()
    next(r for r in records if r.npz == broken.npz).error = "cannot be read: BadZipFile"
    chosen = next(r for r in records if r.npz != broken.npz)
    contents = find.gather([chosen], records, whole_groups=True)
    assert contents.captures == [chosen]
    assert contents.left_out == [f"{broken.npz.name}: cannot be read: BadZipFile"]


def test_sections_start_from_the_ones_of_the_report_tab(library):
    config = DeskConfig.load()
    config.report_sections = {"details": False}
    config.save()
    library.save_capture(capture_at(9), name="Rail", settings={"ch1.scale": "1"})
    assert "Capture details" not in summary(run("Rail"))
    assert "Capture details" in summary(run("Rail", "--with", "details"))
    assert "Key numbers" in summary(run("Rail"))
    assert "Key numbers" not in summary(run("Rail", "--without", "key_numbers"))


def test_list_shows_every_kind_newest_first(library, logs_dir, lcr):
    library.save_capture(capture_at(9), name="Rail", settings={})
    lcr()
    write_log(logs_dir)
    (logs_dir / "notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")            # not a log
    rows = run("--list")
    assert [row["kind"] for row in rows][-2:] == ["capture", "log"]
    assert {row["kind"] for row in rows} == {"capture", "sweep", "batch", "log"} and len(rows) == 4
    text = CliRunner().invoke(main, ["report", "--list"]).output
    assert "Rail" in text and "Bench log" in text


def test_refusals_end_with_2_and_leave_no_folder(library, logs_dir, tmp_path):
    first = library.save_capture(capture_at(9), name="Rail", settings={})
    second = library.save_capture(capture_at(10), name="Rail", settings={})
    broken = library.dir / "broken.npz"
    broken.write_bytes(b"not a capture")
    (logs_dir / "notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    text = run("Rail", code=2)
    assert first.npz.name in text and second.npz.name in text
    assert "no saved record or file named 'Nothing'" in run("Nothing", code=2)
    assert "broken.npz cannot be used" in run(broken, code=2)
    assert "is not a MetriDeck log" in run(logs_dir / "notes.csv", code=2)
    assert "at least one RECORD" in run(code=2)
    assert "--list takes no RECORD" in run("--list", "Rail", code=2)
    assert "no section 'charts'" in run(first.npz, "--with", "charts", code=2)
    assert "both --with and --without links" in run(first.npz, "--with", "links", "--without", "links", code=2)
    assert not DeskConfig().reports_dir.exists()


def test_two_files_of_one_name_are_refused(library, tmp_path):
    """The report's folder has room for one of them; the other would be missing without a word."""
    rec = library.save_capture(capture_at(9), name="Rail", settings={})
    copy = tmp_path / "elsewhere" / rec.npz.name
    copy.parent.mkdir()
    copy.write_bytes(rec.npz.read_bytes())
    assert "same file name" in run(rec.npz, copy, code=2)


def test_works_without_the_desktop_packages(library, home):
    """A PC without PySide6 can write every report (Invariant #1). `None` in `sys.modules` makes an import fail."""
    rec = library.save_capture(capture_at(9), name="Rail", settings={})
    code = ("import sys\n"
            "for name in ('PySide6', 'shiboken6', 'pyqtgraph'): sys.modules[name] = None\n"
            "from metrideck.cli import main\n"
            f"try: main(['report', {str(rec.npz)!r}, '--out', {str(home / 'out')!r}])\n"
            "except SystemExit as e: assert not e.code, e.code\n"
            "import metrideck.records.trash, metrideck.records.find\n"
            "bad = [m for m in sys.modules if m.startswith('metrideck.desk')]\n"
            "assert not bad, bad\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr + done.stdout
    assert "report of 1 capture -> " in done.stdout
