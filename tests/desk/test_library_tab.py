"""Library tab (Qt offscreen)."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QFileDialog, QMessageBox  # noqa: E402

from metrideck.records import library as lib_mod  # noqa: E402
from metrideck.desk import library_tab as lt  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import GREEN, StubWorker  # noqa: E402

FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")


class Rig:
    def __init__(self, qtbot, tmp_path):
        self.cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                              reports_dir=tmp_path / "reports")
        self.win = MainWindow(self.cfg, StubWorker())
        qtbot.addWidget(self.win)
        self.win.worker.status_changed.emit(GREEN)
        self.tab, self.tmp = self.win.library_tab, tmp_path

    def save(self, name="cap"):
        rec = self.win.library.save_capture(make_capture(), name=name, settings={})
        self.tab.refresh()
        self.win.lister.wait()                  # the listing runs in the background
        return rec


@pytest.fixture
def rig(qtbot, tmp_path):
    return Rig(qtbot, tmp_path)


def test_lists_captures_and_reports(rig):
    rig.save("alpha")
    rig.save("beta")
    (rig.cfg.reports_dir / "2026-11-18_0930_first").mkdir(parents=True)
    (rig.cfg.reports_dir / "stray.txt").write_text("x")
    rig.tab.refresh()
    rig.win.lister.wait()
    t = rig.tab.captures_table
    assert t.rowCount() == 2 and rig.win.tabs.indexOf(rig.tab) >= 0
    names = {t.item(r, 1).text() for r in range(2)}
    assert names == {"alpha", "beta"}
    row = next(r for r in range(2) if t.item(r, 1).text() == "alpha")
    assert t.item(row, 2).text() == "4 k" and t.item(row, 3).text() == "CH1, CH2"
    rt = rig.tab.reports_table
    assert rt.rowCount() == 1 and rt.item(0, 0).text() == "2026-11-18 09:30" and rt.item(0, 1).text() == "first"


def test_rename_and_notes_saved(rig):
    rec = rig.save("alpha")
    t = rig.tab.captures_table
    t.item(0, 1).setText("renamed")
    t.item(0, lt.NOTES_COL).setText("some notes")
    again = rig.win.library.list_captures()[0]
    assert again.name == "renamed" and again.notes == "some notes"
    assert again.npz == rec.npz


def test_rename_failure_reverts_and_reports(rig, monkeypatch):
    rig.save("alpha")

    def boom(*a):
        raise OSError("sidecar locked")
    monkeypatch.setattr(rig.win.library, "rename", boom)
    rig.tab.captures_table.item(0, 1).setText("nope")
    assert rig.tab.captures_table.item(0, 1).text() == "alpha"
    assert "sidecar locked" in rig.win.statusBar().currentMessage()


def test_delete_asks_and_trashes(rig, monkeypatch):
    rig.save("alpha")
    calls = []
    monkeypatch.setattr(lib_mod.trash, "to_recycle_bin", lambda p: calls.append(list(p)))
    seen = []

    def ask(parent, title, text, buttons, default):
        seen.append(default)
        return QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, "question", staticmethod(ask))
    rig.tab.captures_table.selectRow(0)
    assert rig.tab.delete_button.isEnabled()
    rig.tab.delete_button.click()
    rig.win.lister.wait()
    assert not calls and seen == [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: QMessageBox.StandardButton.Yes))
    rig.tab.delete_button.click()
    rig.win.lister.wait()
    assert len(calls) == 1 and calls[0][0].suffix == ".npz"


def test_open_external_npz(rig, monkeypatch, qtbot):
    """The file is read off the GUI thread (it is decompressed in full), so the record arrives later."""
    other = rig.tmp / "elsewhere"
    other.mkdir()
    ext = lib_mod.Library(other).save_capture(make_capture(), name="outside", settings={})
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(ext.npz), "")))
    with qtbot.waitSignal(rig.win.library_tab.open_requested, timeout=10000):
        rig.tab.open_button.click()
    assert rig.win.current_record.npz == ext.npz
    assert rig.win.tabs.currentWidget() is rig.win.analyse_tab
    assert rig.win.analyse_tab._rec.npz == ext.npz


def test_opening_a_capture_does_not_block_the_window(rig, monkeypatch, qtbot):
    """A capture from elsewhere is decompressed in full: the window keeps running while it happens."""
    import time

    other = rig.tmp / "elsewhere"
    other.mkdir()
    ext = lib_mod.Library(other).save_capture(make_capture(), name="outside", settings={})
    real = lib_mod.Capture.load

    def slow_load(path):
        time.sleep(2)                         # a deep capture takes seconds to decompress
        return real(path)
    monkeypatch.setattr(lib_mod.Capture, "load", staticmethod(slow_load))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(ext.npz), "")))
    t0 = time.perf_counter()
    rig.tab.open_button.click()
    assert time.perf_counter() - t0 < 1.5     # the click did not wait for the file to be read
    qtbot.waitUntil(lambda: rig.win.current_record is not None, timeout=10000)
    assert rig.win.current_record.npz == ext.npz


def test_corrupt_record_greyed(rig):
    rig.save("good")
    bad = rig.cfg.captures_dir / "2020-01-01_000000_bad.npz"
    bad.write_bytes(b"not an npz")
    rig.tab.refresh()
    rig.win.lister.wait()
    t = rig.tab.captures_table
    row = next(r for r in range(t.rowCount()) if "bad" in t.item(r, 1).text())
    it = t.item(row, 1)
    assert not it.flags() & Qt.ItemIsEditable and it.toolTip()
    assert it.foreground().color() != t.item(0 if row else 1, 1).foreground().color()
    t.selectRow(row)
    assert rig.tab.delete_button.isEnabled()      # an unreadable file can still be deleted


def test_change_folders_saved_and_shared(rig, monkeypatch, tmp_path):
    new_c, new_r = tmp_path / "nc", tmp_path / "nr"
    new_c.mkdir()
    new_r.mkdir()
    monkeypatch.setattr(lt.FoldersDialog, "ask", staticmethod(lambda *a: (new_c, new_r)))
    rig.tab.folders_button.click()
    rig.win.lister.wait()
    assert rig.cfg.captures_dir == new_c and rig.win.library.dir == new_c
    assert DeskConfig.load(tmp_path / "cfg.json").reports_dir == new_r
    assert rig.win.report_tab.config.reports_dir == new_r
    assert rig.tab.captures_table.rowCount() == 0


def test_refreshes_on_capture_saved(rig):
    rec = rig.win.library.save_capture(make_capture(), name="late", settings={})
    rig.win.capture_tab.capture_saved.emit(rec)
    rig.win.lister.wait()
    assert rig.tab.captures_table.rowCount() == 1


def test_helpers():
    assert lt.report_time("2026-11-18_0930_x") == "2026-11-18 09:30"
    assert lt.report_time("weird") == ""


def test_long_names_are_not_cut_short(rig):
    name = "Cal square + 2 kHz sine 400K"
    rig.save(name)
    t = rig.tab.captures_table
    needed = t.fontMetrics().horizontalAdvance(name)
    assert t.columnWidth(lt.NAME_COL) >= needed
    assert t.item(0, lt.NAME_COL).toolTip() == name
    rig.save("x" * 200)                             # very long: capped, the tooltip has the rest
    assert t.columnWidth(lt.NAME_COL) == lt.NAME_MAX


def test_empty_library_explains_itself(rig):
    rig.tab.refresh()
    rig.win.lister.wait()
    assert not rig.tab.empty_label.isHidden()
    rig.save()
    assert rig.tab.empty_label.isHidden()


def test_sort_filter_double_click_and_add_to_report(rig):
    rig.save("alpha 2")
    rig.save("beta 1")
    t = rig.tab.captures_table
    rig.tab.filter_edit.setText("beta")
    shown = [t.item(r, 1).text() for r in range(t.rowCount()) if not t.isRowHidden(r)]
    assert shown == ["beta 1"]
    rig.tab.filter_edit.setText("")
    t.sortByColumn(1, Qt.AscendingOrder)
    assert [t.item(r, 1).text() for r in range(t.rowCount())] == ["alpha 2", "beta 1"]
    t.selectRow(1)
    rig.tab.report_button.click()
    assert rig.win.tabs.currentWidget() is rig.win.report_tab
    rig.win.lister.wait()
    ticked = [r.name for r in rig.win.report_tab._checked()]
    assert ticked == ["beta 1"]
    t.selectRow(0)
    rig.tab.analyse_selected()                   # what a double-click does
    assert rig.win.tabs.currentWidget() is rig.win.analyse_tab
    assert rig.win.analyse_tab._rec.name == "alpha 2"


# ---- a Capture all group in the list ------------------------------------------------------------

GROUP = {"id": "ab12cd34ef56ab78cd90ab12cd34ef56", "started": "2026-11-18T09:30:00",
         "instruments": ["hantek", "fluke123"]}


def _at(cap, seconds: int):
    from dataclasses import replace
    from datetime import datetime

    return replace(cap, timestamp=datetime(2026, 11, 18, 9, 30, seconds))


def _save_grouped(rig, name: str, seconds: int, group: dict):
    return rig.win.library.save_capture(_at(make_capture(), seconds), name=name, settings={}, group=group)


def test_a_captures_group_is_shown_together_with_its_outcome(rig):
    """The default order keeps a group's members side by side even when another capture is timestamped
    between them; each row still shows its own capture time, and the tooltip says who was skipped."""
    library = rig.win.library
    _save_grouped(rig, "scope member", 5, GROUP)
    library.save_capture(_at(make_capture(), 10), name="in between", settings={})
    second = _save_grouped(rig, "meter member", 20, GROUP)
    library.write_group_manifest(dict(
        GROUP, finished="2026-11-18T09:30:25", captured={HANTEK.id: "x.npz"},
        skipped={FLUKE.id: "meter busy: held by pytest (PID 4120)"}))
    rig.tab.refresh()
    rig.win.lister.wait()
    t = rig.tab.captures_table
    assert lt.CAPTURE_HEADERS[lt.GROUP_COL] == "Group"
    shown = [t.item(r, 1).text() for r in range(t.rowCount())]
    assert shown == ["in between", "meter member", "scope member"]       # the members sit together
    rows = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    assert t.item(rows["meter member"], 0).text() == "2026-11-18 09:30:20"   # its own time, not the group's
    assert t.item(rows["scope member"], 0).text() == "2026-11-18 09:30:05"
    assert t.item(rows["in between"], lt.GROUP_COL).text() == ""
    for name in ("meter member", "scope member"):
        group_cell = t.item(rows[name], lt.GROUP_COL)
        assert group_cell.text()                                  # something marks it as part of a group
        assert "held by pytest" in group_cell.toolTip()
    assert t.item(rows["meter member"], 0).data(Qt.UserRole).group["id"] == GROUP["id"]
    assert second.group == GROUP
    assert t.item(rows["in between"], lt.GROUP_COL).toolTip() == ""

def test_a_group_s_outcome_is_read_off_the_gui_thread(rig, monkeypatch):
    """A Capture all's outcome is a file, and there is one per group: reading them belongs with listing the
    captures, off the GUI thread. Filling the table reads nothing, and the tooltip still says what happened."""
    import threading

    library = rig.win.library
    _save_grouped(rig, "scope member", 5, GROUP)
    library.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:25",
                                      captured={HANTEK.id: "x.npz"}, skipped={FLUKE.id: "meter busy"}))
    on_gui_thread: list[bool] = []
    real = library.group_manifest

    def read(group_id):
        on_gui_thread.append(threading.current_thread() is threading.main_thread())
        return real(group_id)
    monkeypatch.setattr(library, "group_manifest", read)
    rig.tab.refresh()
    rig.win.lister.wait()

    assert on_gui_thread, "the group's manifest was never read at all"
    assert not any(on_gui_thread), "a group manifest was read while the GUI thread filled the table"
    t = rig.tab.captures_table
    rows = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    assert "captured hantek" in t.item(rows["scope member"], lt.GROUP_COL).toolTip()


def test_a_group_with_no_readable_outcome_says_so(rig):
    """A run whose manifest was never written, and one whose manifest cannot be read: both rows say the
    outcome is missing, and neither shows another run's or an empty note."""
    library = rig.win.library
    _save_grouped(rig, "no note", 5, GROUP)
    other = dict(GROUP, id="cd34ef56ab12cd34ef56ab12cd34ef56", started="2026-11-18T09:31:00")
    _save_grouped(rig, "broken note", 20, other)
    broken = library.group_dir() / f"{other['id']}.json"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("{ not json at all", encoding="utf-8")
    rig.tab.refresh()
    rig.win.lister.wait()

    t = rig.tab.captures_table
    rows = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    for name in ("no note", "broken note"):
        tip = t.item(rows[name], lt.GROUP_COL).toolTip()
        assert "its outcome was not written" in tip, f"{name}: {tip!r}"


