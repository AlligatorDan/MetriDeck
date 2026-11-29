from datetime import datetime, timedelta, timezone

import pytest

from hantek_dso2000 import Scope
from hantek_dso2000.desk.library import Library
from hantek_dso2000.waveform import Capture

from .conftest import make_capture


def test_new_capture_round_trips_with_its_timezone(tmp_path):
    with Scope.open(fake=True) as scope:
        cap = scope.capture()

    assert cap.timestamp.utcoffset() is not None
    lib = Library(tmp_path)
    saved = lib.save_capture(cap, name="aware", settings={})
    record, = lib.list_captures()
    assert record.created.isoformat() == cap.timestamp.isoformat()
    assert Capture.load(saved.npz).timestamp.isoformat() == cap.timestamp.isoformat()


def test_mixed_legacy_and_offset_captures_sort_by_instant(tmp_path):
    lib = Library(tmp_path)
    legacy = make_capture()
    saved = lib.save_capture(legacy, name="legacy", settings={})
    instant = legacy.timestamp.astimezone(timezone.utc)

    # Offsets deliberately make the older capture's wall time later than the newer one's.
    older = make_capture()
    older.timestamp = (instant - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=12)))
    older.save(tmp_path / "older.npz")
    newer = make_capture()
    newer.timestamp = (instant + timedelta(seconds=1)).astimezone(timezone(timedelta(hours=-12)))
    newer.save(tmp_path / "newer.npz")
    assert older.timestamp.replace(tzinfo=None) > newer.timestamp.replace(tzinfo=None)

    records = lib.list_captures()
    assert [r.name for r in records] == ["newer", "legacy", "older"]
    assert records[0].created.isoformat() == newer.timestamp.isoformat()
    assert records[1].created == legacy.timestamp
    assert Capture.load(saved.npz).timestamp == legacy.timestamp
    assert records[2].created.isoformat() == older.timestamp.isoformat()
    assert records[0].created_label.endswith("-12:00")


def test_legacy_dates_outside_platform_timestamp_range_can_still_be_listed(tmp_path):
    cap = make_capture()
    cap.timestamp = datetime(1900, 1, 1)
    cap.save(tmp_path / "legacy.npz")

    record, = Library(tmp_path).list_captures()
    assert record.created == cap.timestamp
    assert record.created_epoch_seconds < 0


def test_report_names_newest_checked_capture_with_mixed_dates(tmp_path, request):
    pytest.importorskip("PySide6")
    pytest.importorskip("pytestqt")
    from .test_report_tab import Rig

    rig = Rig(request.getfixturevalue("qtbot"), tmp_path)
    legacy = rig.win.library.save_capture(make_capture(), name="legacy", settings={})
    newer = make_capture()
    newer.timestamp = legacy.created.astimezone(timezone.utc) + timedelta(seconds=1)
    rig.win.library.save_capture(newer, name="newer", settings={})
    rig.tab.refresh()
    assert rig.win.lister.wait()

    rig.tab.all_button.click()
    assert rig.tab.name_edit.text() == "newer and 1 more"


def test_report_keeps_timezone_with_excel_datetime(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    pytest.importorskip("xlsxwriter")
    from hantek_dso2000.desk.report import export_report

    cap = make_capture()
    cap.timestamp = cap.timestamp.replace(tzinfo=timezone(timedelta(hours=-5)))
    record = Library(tmp_path / "captures").save_capture(cap, name="aware", settings={})
    folder = export_report([record], name="report", sections={}, reports_dir=tmp_path / "reports")
    workbook = openpyxl.load_workbook(folder / "report.xlsx")
    try:
        sheet = workbook["Summary"]
        label = next(cell for row in sheet.iter_rows() for cell in row if cell.value == "Captured")
        assert sheet.cell(label.row, label.column + 1).value == cap.timestamp.replace(tzinfo=None)
        assert sheet.cell(label.row, label.column + 2).value == "UTC-05:00"
    finally:
        workbook.close()
