"""Generate MetriDeck's ~28-second overview walkthrough GIF into docs/images, offscreen from demo mode, and two of its scenes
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
BANNER_H = 46

STEPS = (
    "1. Waveforms",
    "2. Meters",
    "3. Supplies",
    "4. I/O Boards",
    "5. Safe State",
    "6. Analyse & Report",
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
        "seguisym.ttf",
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


def _compose_frame(widget, step_idx: int, caption: str, *, overlay=None):
    from PIL import Image, ImageDraw, ImageFilter

    raw = _grab_pil(widget)
    if overlay is not None:
        base = raw.convert("RGBA")
        scrim = Image.new("RGBA", base.size, (10, 12, 18, 90))
        base = Image.alpha_composite(base, scrim)
        dlg = _grab_pil(overlay).convert("RGBA")
        dx = max(16, (base.width - dlg.width) // 2)
        dy = max(16, (base.height - dlg.height) // 2)
        shadow = Image.new("RGBA", base.size, (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow)
        sdraw.rounded_rectangle(
            [dx - 2, dy + 4, dx + dlg.width + 2, dy + dlg.height + 10],
            radius=10,
            fill=(0, 0, 0, 170),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(10))
        base = Image.alpha_composite(base, shadow)
        base.paste(dlg, (dx, dy), dlg)
        bdraw = ImageDraw.Draw(base)
        bdraw.rectangle([dx - 1, dy - 1, dx + dlg.width, dy + dlg.height], outline=(96, 112, 138, 220), width=1)
        raw = base.convert("RGB")
    scaled = raw.resize((SCALE_W, SCALE_H), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (SCALE_W, SCALE_H + BANNER_H), (18, 20, 26))
    canvas.paste(scaled, (0, 0))

    draw = ImageDraw.Draw(canvas)
    draw.line([(0, SCALE_H), (SCALE_W, SCALE_H)], fill=(48, 54, 68), width=1)

    font_step = _load_pil_font(11, bold=True)
    font_cap = _load_pil_font(12, bold=False)

    x = 12
    pill_y0 = SCALE_H + 9
    pill_y1 = SCALE_H + BANNER_H - 9
    for idx, label in enumerate(STEPS):
        bbox = draw.textbbox((0, 0), label, font=font_step)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pw = tw + 14
        if idx == step_idx:
            fill, outline, txt_col = (37, 99, 235), (96, 165, 250), (255, 255, 255)
        elif idx < step_idx:
            fill, outline, txt_col = (22, 68, 46), (52, 211, 153), (209, 250, 229)
        else:
            fill, outline, txt_col = (31, 36, 48), (58, 66, 84), (148, 163, 184)
        draw.rounded_rectangle([x, pill_y0, x + pw, pill_y1], radius=6, fill=fill, outline=outline, width=1)
        ty = pill_y0 + (pill_y1 - pill_y0 - th) // 2 - 1
        draw.text((x + 7, ty), label, font=font_step, fill=txt_col)
        x += pw + 5

    cap_bbox = draw.textbbox((0, 0), caption, font=font_cap)
    cap_w = cap_bbox[2] - cap_bbox[0]
    cap_h = cap_bbox[3] - cap_bbox[1]
    cap_x = SCALE_W - cap_w - 14
    if cap_x < x + 10:
        raise RuntimeError(f"Banner caption overflows pills ({cap_x} < {x + 10}): {caption!r}")
    cap_y = SCALE_H + (BANNER_H - cap_h) // 2 - 1
    draw.text((cap_x, cap_y), caption, font=font_cap, fill=(226, 232, 240))

    return canvas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render MetriDeck v0.5.0 overview walkthrough GIF.")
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

    def snap(widget, step_idx: int, caption: str, duration_ms: int, *, overlay=None) -> None:
        frame = _compose_frame(widget, step_idx, caption, overlay=overlay)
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
                snap(win, 0, "Scope-First Canvas: CH1 + M1 math", 2300)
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
                snap(win, 0, "All instruments: parallel Capture all", 2200)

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
                win.statusBar().clearMessage()
                _pump(app)
                snap(win, 1, "Watch deck + Fluke 123 ScopeMeter", 2200)

                meters.select(lcr_id)
                lcr_panel.run_sweep_button.click()
                _wait(app, lambda: lcr_panel._last_sweep is not None, "OpenLCR frequency sweep")
                _pump(app)
                snap(win, 1, "OpenLCR 100 Hz - 100 kHz sweep", 2100)

                # ---- Scene 3: Supplies & Loads tab (live PSU + DC electronic load) ----
                win.tabs.setCurrentWidget(win.supplies_page)
                psu = win.supplies_page.panels[demo.SIMULATED_SUPPLY.id]
                load = win.supplies_page.panels[demo.SIMULATED_LOAD.id]
                _wait(
                    app,
                    lambda: psu._psu_controls["CH1"]["toggle"].isEnabled() and load._load_toggle_btn.isEnabled(),
                    "supply and load ready",
                )
                psu._psu_controls["CH1"]["toggle"].click()
                load._load_toggle_btn.click()
                _wait(
                    app,
                    lambda: psu.outputs_left_on() == ["CH1 is ON"] and bool(load.outputs_left_on()),
                    "supply CH1 and load ON",
                )
                until = time.monotonic() + 2.2
                _wait(app, lambda: time.monotonic() > until, "supply & load readouts")
                win.statusBar().clearMessage()
                _pump(app)
                snap(win, 2, "Supplies & Loads: live PSU + DC load", 2500)

                # ---- Scene 4: I/O Boards (serial text fixture + Modbus RTU module & register inspector) ----
                io_page = win.io_page
                win.tabs.setCurrentWidget(io_page)
                io_page.select(demo.SIMULATED_FIXTURE.id)
                fixture = io_page.panels[demo.SIMULATED_FIXTURE.id]
                relay, fan = fixture.outputs["dut_power"], fixture.outputs["fan"]
                _wait(app, lambda: fixture.state()[0] == "green" and relay.may_send(), "fixture board connected")
                relay.sides["on"].click()
                _wait(app, lambda: relay.reading.text() == "on", "fixture relay on")
                fan.field.setText("55")
                fan._set()
                _wait(app, lambda: fan.reading.text().startswith("55"), "fixture fan set to 55%")
                fixture.terminal.field.setText("STATUS?")
                fixture.terminal.send_button.click()
                until = time.monotonic() + 1.2
                _wait(app, lambda: time.monotonic() > until, "STATUS? terminal reply")
                _pump(app)
                snap(win, 3, "I/O tab: relays, fan & live terminal", 2500)

                io_page.select(demo.SIMULATED_RELAYS.id)
                relays = io_page.panels[demo.SIMULATED_RELAYS.id]
                heater = relays.outputs["heater"]
                _wait(app, lambda: relays.state()[0] == "green" and heater.may_send(), "Modbus relay module connected")
                relays.outputs["dut_power"].sides["on"].click()
                _wait(app, lambda: relays.outputs["dut_power"].reading.text() == "on", "Modbus coil on")
                heater.field.setText("45")
                heater._set()
                _wait(app, lambda: heater.reading.text().startswith("45"), "Modbus heater set to 45%")
                regs = relays.terminal.registers
                regs.address.setText("4")
                regs.count.setText("1")
                regs.read_button.click()
                _wait(app, lambda: regs.table.rowCount() > 0, "Modbus holding register readback")
                _pump(app, rounds=10)
                snap(win, 3, "Modbus I/O: live register inspector", 2500)

                # ---- Scene 5: Bench-wide Safe State (supplies & loads off first, then relays) ----
                win.safe_state_button.click()
                _wait(
                    app,
                    lambda: (
                        not win.safe_state_button.running()
                        and win.safe_state_window.isVisible()
                        and bool(win.safe_state_window.rows)
                    ),
                    "bench-wide Safe State results",
                )
                # Let the window receive the locked status for every row in SafeStateWindow
                until = time.monotonic() + 1.0
                _wait(app, lambda: time.monotonic() > until, "Safe State lock states")
                win.safe_state_window.adjustSize()
                _pump(app, rounds=10)
                snap(win, 4, "One Safe State for the whole bench", 2900, overlay=win.safe_state_window)

                # Re-enable all instruments and confirm unreportable CH3 so the remaining frames show a calm green bench
                for row in list(win.safe_state_window.rows.values()):
                    if row._again.isEnabled():
                        row._again.click()
                win.safe_state_window.hide()
                if psu.outputs_to_confirm():
                    psu.confirm_for_closing()
                    _wait(app, lambda: not psu.outputs_to_confirm() and not psu.saves_pending(), "CH3 confirmed off")
                _wait(app, lambda: win.desk_status.color() == "green", "bench re-enabled after Safe State")

                # ---- Scene 6: Import & Library -> Find 10 us Glitch -> Export Excel Report ----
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
                win.tabs.setCurrentWidget(win.library_tab)
                win.library_tab.refresh()
                win.lister.wait()
                _pump(app, rounds=10)
                if win.library_tab.captures_table.rowCount() > 0:
                    win.library_tab.captures_table.selectRow(0)
                win.library_tab.folders_label.setText(
                    "Captures: Documents\\MetriDeck\\captures    "
                    "Logs: Documents\\MetriDeck\\logs    "
                    "Reports: Documents\\MetriDeck\\reports"
                )
                _pump(app)
                snap(win, 5, "Library & Tektronix .wfm import", 2000)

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
                analyse.table.selectRow(0)
                analyse._on_cell(0, 0)
                win.statusBar().clearMessage()
                _pump(app, rounds=12)
                snap(win, 5, "Analyse: find & zoom 10 us glitch", 2400)
                win.grab().save(str(OUT_PATH.parent / GLITCH_SHOT))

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
                snap(win, 5, "Export formatted Excel .xlsx report", 2700)

                _wait(app, win.close, "window to close")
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