# ---- N6: manifest fields are normalised when read -------------------------------------------------------

@pytest.mark.parametrize("bad", [["sidecar failed", "again"], "sidecar failed"])
def test_a_manifest_with_a_malformed_warnings_field_still_fills_the_table(rig, bad):
    """N6: an older manifest has no `warnings`; a hand-edited one can hold a list or a string. Filling
    the table must not break on it, and the valid captured and skipped details are still shown."""
    library = rig.win.library
    _save_grouped(rig, "scope member", 5, GROUP)
    library.write_group_manifest(dict(
        GROUP, finished="2026-11-18T09:30:25",
        captured={HANTEK.id: "x.npz"},
        skipped={FLUKE.id: "meter busy"},
        warnings=bad))
    rig.tab.refresh()
    rig.win.lister.wait()

    t = rig.tab.captures_table
    assert t.rowCount() == 1
    tip = t.item(0, lt.GROUP_COL).toolTip()
    assert "captured hantek" in tip and "meter busy" in tip


# ---- N7: warnings still reach bare rows when every sidecar write failed --------------------------------

def test_warnings_survive_a_restart_when_every_sidecar_write_failed(rig, monkeypatch):
    """N7: both sidecar writes failed, so both NPZs are bare and no row carries a group id. The manifest
    still records both captures and their warnings: a fresh listing must match the bare rows to it by
    captured filename, and the rows' tooltips must show the warnings."""
    library = rig.win.library

    def broken_sidecar(rec):
        raise OSError("disk refused the sidecar")
    monkeypatch.setattr(lib_mod, "_write_sidecar", broken_sidecar)

    first = library.save_capture(_at(make_capture(), 5), name="first member", settings={}, group=GROUP)
    second = library.save_capture(_at(make_capture(), 20), name="second member", settings={}, group=GROUP)
    monkeypatch.undo()
    assert first.group is None and second.group is None       # published bare, with a warning each

    library.write_group_manifest(dict(
        GROUP, finished="2026-11-18T09:30:25",
        captured={HANTEK.id: first.npz.name, FLUKE.id: second.npz.name},
        skipped={},
        warnings={HANTEK.id: "metadata sidecar was not saved",
                  FLUKE.id: "metadata sidecar was not saved"}))

    rig.tab.refresh()                                        # a fresh listing, as after a restart
    rig.win.lister.wait()

    t = rig.tab.captures_table
    assert t.rowCount() == 2
    rows = {t.item(r, 1).data(Qt.UserRole).npz.name: r for r in range(t.rowCount())}
    for name in (first.npz.name, second.npz.name):
        tip = t.item(rows[name], lt.GROUP_COL).toolTip()
        assert "metadata sidecar was not saved" in tip, f"{name}: {tip!r}"


