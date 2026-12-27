"""Re-shoots MetriDeck's multi-instrument screens into docs/images, offscreen and from demo mode.

    set QT_QPA_PLATFORM=offscreen
    python tools/desk_screenshots.py

The window is the real `MainWindow`; what it talks to is `metrideck.desk.demo.session()` - the same in-process
fake service `metrideck --demo` uses, with its own simulated instruments and I/O boards, its own
instrument list and its own folders. `demo_root` is pointed at a temporary folder (as tests/desk/test_demo.py
does), so no real instrument is opened and the owner's %LOCALAPPDATA%\\MetriDeck Demo, Documents\\MetriDeck
and %APPDATA%\\MetriDeck are left alone.

Each picture is the widget drawn to a PNG with `QWidget.grab()` - the pixels a person would see, without a
screen grab - so run it after changing the desk UI and look at the files: they are the screenshots README.md
and docs/guides/bench-io.md show. Nothing is staged or committed here.

Qt's offscreen platform has no system font database, so offscreen it would draw every glyph as an empty box:
`_use_windows_fonts` registers the faces MetriDeck uses from `C:\\Windows\\Fonts` and makes Segoe UI the
application font, which is what the desktop app is handed by Windows anyway.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

OUT = ROOT / "docs" / "images"
LIST_SHOT = "metrideck-demo-instruments.png"      # the instrument list and the Fluke 123 panel
BENCH_SHOT = "metrideck-demo-capture-all.png"     # All instruments after a Capture all
ADD_SHOT = "metrideck-demo-add-instrument.png"    # the Add instrument dialog
IO_SHOT = "metrideck-demo-io.png"                 # the I/O tab: a board with an output on, and its terminal
SUPPLIES_SHOT = "metrideck-demo-supplies.png"     # the Supplies & Loads tab, with a supply and a load on
NOT_READ = "settings not read"


def _use_windows_fonts(app) -> None:
    """Give an offscreen run the fonts the desktop app gets from Windows, or its text is all empty boxes."""
    from PySide6.QtGui import QFont, QFontDatabase

    if QFontDatabase.families():
        return
    fonts = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
    faces = ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf",         # MetriDeck's UI font
             "consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf",         # its fixed font
             "seguisym.ttf")                                                        # and signs that neither has
    added = [face for face in faces
             if (fonts / face).is_file() and QFontDatabase.addApplicationFont(str(fonts / face)) >= 0]
    if not added:
        raise RuntimeError(f"offscreen Qt has no fonts and {fonts} gave none of {', '.join(faces)}")
    app.setFont(QFont("Segoe UI", 9))        # what Windows hands the desktop app, in place of the fixed font
    print(f"offscreen: no system font database, so the text is drawn from {', '.join(added)}")


def _panel_answered(panel) -> bool:
    """The meter panel has read its meter and can be asked for something: nothing of it is greyed out."""
    return (bool(panel.setting_values()) and any(panel.reading_values().values())
            and not panel.clock_label.text().endswith("not read yet")
            and panel.capture_ab_button.isEnabled() and panel.meter_button.isEnabled())


def _wait(app, fn, what: str, timeout_s: float = 30.0) -> None:
    """Keep processing events until `fn()`: the service, the meter thread and the plots all answer later, and
    a screenshot of a panel that is still waiting for its meter says nothing about how it looks."""
    deadline = time.monotonic() + timeout_s
    while not fn():
        app.processEvents()
        if time.monotonic() > deadline:
            raise RuntimeError(f"timed out waiting for {what}")
        time.sleep(0.05)


def _shoot(widget, name: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    image = widget.grab()
    small = image.toImage().scaled(64, 64)
    colours = {small.pixel(x, y) for y in range(small.height()) for x in range(small.width())}
    if len(colours) < 8:
        raise RuntimeError(f"{name} is {len(colours)} flat colours: that widget had nothing to show")
    if not image.save(str(path)):
        raise RuntimeError(f"could not write {path}")
    print(f"{path.relative_to(ROOT)}: {image.width()} x {image.height()} px, {len(colours)} colours sampled")
    return path


def _shoot_what_is_switched(app, win) -> None:
    """The two tabs that switch something. Afterwards everything is off again: closing the window would ask otherwise."""
    from metrideck.desk import demo

    win.resize(1280, 800)
    win.tabs.setCurrentWidget(win.supplies_page)
    psu, load = (win.supplies_page.panels[name] for name in (demo.SIMULATED_SUPPLY.id, demo.SIMULATED_LOAD.id))
    _wait(app, lambda: psu._psu_controls["CH1"]["toggle"].isEnabled() and load._load_toggle_btn.isEnabled(),
          "the supply and the load to be read")
    psu._psu_controls["CH1"]["toggle"].click()
    load._load_toggle_btn.click()
    _wait(app, lambda: psu.outputs_left_on() == ["CH1 is ON"] and load.outputs_left_on(), "the supply and the load to be on")
    until = time.monotonic() + 2.5                          # (the readouts after that)
    _wait(app, lambda: time.monotonic() > until, "the readouts")
    win.statusBar().clearMessage()                          # (what the pictures before this one have left there)
    _shoot(win, SUPPLIES_SHOT)
    load._load_off_btn.click()
    psu._psu_controls["CH1"]["off"].click()
    _wait(app, lambda: not win.supplies_page.outputs_left_on(unconfirmed=False), "the supply and the load to be off")

    page = win.io_page
    win.tabs.setCurrentWidget(page)
    page.select(demo.SIMULATED_FIXTURE.id)
    board = page.panels[demo.SIMULATED_FIXTURE.id]
    relay, fan = board.outputs["dut_power"], board.outputs["fan"]
    _wait(app, lambda: board.state()[0] == "green" and relay.may_send(), "the board to be connected")
    relay.sides["on"].click()
    _wait(app, lambda: relay.reading.text() == "on", "the relay to be on")
    fan.field.setText("55")
    fan._set()
    _wait(app, lambda: fan.reading.text().startswith("55"), "the fan to run")
    board.terminal.field.setText("STATUS?")
    board.terminal.send_button.click()
    until = time.monotonic() + 1.5
    _wait(app, lambda: time.monotonic() > until, "the answer to the typed line")
    _shoot(win, IO_SHOT)
    board.safe_button.click()
    _wait(app, lambda: relay.reading.text() == "off" and fan.reading.text().startswith("100"), "the board to be safe")


def main() -> int:
    from PySide6.QtWidgets import QApplication, QSplitter

    from metrideck.desk import demo
    from metrideck.desk.instruments_page import BENCH
    from metrideck.desk.window import MainWindow

    with tempfile.TemporaryDirectory(prefix="metrideck-shots-") as temp:
        root = Path(temp) / "demo"
        real_demo_root = demo.demo_root
        demo.demo_root = lambda: root           # the demo's private folder, in the temp dir
        try:
            with demo.session() as config:
                app = QApplication([sys.argv[0]])
                _use_windows_fonts(app)
                # set_demo(True) is left out on purpose: in demo mode the Add dialog's Scan is greyed out, and
                # the README shot is meant to show the dialog as it is on a real bench
                win = MainWindow(config)
                win.resize(1720, 1000)               # wide enough that the meter panel needs no scrolling
                win.show()
                _wait(app, lambda: win.desk_status.color() == "green", "the demo service to answer")

                page = win.instruments_page
                meters = win.meters_page
                meter = demo.SIMULATED_METER.id
                assert meter in meters.panels, f"the demo's meter has no panel: {sorted(meters.panels)}"
                win.tabs.setCurrentWidget(meters)
                meters.select(meter)
                panel = meters.panels[meter]
                # what a person does with the splitter handle: the controls column wants the whole
                # "Capture A / B / A+B / Min/Max" row on screen, which its share at this size would hide
                panel.findChild(QSplitter).setSizes([790, 900])
                panel.refresh()
                _wait(app, lambda: _panel_answered(panel), "the meter panel to read its meter")
                # Also populate the other two demo meters so all three top watch-deck tiles show live values.
                if demo.SIMULATED_199C.id in meters.panels:
                    f199 = meters.panels[demo.SIMULATED_199C.id]
                    f199.refresh()
                    _wait(app, lambda: any(f199.reading_values().values()), "the Fluke 199C panel to read")
                if demo.SIMULATED_LCR.id in meters.panels:
                    lcr_panel = meters.panels[demo.SIMULATED_LCR.id]
                    lcr_panel.refresh_button.click()
                    _wait(app, lambda: lcr_panel._last_reading is not None, "the OpenLCR panel to read")
                panel.capture_ab_button.click()
                _wait(app, lambda: panel.last_capture is not None and not panel.capture_in_progress()
                      and bool(panel.view.curves), "the meter panel to show its capture")
                # M1 = A - B on the shown meter, through the panel view's own edit path (the setup is saved to
                # the temporary config like any other edit), so the picture shows a math chip and its curve
                panel.view.edit_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
                _wait(app, lambda: "M1" in panel.view.math_traces(), "M1 to be computed on the meter panel")
                for _ in range(5):
                    app.processEvents()
                    time.sleep(0.02)
                _shoot(win, LIST_SHOT)

                win.tabs.setCurrentWidget(page)
                page.select(BENCH)
                bench = page.bench_page
                win.resize(1280, 800)       # lanes fit cleanly at a standard 1280x800 laptop size
                # M1 on the demo Hantek: the scope has only CH1, so invert it (−CH1) so the math curve is clearly
                # distinct from CH1 on the square wave. Set before Capture all, so the capture is saved with it
                hantek = win.capture_tab
                hantek.view.edit_math([{"id": "M1", "expr": {"op": "neg", "args": [{"ch": 1}]}}])
                bench.capture_button.click()
                _wait(app, lambda: not bench.running() and bench.manifest is not None,
                      "Capture all to finish", timeout_s=120.0)
                page.select(BENCH)              # the lanes show what their panels captured
                scalar = {demo.SIMULATED_LCR.id, demo.SIMULATED_SUPPLY.id, demo.SIMULATED_LOAD.id}
                capturable = [ident for ident in bench.lanes if ident not in scalar]
                _wait(app, lambda: all(bench.lanes[ident].shown is not None for ident in capturable),
                      "every waveform lane to have a capture to show")
                _wait(app, lambda: "M1" in hantek.view.math_traces(), "M1 to be computed on the demo Hantek")
                _shoot(win, BENCH_SHOT)

                page.open_add_dialog()
                dialog = page.add_dialog
                assert dialog is not None, "the Add instrument row did not open its dialog"
                _wait(app, lambda: dialog.isVisible() and dialog.configured_ids(),
                      "the Add instrument dialog to show the instrument list")
                dialog.select_configured(meter)     # a meter selected: Remove is live, as it is in use
                app.processEvents()
                _shoot(dialog, ADD_SHOT)

                _wait(app, lambda: not win.instruments_page.capture_in_progress()
                      and not win.meters_page.capture_in_progress()
                      and not win.capture_tab.capture_in_progress(), "the captures to be saved")
                dialog.close()
                _shoot_what_is_switched(app, win)
                _wait(app, win.close, "the window to close")
        finally:
            demo.demo_root = real_demo_root
    print(f"five screenshots in {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
