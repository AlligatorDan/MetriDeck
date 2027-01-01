"""Report tab (Qt offscreen)."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from metrideck.desk import report_tab as rt  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.records.report import SECTIONS  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import GREEN, StubWorker  # noqa: E402


class Rig:
    def __init__(self, qtbot, tmp_path):
        self.cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                              reports_dir=tmp_path / "reports")
        self.win = MainWindow(self.cfg, StubWorker())
        qtbot.addWidget(self.win)
        self.win.worker.status_changed.emit(GREEN)
        self.tab, self.qtbot = self.win.report_tab, qtbot

    def save(self, name="cap"):
        rec = self.win.library.save_capture(make_capture(), name=name, settings={})
        self.tab.refresh()
        self.win.lister.wait()                  # the listing runs in the background
        return rec

    def check(self, row, on=True):
        self.tab.capture_list.item(row).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def export(self):
        self.tab.export_button.click()
        self.qtbot.waitUntil(lambda: not self.tab._tasks)


@pytest.fixture
def rig(qtbot, tmp_path):
    return Rig(qtbot, tmp_path)


def test_tab_installed(rig):
    assert rig.win.tabs.tabText(rig.win.tabs.indexOf(rig.tab)) == "Report"


def test_sections_default_and_remembered(rig, qtbot, tmp_path):
    ticks = {k: rig.tab.section_boxes[k].isChecked() for k in SECTIONS}
    assert ticks == {k: d for k, (_l, d) in SECTIONS.items()}
    rig.tab.section_boxes["histogram_chart"].setChecked(True)
    rig.tab.section_boxes["details"].setChecked(False)
    assert rig.cfg.report_sections["histogram_chart"] is True and rig.cfg.report_sections["details"] is False
    assert DeskConfig.load(tmp_path / "cfg.json").report_sections == rig.cfg.report_sections
    again = rt.ReportTab(rig.win.library, rig.cfg, lambda: None)
    qtbot.addWidget(again)
    assert again.section_boxes["histogram_chart"].isChecked() and not again.section_boxes["details"].isChecked()


def test_no_capture_selected_disables_export(rig):
    assert not rig.tab.export_button.isEnabled()
    rig.save()
    assert not rig.tab.export_button.isEnabled()         # listed, not ticked
    rig.check(0)
    assert rig.tab.export_button.isEnabled()
    rig.tab.name_edit.setText("   ")
    assert not rig.tab.export_button.isEnabled()
    rig.tab.name_edit.setText("r")
    rig.check(0, False)
    assert not rig.tab.export_button.isEnabled()


def test_current_capture_prechecked_on_first_show(rig):
    a = rig.save("a")
    rig.win.current_record = a
    rig.save("b")
    rig.win.tabs.setCurrentWidget(rig.tab)
    rig.win.lister.wait()
    rig.win.show()
    rig.win.lister.wait()
    checked = [rig.tab.capture_list.item(i).checkState() == Qt.Checked for i in range(2)]
    assert sorted(checked) == [False, True]
    assert rig.tab.capture_list.item(0).text().find("b") >= 0       # newest first
    assert checked[1] is True and checked[0] is False               # "a" (current) is the checked one


def test_current_capture_prechecked_when_window_was_shown_on_another_tab(rig):
    """Qt delivers showEvent to a hidden tab page when the window first shows (found on hardware)."""
    rig.win.show()
    rig.win.lister.wait()
    rec = rig.save("a")
    rig.win.current_record = rec
    rig.win.tabs.setCurrentWidget(rig.tab)
    rig.win.lister.wait()
    assert [r.npz for r in rig.tab._checked()] == [rec.npz]
    rig.tab.capture_list.item(0).setCheckState(Qt.Unchecked)
    rig.win.tabs.setCurrentIndex(0)
    rig.win.lister.wait()
    rig.win.tabs.setCurrentWidget(rig.tab)                                 # same current capture: the user's choice stays
    rig.win.lister.wait()
    assert rig.tab._checked() == []


def test_errored_record_disabled(rig):
    rec = rig.save("good")
    rec.npz.with_suffix(".json").unlink()
    rec.npz.write_bytes(b"not an npz")
    rig.tab.refresh()
    rig.win.lister.wait()
    it = rig.tab.capture_list.item(0)
    assert not (it.flags() & Qt.ItemIsEnabled) and it.toolTip()


# ---- a whole Capture all group -------------------------------------------------------------------

GROUP = {"id": "12cd34ef56ab78cd90ab12cd34ef56ab", "started": "2026-11-18T09:30:00",
         "instruments": ["hantek", "fluke123"]}


def _group_rig(rig):
    from dataclasses import replace
    from datetime import datetime

    library = rig.win.library
    first = library.save_capture(make_capture(), name="scope member", settings={}, group=GROUP)
    second = library.save_capture(replace(make_capture(), timestamp=datetime(2026, 11, 18, 9, 31)),
                                  name="meter member", settings={}, group=GROUP)
    alone = library.save_capture(replace(make_capture(), timestamp=datetime(2026, 11, 18, 9, 32)),
                                 name="in between", settings={})
    rig.tab.refresh()
    rig.win.lister.wait()
    rows = {rig.tab.capture_list.item(i).data(Qt.UserRole).name: i
            for i in range(rig.tab.capture_list.count())}
    return rows, (first, second, alone)


def test_add_whole_group_ticks_every_member_of_the_group(rig):
    """One click takes the picked capture's whole group into the report; its own tick is not enough."""
    rows, (first, second, alone) = _group_rig(rig)
    assert rig.tab.group_button is not None
    rig.tab.capture_list.setCurrentRow(rows["in between"])
    assert not rig.tab.group_button.isEnabled()               # nothing grouped to add
    rig.tab.capture_list.setCurrentRow(rows["meter member"])
    assert rig.tab.group_button.isEnabled()
    rig.tab.group_button.click()
    assert {r.npz for r in rig.tab._checked()} == {first.npz, second.npz}
    assert alone.npz not in {r.npz for r in rig.tab._checked()}
    assert rig.tab.export_button.isEnabled()                  # and the report can be written from here