# ---- colour ------------------------------------------------------------------------------------

def _slots(icon):
    from PySide6.QtCore import QSize
    img = icon.pixmap(QSize(24, 10)).toImage()
    return [img.pixelColor(x, 5) for x in (5, 17)]


def test_channels_column_has_swatches(rig):
    from PySide6.QtCore import QSize
    rec = rig.win.library.save_capture(make_capture(channels=(2,)), name="ch2 only", settings={})
    assert rec.channels == [2]
    rig.save("both")
    bad = rig.cfg.captures_dir / "2020-01-01_000000_bad.npz"
    bad.write_bytes(b"not an npz")
    rig.tab.refresh()
    rig.win.lister.wait()
    t = rig.tab.captures_table
    assert t.iconSize() == QSize(48, 10)            # room for four channel swatches
    row = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    col = lt.CHANNELS_COL
    both = t.item(row["both"], col)
    assert both.text() == "CH1, CH2"
    assert [p.name() for p in _slots(both.icon())] == ["#f2c744", "#3fc1f5"]
    one = _slots(t.item(row["ch2 only"], col).icon())
    assert one[0].alpha() == 0 and one[1].name() == "#3fc1f5"
    bad_row = next(r for name, r in row.items() if "bad" in name)
    assert t.item(bad_row, col).icon().isNull()
    rig.tab.apply_theme(False)
    assert _slots(t.item(row["both"], col).icon())[0].name() == "#b8860b"
    assert t.item(bad_row, col).icon().isNull()


