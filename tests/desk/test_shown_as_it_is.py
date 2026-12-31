"""The desktop shows values in their own unit, and says what it could not read."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from metrideck.desk import demo
from metrideck.records import report
from metrideck.config import DeskConfig
from metrideck.records.library import Library
from metrideck.desk.meter_deck import MeterReadoutTile, MeterTileConfig
from metrideck.quantities import parse_typed
from metrideck.desk.report_tab import ReportTab
from metrideck.errors import DsoError
from metrideck.instruments.openlcr import OpenLCR
from metrideck.instruments.openlcr.fake import CapacitorDut, FakeLCRLink
from metrideck.instruments.openlcr.workflows import BatchSpec, SweepPoint
from metrideck.service import app as service_app, endpoint
from metrideck.service.client import RemoteTransport
from metrideck.service.launch import find_service
from metrideck.waveform import Capture, Trace


# ---- a meter's minimum, average and maximum ------------------------------------------------------------------------------
def _tile(qtbot) -> MeterReadoutTile:
    tile = MeterReadoutTile(MeterTileConfig("fluke123", "A.main"), "A")
    qtbot.addWidget(tile)
    return tile


def test_volts_and_ohms_have_no_common_minimum(qtbot):
    tile = _tile(qtbot)
    for volts in (1.0, 5.0):
        tile.update_reading(volts, unit="V")
    tile.update_reading(None)                                   # nothing for a moment: still the same quantity
    tile.update_reading(3.0, unit="V")
    assert (tile.sparkline.min_val, tile.sparkline.max_val) == (1.0, 5.0)
    tile.update_reading(1000.0, unit="Ohm")
    assert (tile.sparkline.min_val, tile.sparkline.avg_val, tile.sparkline.max_val) == (1000.0, 1000.0, 1000.0)


@pytest.mark.parametrize("mu", ["u", "\u00b5", "\u03bc"])
def test_micro_as_people_type_it(mu):
    assert parse_typed(f"5 {mu}V", "V") == pytest.approx(5e-6)


# ---- reports ---------------------------------------------------------------------------------------------------------------
openpyxl = pytest.importorskip("openpyxl")


def _cells(folder: Path) -> list[str]:
    book = openpyxl.load_workbook(next(folder.glob("*.xlsx")))
    return [str(c.value) for sheet in book for row in sheet.iter_rows() for c in row if c.value is not None]


def _export(tmp_path, records=(), **more) -> list[str]:
    return _cells(report.export_report(list(records), name="r", sections=report.selection({}), reports_dir=tmp_path / "reports",
                                       now=datetime(2026, 12, 28, 12, 0), **more))


def test_a_current_probe_is_in_amperes_in_the_report(tmp_path):
    trace = Trace(1, np.sin(np.arange(4000) / 100), 1e6, 0.5, 0.0, unit="A")
    record = Library(tmp_path / "caps").save_capture(
        Capture({1: trace}, True, datetime(2026, 12, 28)), name="inrush",
        settings={":CHANnel1:DISPlay": "1", ":CHANnel1:SCALe": "0.5", ":CHANnel1:OFFSet": "0.25"})
    cells = _export(tmp_path, [record])
    assert "500 mA/div" in cells and "500 mV/div" not in cells and "250 mV" not in cells


@pytest.fixture
def lcr():
    return OpenLCR(FakeLCRLink(CapacitorDut(100e-6, esr_ohm=0.25)))


def _mixed(lcr):
    """AUTO: C at low frequencies, L above the resonance."""
    from dataclasses import replace

    sweep = lcr.sweep([100, 1000, 10000, 100000], name="Resonance")
    last = replace(sweep.points[-1], param="L", value=2.5e-8, unit="H")
    return replace(sweep, points=(*sweep.points[:-1], last))


def test_farads_and_henries_are_told_apart(tmp_path, lcr):
    cells = _export(tmp_path, lcr_sweeps=[_mixed(lcr)])
    assert "Primary is" in cells and "C (F)" in cells and "L (H)" in cells
    assert "Primary is" not in _export(tmp_path / "2", lcr_sweeps=[lcr.sweep([100, 1000])])


def test_only_one_of_them_is_in_the_curve(qtbot, tmp_path, lcr):
    from metrideck.desk.openlcr_panel import OpenLcrPanel

    from .test_openlcr_panel import OPENLCR_CONFIG, _make_worker

    worker, _link = _make_worker()
    panel = OpenLcrPanel(OPENLCR_CONFIG, Library(tmp_path / "caps"), worker)
    qtbot.addWidget(panel)
    try:
        points: list[SweepPoint] = list(_mixed(lcr).points)
        panel._refresh_sweep_plot(points)
        x, _y = panel._primary_curve.getData()
        assert list(x) == pytest.approx([2, 3, 4]), "the axis is logarithmic"
        assert "C (F)" in panel.sweep_plot.getAxis("left").labelText
    finally:
        assert panel.shutdown() is True


# ---- damaged files ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def damaged(tmp_path, lcr):
    library = Library(tmp_path / "caps")
    session = lcr.batch_session(BatchSpec(nominal=100e-6, unit="F", tol_pct=10.0), name="Batch")
    session.record_manual(label="C1")
    good = library.save_lcr_sweep(lcr.sweep([100, 1000], name="Good"))
    records = [library.save_lcr_sweep(lcr.sweep([100, 1000], name="Bad sweep")), library.save_lcr_batch(session.result())]
    for record in records:
        record.path.write_text(record.path.read_text(encoding="utf-8")[:80], encoding="utf-8")
    return library, good


def test_a_damaged_measurement_is_in_the_list(damaged, qtbot, tmp_path):
    """It was left out, and nobody knew that there had been one."""
    library, good = damaged
    sweeps, batches = library.list_lcr_sweeps(), library.list_lcr_batches()
    assert {s.path == good.path: bool(s.error) for s in sweeps} == {True: False, False: True}
    assert len(batches) == 1 and "cannot be read" in batches[0].error
    tab = ReportTab(library, DeskConfig(path=tmp_path / "c.json", captures_dir=library.dir, reports_dir=tmp_path / "r",
                                        logs_dir=tmp_path / "l"), lambda: None)
    qtbot.addWidget(tab)
    tab.refresh()
    tab.lister.wait()
    labels = [tab.lcr_list.item(i).text() for i in range(tab.lcr_list.count())]
    assert len(labels) == 3 and sum("[Damaged]" in label for label in labels) == 2


def test_a_report_says_what_is_not_in_it(damaged, tmp_path):
    library, _good = damaged
    cells = _export(tmp_path, lcr_sweeps=library.list_lcr_sweeps(), lcr_batches=library.list_lcr_batches())
    assert sum(cell.startswith("NOT IN THIS REPORT") for cell in cells) == 2
    assert "Good" in cells


# ---- the demo ----------------------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def own_demo(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")


def test_the_demo_does_not_start_beside_another_service(monkeypatch):
    before = dict(os.environ)
    monkeypatch.setattr(endpoint, "try_lock_file", lambda _lock: False)
    with pytest.raises(DsoError, match="another service is running"), demo.session():
        pytest.fail("it has started")
    assert dict(os.environ) == before


def test_once_the_demos_service_is_stopped_another_may_start(qtbot):
    with demo.session():
        folder = Path(os.environ["METRIDECK_SERVICE_DIR"])
        assert not service_app._over(folder)
        RemoteTransport.connect(find_service(), name="stop", kind="gui").shutdown(True)
        qtbot.waitUntil(lambda: service_app._over(folder), timeout=5000)


def test_open_parts_do_not_lower_the_yield(tmp_path, lcr):
    """Nothing was in the fixture: that is no bad part."""
    from dataclasses import replace

    session = lcr.batch_session(BatchSpec(nominal=100e-6, unit="F", tol_pct=10.0), name="Batch")
    session.record_manual(label="C1")
    row = session.result().rows[0]
    rows = tuple(replace(row, part_number=i + 1, verdict=v) for i, v in enumerate(("PASS", "PASS", "PASS", "FAIL", "OPEN")))
    cells = _export(tmp_path, lcr_batches=[replace(session.result(), rows=rows)])
    assert [c for c in cells if "3 PASS, 1 FAIL, 1 OPEN (yield 75.0%)" in c]
