"""Generate MetriDeck's ~25-second overview walkthrough GIF into docs/images, offscreen from demo mode, and two of its scenes
as pictures of their own.

    set QT_QPA_PLATFORM=offscreen
    python tools/make_demo_gif.py [--dump-frames path/to/dir]

Uses the real `MainWindow` with `metrideck.desk.demo.session()` and `demo.install_controls(win)`
pointed at a temporary `METRIDECK_DEMO_DIR`, leaving user folders untouched.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

OUT_PATH = ROOT / "docs" / "images" / "metrideck-demo-walkthrough.gif"
CAPTURE_SHOT = "metrideck-demo-capture.png"     # the Waveforms tab with a capture
GLITCH_SHOT = "metrideck-demo-glitch.png"       # the Analyse tab, zoomed in on the pulse that was found
WIN_W, WIN_H = 1280, 800
SCALE_W, SCALE_H = 1040, 650
BANNER_H = 44

STEPS = (
    "1. Waveforms",
    "2. Meters & OpenLCR",
    "3. Import & Library",
    "4. Find 10 us Glitch",
    "5. Excel Report",
)


def _use_windows_fonts(app) -> None:
    """Register Windows UI and fixed-width fonts when running on Qt's offscreen platform."""
    from PySide6.QtGui import QFont, QFontDatabase

    if QFontDatabase.families():
        return
    fonts = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
    faces = (
        "segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf",
        "consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf",
    )
    added = [
        face for face in faces
        if (fonts / face).is_file() and QFontDatabase.addApplicationFont(str(fonts / face)) >= 0
    ]
    if not added:
        raise RuntimeError(f"offscreen Qt has no fonts and {fonts} gave none of {', '.join(faces)}")
    app.setFont(QFont("Segoe UI", 9))


def _load_pil_font(size: int, *, bold: bool = False):
    from PIL import ImageFont

    fonts = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
    candidates = ("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")
    for name in candidates:
        path = fonts / name
        if path.is_file():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _wait(app, fn, what: str, timeout_s: float = 45.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not fn():
        app.processEvents()
        if time.monotonic() > deadline:
            raise RuntimeError(f"timed out waiting for {what}")
        time.sleep(0.04)


def _pump(app, rounds: int = 8) -> None:
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.02)


def _panel_answered(panel) -> bool:
    return (
        bool(panel.setting_values())
        and any(panel.reading_values().values())
        and not panel.clock_label.text().endswith("not read yet")
        and panel.capture_ab_button.isEnabled()
        and panel.meter_button.isEnabled()
    )


def _grab_pil(widget):
    from PIL import Image
    from PySide6.QtGui import QImage

    pixmap = widget.grab()
    qimg = pixmap.toImage().convertToFormat(QImage.Format_RGBA8888)
    w, h = qimg.width(), qimg.height()
    ptr = qimg.constBits()
    img = Image.frombuffer("RGBA", (w, h), bytes(ptr), "raw", "RGBA", qimg.bytesPerLine(), 1)
    return img.convert("RGB")