def test_pickers_show_a_b(rig):
    """The Library's channels column and the Report tab name the inputs the capture names them: A and B."""
    from metrideck.waveform import Trace
    cap = make_capture()
    for ch in (1, 2):
        cap.traces[ch] = Trace(ch, cap.traces[ch].volts, 1e6, 0.0, 0.0, sample_resolution=0.001, unit="A")
    rig.win.library.save_capture(cap, name="meter",
                                 settings={"Instrument": "Fluke 123", "Channel 1 label": "A",
                                           "Channel 2 label": "B"})
    rig.save("scope")                                   # a scope capture beside it
    t = rig.tab.captures_table
    row = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    assert t.item(row["meter"], lt.CHANNELS_COL).text() == "A, B"
    assert t.item(row["scope"], lt.CHANNELS_COL).text() == "CH1, CH2"        # unchanged for the Hantek
    report_tab = rig.win.report_tab
    texts = {report_tab.capture_list.item(i).data(Qt.UserRole).name: report_tab.capture_list.item(i).text()
             for i in range(report_tab.capture_list.count())}
    assert "A, B" in texts["meter"] and "CH1, CH2" in texts["scope"]


# ---- the logs of the Log tab, the CLI and a TrendPlot download ----------------------------------------


def write_log(folder, name: str, rows: int, *, started=None, kind: str | None = None,
              stop_reason: str = "stopped"):
    """One log on disk, exactly as `CsvLogWriter` leaves it: the CSV, its sidecar and its journal."""
    from datetime import datetime

    from metrideck.datalog.definition import LogDefinition, ReadingRef
    from metrideck.datalog.writer import CsvLogWriter

    started = started or datetime(2026, 11, 18, 9, 30, 15)
    definition = LogDefinition(name=name, readings=(ReadingRef("hantek", "ch1.freq"),), interval_s=1.0)
    writer = CsvLogWriter(folder, definition, {}, started=started, units={"hantek": {"ch1.freq": "Hz"}})
    ref = ReadingRef("hantek", "ch1.freq")
    for n in range(rows):
        writer.commit_row(started, float(n), {ref: 1.0})
    writer.close(stop_reason)
    if kind:                                    # a TrendPlot download says what it is
        sidecar = writer.sidecar_path
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        data["kind"] = kind
        sidecar.write_text(json.dumps(data), encoding="utf-8")
    return writer.csv_path


