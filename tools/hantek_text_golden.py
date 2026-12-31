"""Writes tests/desk/golden_hantek_task5.txt: what a Hantek capture's text looked like before Task 5.

Run this from the commit you want to freeze (the golden in the tree was written at 8ac9316, the base of
Task 5 "Desk: units, A/B labels and envelopes..."). tests/desk/test_plot.py::test_hantek_text_unchanged
compares MetriDeck's plot text, per-channel CSV file and report workbook text with it, so plan 3's A1
rule - everything about a Hantek capture is unchanged - is checked against the old output, not against
the new code. Regenerate only if the owner agrees the wording may change.

    set QT_QPA_PLATFORM=offscreen
    python tools/hantek_text_golden.py
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

import openpyxl  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from metrideck.records import report  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk.plot import WaveformView, capture_title  # noqa: E402

from desk.conftest import make_capture  # noqa: E402  (the capture the desk tests use)

OUT = ROOT / "tests" / "desk" / "golden_hantek_task5.txt"
NOW = datetime(2026, 11, 18, 14, 32)
SETTINGS = {":CHANnel1:SCALe": "2", ":CHANnel1:COUPling": "DC", ":CHANnel2:SCALe": "0.5",
            ":TIMebase:SCALe": "0.0005", ":TRIGger:EDGe:SOURce": "CHANnel1", ":TRIGger:EDGe:LEVel": "2.5",
            ":TRIGger:EDGe:SLOPe": "RISe", ":TRIGger:MODE": "EDGE", ":TRIGger:SWEep": "AUTO",
            ":DDS:FREQ": "1000", ":DDS:TYPE": "SQUare", ":DDS:SWITch": "1"}

HEAD = ("# A Hantek capture's text exactly as MetriDeck wrote it at 8ac9316, before Task 5 (units, A/B\n"
        "# labels and envelopes). test_hantek_text_unchanged compares today's output with this: regenerate\n"
        "# with tools/hantek_text_golden.py only if the owner agrees the wording may change.")


def main() -> None:
    app = QApplication.instance() or QApplication([])     # noqa: F841 (Qt needs one)
    work = Path(os.environ.get("TEMP", "/tmp")) / "hantek_text_golden"
    shutil.rmtree(work, ignore_errors=True)               # a fresh library: the capture name has no "_2"
    work.mkdir(parents=True)

    cap = make_capture()
    view = WaveformView()
    view.set_info(capture_title("bench", cap), SETTINGS)
    view.show_capture(cap)
    plot = "\n".join(f"{k}={v}" for k, v in (
        ("left", view.plot.getAxis("left").labelText),
        ("right", view.plot.getAxis("right").labelText),
        ("bottom", view.plot.getAxis("bottom").labelText),
        ("title", view.title()),
        ("curves", ", ".join(c.name() for c in view.curves.values())),
        ("readout", " | ".join(view.readout_text().splitlines()))))

    lib = Library(work / "caps")
    rec = lib.save_capture(cap, name="run", notes="first", settings=SETTINGS)
    csv = work / "ch1.csv"
    report.write_trace_csv(csv, rec.load_capture().channel(1))
    raw = csv.read_bytes()
    trace_csv = "\n".join([f"first3={raw[:3].hex()}", f"bytes={len(raw)}",
                           *raw.decode("ascii").splitlines()[:3]])

    folder = report.export_report([rec], name="bench run", sections=report.selection({}),
                                  reports_dir=work / "rep", now=NOW)
    xlsx = next(folder.glob("*.xlsx"))
    wb = openpyxl.load_workbook(xlsx)
    summary = "\n".join(str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value is not None)
    labels = "\n".join(str(c.value) for c in wb["Chart data"][1] if c.value is not None)
    with zipfile.ZipFile(xlsx) as z:
        charts = [(name, re.findall(r"<a:t>(.*?)</a:t>", z.read(name).decode("utf-8")))
                  for name in sorted(z.namelist())
                  if name.startswith("xl/charts/chart") and name.endswith(".xml")]
    axes = "\n".join("\n".join([name, *texts]) for name, texts in charts)

    blocks = [("", HEAD), ("plot", plot), ("trace-csv", trace_csv), ("report-summary", summary),
              ("chart-data-labels", labels), ("chart-axes", axes)]
    OUT.write_text("\n\n".join((body if not name else f"[{name}]\n{body}") for name, body in blocks) + "\n",
                   "utf-8", newline="\n")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