def test_add_whole_group_leaves_a_ungrouped_picking_itself_out(rig):
    """`add_group` on a capture with no group adds that one capture, which is all its group is."""
    rows, (_first, _second, alone) = _group_rig(rig)
    rig.tab.capture_list.setCurrentRow(rows["in between"])
    rig.tab.add_group(alone)
    assert [r.npz for r in rig.tab._checked()] == [alone.npz]


def test_export_runs_and_enables_buttons(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(rt.os, "startfile", lambda p: calls.append(str(p)), raising=False)
    rig.save()
    rig.check(0)
    rig.tab.name_edit.setText("my run")
    assert not rig.tab.open_button.isEnabled() and not rig.tab.folder_button.isEnabled()
    rig.export()
    folder = next(rig.cfg.reports_dir.iterdir())
    assert (folder / "my run.xlsx").exists()
    assert str(folder) in rig.tab.status_label.text() and rig.tab.status_label.text().startswith("Report saved to")
    assert rig.tab.export_button.isEnabled() and not rig.tab.progress.isVisible()
    assert rig.tab.open_button.isEnabled() and rig.tab.folder_button.isEnabled()
    rig.tab.open_button.click()
    rig.tab.folder_button.click()
    assert calls == [str(folder / "my run.xlsx"), str(folder)]


def test_export_busy_state(rig, monkeypatch):
    import threading
    gate = threading.Event()
    real = rt.export_report
    monkeypatch.setattr(rt, "export_report", lambda *a, **k: (gate.wait(5), real(*a, **k))[1])
    rig.save()
    rig.check(0)
    rig.tab.export_button.click()
    assert not rig.tab.export_button.isEnabled() and rig.tab.status_label.text() == "Exporting…"
    assert not rig.tab.progress.isHidden()
    gate.set()
    rig.qtbot.waitUntil(lambda: not rig.tab._tasks)
    assert rig.tab.progress.isHidden()


def test_export_error_shows_message(rig, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: shown.append(a[2]))

    def boom(*a, **k):
        raise PermissionError("Cannot write C:/x/r.xlsx: denied. Is it open in Excel?")
    monkeypatch.setattr(rt, "export_report", boom)
    rig.save()
    rig.check(0)
    rig.export()
    assert len(shown) == 1 and "C:/x/r.xlsx" in shown[0]
    assert not rig.tab.open_button.isEnabled() and not rig.tab.folder_button.isEnabled()
    assert rig.tab.export_button.isEnabled()

    monkeypatch.setattr(rt, "export_report", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad")))
    rig.export()
    assert shown[1] == "ValueError: bad"


def test_refreshes_on_capture_saved_and_keeps_checks(rig):
    a = rig.save("a")
    rig.check(0)
    rig.win.capture_tab.capture_saved.emit(rig.win.library.save_capture(make_capture(), name="b", settings={}))
    rig.win.lister.wait()
    assert rig.tab.capture_list.count() == 2
    checked = [i for i in range(2) if rig.tab.capture_list.item(i).checkState() == Qt.Checked]
    assert len(checked) == 1 and rig.tab.capture_list.item(checked[0]).data(Qt.UserRole).npz == a.npz


def test_current_capture_prechecked_when_the_listing_arrives_after_the_switch(rig, monkeypatch):
    """Switch to Report while a (slow) listing is still running: the capture is ticked once it lands."""
    import threading
    rig.win.show()
    rec = rig.save("a")
    rig.win.current_record = rec
    gate, entered = threading.Event(), threading.Event()
    real = rig.win.library.list_captures

    def slow():
        entered.set()
        gate.wait(10)
        return real()
    monkeypatch.setattr(rig.win.library, "list_captures", slow)
    rig.win.lister.refresh()
    rig.qtbot.waitUntil(entered.is_set)
    rig.win.tabs.setCurrentWidget(rig.tab)                                 # nothing listed yet for this switch
    assert rig.tab.capture_list.count() == 1                        # the old list; the new one is in flight
    gate.set()
    rig.win.lister.wait()
    rig.qtbot.waitUntil(lambda: [r.npz for r in rig.tab._checked()] == [rec.npz])


def test_report_tab_lists_math_ids_and_counts_their_charts(rig):
    rig.win.library.save_capture(make_capture(), name="with_math", settings={}, math=[
        {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}},
        {"id": "M2", "expr": {"op": "neg", "args": [{"ch": 3}]}},  # CH3 not in capture -> excluded
    ])
    rig.tab.refresh()
    rig.win.lister.wait()
    row_text = rig.tab.capture_list.item(0).text()
    assert "CH1, CH2, M1" in row_text and "M2" not in row_text
    rig.tab.capture_list.item(0).setCheckState(Qt.Checked)
    # 2 input channels + M1 = 3 waveform charts (overlay unchecked by default -> 3, checked -> 4)
    assert "3 charts" in rig.tab.summary_label.text()
    rig.tab.section_boxes["waveform_overlay"].setChecked(True)
    assert "4 charts" in rig.tab.summary_label.text()


def test_whole_group_excludes_a_row_whose_group_is_only_a_hint(rig):
    """A bare capture a legacy manifest names is shown as part of the group (a hint); the whole-group button
    still takes only the group's real members, and a same-name replacement a fingerprint rejects is no hint."""
    from dataclasses import replace as _replace

    from metrideck.records.library import capture_fingerprint

    library = rig.win.library
    member = library.save_capture(make_capture(), name="scope member", settings={}, group=GROUP)
    make_capture().save(library.dir / "hinted.npz")                      # bare; the legacy entry names it
    gone = make_capture()
    tmp = library.dir.parent / "away.npz"
    gone.save(tmp)
    library.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                      captured={"hantek": "hinted.npz", "fluke123": "gone.npz"},
                                      captured_fp={"fluke123": capture_fingerprint(tmp, gone.timestamp)}))
    tmp.unlink()
    _replace(gone, traces={ch: _replace(t, volts=t.volts + 0.5) for ch, t in gone.traces.items()}).save(
        library.dir / "gone.npz")                                        # the unrelated replacement
    rig.tab.refresh()
    rig.win.lister.wait()
    recs = {rig.tab.capture_list.item(i).data(Qt.UserRole).npz.name:
            rig.tab.capture_list.item(i).data(Qt.UserRole) for i in range(rig.tab.capture_list.count())}
    assert recs["hinted.npz"].hint_group is not None and recs["hinted.npz"].group is None   # a hint only
    assert recs["gone.npz"].hint_group is None
    rig.tab.add_group(member)
    assert [r.npz for r in rig.tab._checked()] == [member.npz]


def test_ctrl_e_from_another_tab_exports_what_the_list_then_shows(rig, monkeypatch):
    rig.save("board A")
    rig.check(0)
    b = rig.win.library.save_capture(make_capture(), name="board B", settings={})
    rig.win.current_record = b                       # saved while the Report tab is not in front
    exported = []
    monkeypatch.setattr(rt, "export_report", lambda records, *, reports_dir, **kw: (
        exported.append(sorted(r.name for r in records)) or reports_dir))
    rig.win._export()                                # Ctrl+E: the list is read in the background first
    rig.win.lister.wait()
    rig.qtbot.waitUntil(lambda: not rig.tab._tasks)
    assert exported == [["board A", "board B"]]