@pytest.mark.parametrize("started,shown", [
    ("2026-11-18T09:30:15", "2026-11-18 09:30:15"),          # an older sidecar: a bare wall time
    ("2026-11-18T09:30:15-05:00", "2026-11-18 09:30:15"),    # today's: the same face, and which offset it had
    ("2026-11-18T14:30:15+00:00", "2026-11-18 14:30:15"),
    ("not a time", ""),
])
def test_the_library_still_reads_a_start_time_that_never_said_its_offset(started, shown):
    """Logs written before the writers started saying which offset their wall time had are still listed, and
    still show the face they recorded: what changed is that two of them can now be put in order."""
    assert lt.log_time_label(started) == shown


def test_logs_are_listed_by_when_they_happened(rig):
    """`10:00+05:00` happened five hours before `09:00-05:00`, whatever the two faces say - so the listing
    compares instants, not the sidecar's text. A sidecar that never gave an offset is read as this machine's
    own clock, which is the only claim a bare face ever made, and one that gives no readable time at all is
    left to sort last instead of stopping the listing."""
    later = write_log(rig.cfg.logs_dir, "Earlier face, later instant", 2,
                      started=datetime.fromisoformat("2026-11-18T09:00:00-05:00"))
    earlier = write_log(rig.cfg.logs_dir, "Later face, earlier instant", 2,
                        started=datetime.fromisoformat("2026-11-18T10:00:00+05:00"))
    legacy = write_log(rig.cfg.logs_dir, "Never said", 2, started=datetime(2026, 11, 18, 9, 30, 15))
    rig.tab.refresh()

    t = rig.tab.logs_table
    listed = [t.item(r, 1).text() for r in range(t.rowCount())]
    assert set(listed) == {"Earlier face, later instant", "Later face, earlier instant", "Never said"}
    # the two that said: the one whose face reads earlier is the one that happened later
    first, second = listed.index("Earlier face, later instant"), listed.index("Later face, earlier instant")
    assert first < second
    assert t.item(first, 0).data(Qt.UserRole) == str(later)
    assert t.item(second, 0).data(Qt.UserRole) == str(earlier)
    assert lt.log_sort_key("2026-11-18T10:00:00+05:00") < lt.log_sort_key("2026-11-18T09:00:00-05:00")
    assert legacy.name.startswith("2026-11-18_093015")      # its bare face, read as this machine's clock


def test_one_impossible_date_does_not_take_the_log_listing_down(rig, monkeypatch):
    """A legacy sidecar can hold a date this platform cannot place: `9999-12-31T23:59:59` parses as a time,
    and asking Windows's clock what offset that face had refuses it - year 1 the same way, at the other
    end. One such file used to end the listing, so a folder with one old sidecar in it showed no logs at all.
    An unusable time sorts last, as an unreadable one already did, and the logs beside it are still listed.

    "Last" has to mean last, though. A log from before this machine's clock counts from zero has a negative
    instant, and a fallback of zero - the epoch - put every unreadable date ahead of it: a 1969 recording
    listed below a sidecar holding a date no clock can mean."""
    def _platform_rejects(iso: str) -> bool:
        try:
            datetime.fromisoformat(iso).astimezone().timestamp()
            return False
        except (OSError, OverflowError, ValueError):
            return True

    write_log(rig.cfg.logs_dir, "Ordinary", 2, started=datetime(2026, 11, 18, 9, 30, 15))
    write_log(rig.cfg.logs_dir, "Before the epoch", 2,
              started=datetime(1969, 12, 31, 0, 0, tzinfo=timezone.utc))
    for name, started in (
        ("Far future", "9999-12-31T23:59:59"),
        ("Year one", "0001-01-01T00:00:00"),
        ("Unreadable", "not a time"),
    ):
        path = write_log(rig.cfg.logs_dir, name, 2, started=datetime(2026, 11, 18, 9, 30, 15))
        sidecar = path.with_suffix(".json")
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        data["started"] = started                       # as a sidecar from an older program left it
        sidecar.write_text(json.dumps(data), encoding="utf-8")

    epoch = lt.log_sort_key("1969-12-31T00:00:00+00:00")
    assert epoch < lt.log_sort_key("2026-11-18T09:30:15"), "a pre-epoch instant did not sort before this one"
    assert lt.log_sort_key("not a time") < epoch, "an unreadable date sorted ahead of a valid one"

    rejects_future = _platform_rejects("9999-12-31T23:59:59")
    rejects_year1 = _platform_rejects("0001-01-01T00:00:00")
    if rejects_future:
        assert lt.log_sort_key("9999-12-31T23:59:59") == lt.log_sort_key("not a time")
    if rejects_year1:
        assert lt.log_sort_key("0001-01-01T00:00:00") == lt.log_sort_key("not a time")

    rig.tab.refresh()
    t = rig.tab.logs_table
    listed = [t.item(r, 1).text() for r in range(t.rowCount())]
    assert set(listed) == {"Ordinary", "Before the epoch", "Far future", "Year one", "Unreadable"}, \
        "one bad sidecar ended the whole listing"
    assert listed.index("Ordinary") < listed.index("Before the epoch")
    assert listed.index("Before the epoch") < listed.index("Unreadable"), \
        "a recording from before this clock counts from zero sorted after an unreadable date"
    if rejects_future and rejects_year1:
        assert listed[0] == "Ordinary", "the log with a date this machine cannot place sorted first"
        assert listed[1] == "Before the epoch", "a recording from before this clock counts from zero sorted last"
        assert set(listed[2:]) == {"Far future", "Year one", "Unreadable"}
    else:
        # On 64-bit POSIX where glibc accepts year 1 and year 9999, still verify OSError fallback directly.
        class _RefusingDatetime(datetime):
            def astimezone(self, tz=None):
                raise OSError("platform clock refused year")

        monkeypatch.setattr(lt, "datetime", _RefusingDatetime)
        assert lt.log_sort_key("9999-12-31T23:59:59") == float("-inf")