def _compose_frame(widget, step_idx: int, caption: str):
    from PIL import Image, ImageDraw

    raw = _grab_pil(widget)
    scaled = raw.resize((SCALE_W, SCALE_H), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (SCALE_W, SCALE_H + BANNER_H), (18, 20, 26))
    canvas.paste(scaled, (0, 0))

    draw = ImageDraw.Draw(canvas)
    draw.line([(0, SCALE_H), (SCALE_W, SCALE_H)], fill=(48, 54, 68), width=1)

    font_step = _load_pil_font(12, bold=True)
    font_cap = _load_pil_font(12, bold=False)

    x = 12
    pill_y0 = SCALE_H + 8
    pill_y1 = SCALE_H + BANNER_H - 8
    for idx, label in enumerate(STEPS):
        bbox = draw.textbbox((0, 0), label, font=font_step)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pw = tw + 16
        if idx == step_idx:
            fill, outline, txt_col = (37, 99, 235), (96, 165, 250), (255, 255, 255)
        elif idx < step_idx:
            fill, outline, txt_col = (22, 68, 46), (52, 211, 153), (209, 250, 229)
        else:
            fill, outline, txt_col = (31, 36, 48), (58, 66, 84), (148, 163, 184)
        draw.rounded_rectangle([x, pill_y0, x + pw, pill_y1], radius=6, fill=fill, outline=outline, width=1)
        ty = pill_y0 + (pill_y1 - pill_y0 - th) // 2 - 1
        draw.text((x + 8, ty), label, font=font_step, fill=txt_col)
        x += pw + 6

    cap_bbox = draw.textbbox((0, 0), caption, font=font_cap)
    cap_w = cap_bbox[2] - cap_bbox[0]
    cap_h = cap_bbox[3] - cap_bbox[1]
    cap_x = max(x + 10, SCALE_W - cap_w - 14)
    cap_y = SCALE_H + (BANNER_H - cap_h) // 2 - 1
    draw.text((cap_x, cap_y), caption, font=font_cap, fill=(226, 232, 240))

    return canvas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render MetriDeck v0.3.0 overview walkthrough GIF.")
    parser.add_argument("--dump-frames", type=Path, default=None, help="Optional folder to save individual PNG frames.")
    args = parser.parse_args(argv)

    from PIL import Image
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QPushButton

    from metrideck.desk import demo
    from metrideck.desk.instruments_page import BENCH
    from metrideck.desk.window import MainWindow
    from metrideck.importers import build_tek_wfm003

    frames: list[Image.Image] = []
    durations_ms: list[int] = []

    def snap(widget, step_idx: int, caption: str, duration_ms: int) -> None:
        frame = _compose_frame(widget, step_idx, caption)
        frames.append(frame)
        durations_ms.append(duration_ms)
        if args.dump_frames is not None:
            args.dump_frames.mkdir(parents=True, exist_ok=True)
            frame.save(args.dump_frames / f"frame_{len(frames):02d}.png")

    with tempfile.TemporaryDirectory(prefix="metrideck-gif-") as temp:
        temp_path = Path(temp)
        root = temp_path / "demo"
        prev_demo_dir = os.environ.get("METRIDECK_DEMO_DIR")
        os.environ["METRIDECK_DEMO_DIR"] = str(root)
        try:
            with demo.session() as config:
                app = QApplication([sys.argv[0]])
                _use_windows_fonts(app)

                win = MainWindow(config)
                demo.install_controls(win)
                win.resize(WIN_W, WIN_H)
                win.show()

                _wait(app, lambda: win.desk_status.color() == "green", "demo service ready")
                _wait(
                    app,
                    lambda: win.capture_tab.settings_box.isEnabled() and win.capture_tab.capture_button.isEnabled(),
                    "initial Hantek settings",
                )
                _pump(app)

                # ---- Scene 1: Waveforms (Scope-First Canvas + All instruments Capture all) ----
                win.capture_tab.view.edit_math([{"id": "M1", "expr": {"op": "neg", "args": [{"ch": 1}]}}])
                win.capture_tab.capture_button.click()
                _wait(
                    app,
                    lambda: (
                        not win.capture_tab.capture_in_progress()
                        and bool(win.capture_tab.view.curves)
                        and "M1" in win.capture_tab.view.math_traces()
                        and bool(win.library.list_captures())
                    ),
                    "scope capture plotted with M1 math",
                )
                _pump(app)
                snap(win, 0, "Scope-First Canvas: CH1 + M1 math & quick stats", 2400)
                win.grab().save(str(OUT_PATH.parent / CAPTURE_SHOT))

                page = win.instruments_page
                page.select(BENCH)
                bench = page.bench_page
                bench.capture_button.click()
                _wait(app, lambda: not bench.running() and bench.manifest is not None, "Capture all to finish", timeout_s=90.0)
                scalar = {demo.SIMULATED_LCR.id, demo.SIMULATED_SUPPLY.id, demo.SIMULATED_LOAD.id}
                capturable = [ident for ident in bench.lanes if ident not in scalar]
                _wait(
                    app,
                    lambda: all(bench.lanes[ident].shown is not None for ident in capturable),
                    "all bench lanes populated",
                )
                _pump(app)
                snap(win, 0, "All instruments: parallel Capture all", 2300)

                # ---- Scene 2: Meters watch deck + Fluke 123 + OpenLCR sweep ----
                meters = win.meters_page
                win.tabs.setCurrentWidget(meters)
                meter_id = demo.SIMULATED_METER.id
                meters.select(meter_id)
                panel = meters.panels[meter_id]
                panel.refresh()
                _wait(app, lambda: _panel_answered(panel), "Fluke 123 panel to answer")
                if panel.waveform_view_button.text() == "Meter view":
                    panel.waveform_view_button.click()
                if demo.SIMULATED_199C.id in meters.panels:
                    f199 = meters.panels[demo.SIMULATED_199C.id]
                    f199.refresh()
                    _wait(app, lambda: any(f199.reading_values().values()), "Fluke 199C tile reading")
                lcr_id = demo.SIMULATED_LCR.id
                lcr_panel = meters.panels[lcr_id]
                lcr_panel.refresh_button.click()
                _wait(app, lambda: lcr_panel._last_reading is not None, "OpenLCR live reading")
                _pump(app)
                snap(win, 1, "Watch deck + Fluke 123 ScopeMeter", 2300)

                meters.select(lcr_id)
                lcr_panel.run_sweep_button.click()
                _wait(app, lambda: lcr_panel._last_sweep is not None, "OpenLCR frequency sweep")
                _pump(app)
                snap(win, 1, "OpenLCR 100 Hz - 100 kHz sweep", 2300)

                # ---- Scene 3: External Tektronix WFM#003 import into Library ----
                tek_file = temp_path / "Tek_3V3_Rail.wfm"
                t = np.arange(2000, dtype=np.float64) / 500_000.0
                v_rail = 3.3 + 0.18 * np.sin(2.0 * np.pi * 2500.0 * t) + 0.04 * np.sin(2.0 * np.pi * 15000.0 * t)
                tek_file.write_bytes(build_tek_wfm003(v_rail, srate=500_000.0, label="CH1"))

                win.tabs.setCurrentWidget(win.library_tab)
                before_count = len(win.library.list_captures())
                win.library_tab.import_path(tek_file)
                _wait(
                    app,
                    lambda: (
                        win.library_tab.import_button.isEnabled()
                        and len(win.library.list_captures()) > before_count
                    ),
                    "Tektronix WFM import into Library",
                )
                # Show the imported capture in Library (with Import... & Open capture... controls)
                win.tabs.setCurrentWidget(win.library_tab)
                win.library_tab.refresh()
                win.lister.wait()
                _pump(app, rounds=10)
                if win.library_tab.captures_table.rowCount() > 0:
                    win.library_tab.captures_table.selectRow(0)
                # Redact local temp/username path before capturing public README frame
                win.library_tab.folders_label.setText(
                    "Captures: Documents\\MetriDeck\\captures    "
                    "Logs: Documents\\MetriDeck\\logs    "
                    "Reports: Documents\\MetriDeck\\reports"
                )
                _pump(app)
                snap(win, 2, "Imported Tektronix .wfm into Library", 2400)

                # ---- Scene 4: Open glitch sample -> Analyse -> Find 10 us pulse -> Zoom ----
                glitch_btn = next(
                    (b for b in win.findChildren(QPushButton) if b.text() == "Open glitch sample"),
                    None,
                )
                assert glitch_btn is not None, "Open glitch sample toolbar button not found"
                glitch_btn.click()
                _wait(
                    app,
                    lambda: (
                        win.tabs.currentWidget() is win.analyse_tab
                        and win.analyse_tab.run_button.isEnabled()
                        and bool(win.analyse_tab.view.curves)
                        and not win.lister.busy()
                    ),
                    "Demo glitch loaded in Analyse",
                )
                _pump(app)
                snap(win, 3, "Demo glitch loaded in Analyse", 1800)

                analyse = win.analyse_tab
                analyse.select_tool("events")
                pulses_idx = analyse.kind_combo.findData("pulses")
                assert pulses_idx >= 0, "pulses event kind not found"
                analyse.kind_combo.setCurrentIndex(pulses_idx)
                analyse.fields["pulses"]["width_lt"].setText("20u")
                analyse.run_button.click()
                _wait(
                    app,
                    lambda: not analyse._tasks and analyse.table.rowCount() > 0,
                    "10 us pulse event detection",
                )
                _pump(app)
                snap(win, 3, "Found 10.0 us pulse glitch", 1700)

                analyse.table.selectRow(0)
                analyse._on_cell(0, 0)
                _pump(app, rounds=12)
                snap(win, 3, "Click event row -> zoom to 10 us pulse", 2200)
                win.grab().save(str(OUT_PATH.parent / GLITCH_SHOT))

                # ---- Scene 5: Report tab -> Export Excel workbook ----
                win.tabs.setCurrentWidget(win.report_tab)
                report = win.report_tab
                report.activated()
                _wait(app, lambda: report.capture_list.count() > 0, "Report capture list populated")
                found_glitch = False
                for row in range(report.capture_list.count()):
                    item = report.capture_list.item(row)
                    rec = item.data(Qt.UserRole)
                    is_glitch = rec is not None and rec.name == "Demo glitch"
                    item.setCheckState(Qt.Checked if is_glitch else Qt.Unchecked)
                    if is_glitch:
                        found_glitch = True
                assert found_glitch, "Demo glitch record not found in Report capture list"
                _wait(app, lambda: report.export_button.isEnabled(), "Report Export button enabled")
                _pump(app)
                snap(win, 4, "Select captures & sweeps for Report", 1700)

                report.export_button.click()
                _wait(
                    app,
                    lambda: (
                        not report._tasks
                        and report.open_button.isEnabled()
                        and "Report saved to" in report.status_label.text()
                    ),
                    "Excel report export completion",
                    timeout_s=60.0,
                )
                if report._folder is not None:
                    shown_path = f"Documents\\MetriDeck\\reports\\{report._folder.name}"
                    report.status_label.setText(f'Report saved to <a href="#">{shown_path}</a>')
                _pump(app)
                snap(win, 4, "Excel .xlsx workbook & CSVs exported", 2800)

                win.close()
        finally:
            if prev_demo_dir is None:
                os.environ.pop("METRIDECK_DEMO_DIR", None)
            else:
                os.environ["METRIDECK_DEMO_DIR"] = prev_demo_dir

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    paletted = [
        f.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        for f in frames
    ]
    paletted[0].save(
        OUT_PATH,
        save_all=True,
        append_images=paletted[1:],
        duration=durations_ms,
        loop=0,
        optimize=True,
    )
    total_s = sum(durations_ms) / 1000.0
    size_kb = OUT_PATH.stat().st_size / 1024.0
    print(
        f"Wrote {OUT_PATH.relative_to(ROOT)}: {paletted[0].width}x{paletted[0].height}, "
        f"{len(paletted)} frames, {total_s:.1f}s, {size_kb:.1f} KB ({size_kb / 1024.0:.2f} MB)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