def test_a_logged_waveform_names_the_folder_its_log_is_really_in(rig):
    r"""`metrideck log --out D:\logs` writes the log where it was told, while the waveforms it saved still
    land in the captures folder: the row's tooltip has to name the folder that log is actually in, not the
    folder this desk happens to be configured with. The log's own path is saved with the capture, so the row
    still says where its log is on a machine that has no idea where the CLI put it."""
    elsewhere = rig.tmp / "cli-logs"
    elsewhere.mkdir()
    log_csv = elsewhere / "2026-11-18_093015_Bench log.csv"
    group = {"id": "2026-11-18_093015_Bench log", "started": "2026-11-18T09:30:15+00:00",
             "instruments": ["hantek"], "log": str(log_csv)}
    rig.win.library.save_capture(make_capture(), name="wave", settings={}, group=group)
    rig.tab.refresh()
    rig.win.lister.wait()

    t = rig.tab.captures_table
    note = t.item(0, lt.GROUP_COL).toolTip()
    assert "2026-11-18_093015_Bench log" in note, note
    assert str(elsewhere) in note, note
    assert str(rig.cfg.logs_dir) not in note, note


def test_a_logged_waveform_from_an_older_desk_is_still_listed(rig):
    """A capture saved before the log's path was written beside it: the row is still a logged waveform, and
    the best it can say is the folder this desk keeps its logs in - which is where those logs are."""
    group = {"id": "2026-11-18_093015_Bench log", "started": "2026-11-18T09:30:15+00:00",
             "instruments": ["hantek"]}
    rig.win.library.save_capture(make_capture(), name="wave", settings={}, group=group)
    rig.tab.refresh()
    rig.win.lister.wait()

    t = rig.tab.captures_table
    note = t.item(0, lt.GROUP_COL).toolTip()
    assert "Waveform logged with" in note and str(rig.cfg.logs_dir) in note, note


def test_a_logged_waveform_whose_log_was_named_relative_is_still_read(rig):
    """Captures saved before the path beside them was made absolute carry a folder name relative to a working
    directory nobody remembers standing in. Making the new ones absolute must not stop the Library reading
    the old ones: the row is still a logged waveform, and it says the folder the file names, which is the
    only place it has."""
    group = {"id": "2026-11-18_093015_Bench log", "started": "2026-11-18T09:30:15+00:00",
             "instruments": ["hantek"],
             "log": str(Path("run-output") / "2026-11-18_093015_Bench log.csv")}
    rig.win.library.save_capture(make_capture(), name="wave", settings={}, group=group)
    rig.tab.refresh()
    rig.win.lister.wait()

    t = rig.tab.captures_table
    note = t.item(0, lt.GROUP_COL).toolTip()
    assert "Waveform logged with" in note and "run-output" in note, note


def test_two_logs_that_share_a_stem_in_two_folders_are_not_one_group():
    r"""A log's group id is its file stem, and two runs - the CLI writing to `D:\logs`, the desk writing to
    its own folder - can claim the same stem for logs that started in the same second. Their waveforms are
    not one run's, and the listing that keeps a group's rows together must not interleave them. A record
    written before the log's path was kept still groups by its stem, as it always did."""
    def row(stem, log=None):
        group = {"id": stem, "started": "2026-11-18T09:30:15+00:00", "instruments": ["hantek"]}
        if log is not None:
            group["log"] = log
        return SimpleNamespace(group=group, created_epoch_seconds=1.0)

    stem = "2026-11-18_093015_Bench log"
    desk, cli = row(stem, f"C:/logs/desk/{stem}.csv"), row(stem, f"D:/logs/{stem}.csv")
    assert lt._group_key(desk) != lt._group_key(cli)
    old_desk, old_cli = row(stem), row(stem)
    assert lt._group_key(old_desk) == lt._group_key(old_cli)                 # nothing to tell them apart


def test_inferred_member_sorts_with_its_group():
    """A bare record whose group was only inferred (a hint, nothing stored) still sorts with that group."""
    group = {"id": "0f2c1a5b7d3e4f60a1b2c3d4e5f60718", "started": "2026-11-18T09:30:00+00:00",
             "instruments": ["hantek"]}
    saved = SimpleNamespace(group=dict(group), hint_group=None, created_epoch_seconds=5.0)
    inferred = SimpleNamespace(group=None, hint_group=dict(group), created_epoch_seconds=5.0)
    plain = SimpleNamespace(group=None, hint_group=None, created_epoch_seconds=5.0)
    assert lt._group_key(inferred) == lt._group_key(saved)
    assert lt._group_key(plain) != lt._group_key(saved)


def test_library_lists_gui_and_cli_logs(rig):
    """Every log in the logs folder is listed, whoever wrote it - the desk's Log tab, the CLI, a TrendPlot
    download - and a log that never reached a row is listed too."""
    gui = write_log(rig.cfg.logs_dir, "GUI log", 3)
    write_log(rig.cfg.logs_dir, "CLI log", 5)
    write_log(rig.cfg.logs_dir, "TrendPlot", 0, kind="trendplot")
    rig.tab.refresh()

    t = rig.tab.logs_table
    by_name = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    assert set(by_name) == {"GUI log", "CLI log", "TrendPlot"}
    assert t.item(by_name["GUI log"], 2).text() == "3"
    assert t.item(by_name["CLI log"], 2).text() == "5"
    assert t.item(by_name["TrendPlot"], 2).text() == "0"        # no rows, still a log
    assert t.item(by_name["GUI log"], 0).text().startswith("2026-11-18 09:30")
    assert t.item(by_name["GUI log"], 0).data(Qt.UserRole) == str(gui)
    assert "hantek" in t.item(by_name["GUI log"], 3).text()


@pytest.mark.parametrize("damage", [
    {"definition": "not a definition"},              # truthy, and there is no `.get` to ask it for readings
    {"definition": {"readings": "ch1.freq"}},        # a definition whose readings are not a list
    {"instruments": ["hantek"]},                     # recorded as a list, not a table
    {"rows": "three"},
    {"started": None},
    {"stop_reason": 3},
])
def test_a_damaged_sidecar_does_not_take_the_log_list_down_with_it(rig, damage):
    """A sidecar with a part of it in the wrong shape is left out of the Logs table rather than rendered:
    one half-written, edited or old-fashioned file must not leave the listing empty (or raise) for every
    good log beside it - a runner's log, a zero-row log and a TrendPlot download all still listed."""
    good = write_log(rig.cfg.logs_dir, "Good log", 3, started=datetime(2026, 11, 18, 9, 30, 15))
    write_log(rig.cfg.logs_dir, "Zero rows", 0, started=datetime(2026, 11, 18, 9, 31, 15))
    trend = write_log(rig.cfg.logs_dir, "TrendPlot", 0, kind="trendplot",
                      started=datetime(2026, 11, 18, 9, 32, 15))
    broken = write_log(rig.cfg.logs_dir, "Broken log", 2, started=datetime(2026, 11, 18, 9, 33, 15))
    sidecar = broken.with_suffix(".json")
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data.update(damage)
    sidecar.write_text(json.dumps(data), encoding="utf-8")

    rig.tab.refresh()                                # and the listing survives it
    t = rig.tab.logs_table
    by_name = {t.item(r, 1).text(): r for r in range(t.rowCount())}
    assert set(by_name) == {"TrendPlot", "Zero rows", "Good log"}
    assert [t.item(r, 1).text() for r in range(t.rowCount())] == ["TrendPlot", "Zero rows", "Good log"]
    assert t.item(by_name["Good log"], 2).text() == "3"
    assert t.item(by_name["Zero rows"], 2).text() == "0"
    assert t.item(by_name["Good log"], 0).data(Qt.UserRole) == str(good)
    assert t.item(by_name["TrendPlot"], 0).data(Qt.UserRole) == str(trend)
    assert t.item(by_name["Good log"], 4).text() == "stopped"


def test_logs_follow_the_configured_logs_folder(rig):
    """The folder is the desk's `logs_dir`, so a CLI that was pointed at another one is listed as well."""
    elsewhere = rig.tmp / "my logs"
    write_log(elsewhere, "Elsewhere log", 2)
    rig.cfg.logs_dir = elsewhere
    rig.tab.refresh()
    t = rig.tab.logs_table
    assert [t.item(r, 1).text() for r in range(t.rowCount())] == ["Elsewhere log"]


def test_a_finished_log_is_listed_without_waiting_for_the_next_refresh(rig, qtbot):
    """The Log tab's log finishing is a refresh of its own: the person who started it sees it land."""
    from .test_log_tab import StubLogWorker

    stub = StubLogWorker()
    rig.win.log_worker = stub
    rig.win.log_tab.use_worker(stub)
    rig.tab.refresh()                                # the log folder, as it stands, is empty
    write_log(rig.cfg.logs_dir, "Just finished", 4)
    assert rig.tab.logs_table.rowCount() == 0
    stub.finished.emit("stopped")
    qtbot.waitUntil(lambda: rig.tab.logs_table.rowCount() == 1, timeout=5_000)


def test_a_log_waveform_says_which_log_it_came_from(rig):
    """A waveform a log saved belongs to that log's group, which has no bench manifest of its own: its
    Group column names the log, not a Capture all."""
    stem = "2026-11-18_093015_Bench log"
    rig.win.library.save_capture(make_capture(), name="Bench log row 2 hantek", settings={},
                                 group={"id": stem, "started": "2026-11-18T09:30:15",
                                        "instruments": ["hantek"]})
    rig.tab.refresh()
    rig.win.lister.wait()
    t = rig.tab.captures_table
    assert t.item(0, lt.GROUP_COL).text() == f"Log {stem}"
    assert stem in t.item(0, lt.GROUP_COL).toolTip()


def test_timebase_from_hantek_or_fluke_setting():
    assert lt._timebase({":TIMebase:SCALe": "0.005"}) == pytest.approx(0.005)
    assert lt._timebase({"Timebase": "500 µs/div"}) == pytest.approx(500e-6)
    assert lt._timebase({"Timebase": "2 ms/div"}) == pytest.approx(2e-3)
    assert lt._timebase({"Timebase": "garbage"}) is None
    assert lt._timebase({}) is None


def test_library_header_says_timebase():
    assert lt.CAPTURE_HEADERS[4] == "Timebase"


# ---- LCR sweeps and batches --------------------------------------------------------------------------------
def test_lcr_sweeps_and_batches_are_listed(rig, monkeypatch):
    """They were saved "to Library", and the Library did not show them."""
    from metrideck.instruments.openlcr import BatchSpec, CapacitorDut, FakeLCRLink, OpenLCR

    shown = []
    monkeypatch.setattr(lt, "show_in_folder", lambda path: shown.append(path))
    rig.tab.refresh()
    assert rig.tab.lcr_table.isHidden() and rig.tab.lcr_label.isHidden()

    library, lcr = rig.win.library, OpenLCR(FakeLCRLink(CapacitorDut(100e-6, esr_ohm=0.25)))
    session = lcr.batch_session(BatchSpec(nominal=100e-6, unit="F", tol_pct=10.0), name="Bag of 100 µF")
    session.record_manual(label="C1")
    batch = library.save_lcr_batch(session.result(), notes="from the drawer")
    sweep = library.save_lcr_sweep(lcr.sweep([100, 1000, 10000], name="One of them"))
    bad = library.save_lcr_sweep(lcr.sweep([100], name="Cut off"))
    bad.path.write_text("{", encoding="utf-8")
    rig.win.meters_page.sweep_saved.emit(sweep)                 # as the page of the meter says it
    t = rig.tab.lcr_table
    assert not t.isHidden() and not rig.tab.lcr_label.isHidden()
    rows = {t.item(r, 0).data(lt.Qt.UserRole).path: [t.item(r, c).text() for c in range(t.columnCount())]
            for r in range(t.rowCount())}
    assert set(rows) == {batch.path, sweep.path, bad.path}
    assert rows[sweep.path][1:3] == ["One of them", "Sweep"] and rows[sweep.path][3].startswith("3 points, ")
    assert rows[batch.path][1:] == ["Bag of 100 µF", "Batch", "1 part: 1 PASS, 0 FAIL", "from the drawer"]
    assert rows[bad.path][3] == "Damaged"
    assert rows[sweep.path][0] == f"{lt.datetime.fromtimestamp(sweep.created.timestamp()):%Y-%m-%d %H:%M:%S}"   # not UTC

    row = next(r for r in range(3) if t.item(r, 0).data(lt.Qt.UserRole).path == batch.path)
    t.cellDoubleClicked.emit(row, 0)                            # nothing is selected yet
    assert shown == []
    t.selectRow(row)
    t.cellDoubleClicked.emit(row, 0)
    assert shown == [batch.csv_path]
    rig.tab.refresh()
    assert rig.tab._selected_lcr().path == batch.path           # and it stays selected
