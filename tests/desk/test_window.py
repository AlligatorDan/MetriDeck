"""FreeScope main window (Qt offscreen, stub worker: no real service)."""
import os
import sys
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Signal, Slot  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton  # noqa: E402

from freescope.desk.config import DeskConfig  # noqa: E402
from freescope.errors import FlukeRejected, ProtocolError, ScopeTimeout  # noqa: E402
from .conftest import make_capture  # noqa: E402
from freescope.desk.status import StatusView  # noqa: E402
from freescope.desk.window import MainWindow  # noqa: E402
from freescope.service.theme import apply_dark  # noqa: E402


class StubWorker(QObject):
    status_changed = Signal(object)
    settings_read = Signal(dict)
    progress = Signal(int, int)
    captured = Signal(object, dict, bool)
    failed = Signal(str)
    settings_failed = Signal(str)
    release_asked = Signal(bool)
    busy = Signal(bool)
    released = Signal()
    capture_finished = Signal(bool, str)
    live_state = Signal(bool, str)

    def __init__(self):
        super().__init__()
        self.me_pid = os.getpid()
        self.calls = []

    @Slot()
    def read_settings(self): self.calls.append("read_settings")

    @Slot(dict)
    def apply_settings(self, d): self.calls.append("apply_settings")

    @Slot(int)
    def capture(self, n): self.calls.append("capture")

    @Slot(object)
    def request_capture(self, n): self.calls.append("capture")

    @Slot(bool)
    def set_live(self, on): self.calls.append("set_live")

    @Slot()
    def ask_release(self): self.calls.append("ask_release")

    @Slot()
    def override(self): self.calls.append("override")

    def cancel(self): self.calls.append("cancel")
    def start(self): return self
    def shutdown(self): self.calls.append("shutdown")


GREEN = StatusView("green", "Scope free", None, True, None, None)
HOLDER = {"name": "pytest", "pid": 4242, "kind": "client"}
AMBER = StatusView("amber", "In use by pytest (PID 4242)", HOLDER, False, "waiting for pytest",
                   "pytest (PID 4242)")
RED_SVC = StatusView("red", "Scope service not running", None, False, "scope service not running", None)
RED_USB = StatusView("red", "Scope not connected", None, False, "scope not connected", None)


@pytest.fixture
def made(qtbot, tmp_path):
    cfg = DeskConfig(path=tmp_path / "cfg.json")
    w = StubWorker()
    win = MainWindow(cfg, w)
    qtbot.addWidget(win)
    yield win, w, cfg
    apply_dark(QApplication.instance())


def test_dark_by_default(made):
    win, w, cfg = made
    assert QApplication.instance().palette().color(QPalette.Window).lightness() < 80
    assert win.windowTitle().startswith("FreeScope")


def test_theme_switch_saved(made):
    win, w, cfg = made
    win.set_theme("light")
    assert cfg.theme == "light"
    assert QApplication.instance().palette().color(QPalette.Window).lightness() > 150
    assert DeskConfig.load(cfg.path).theme == "light"
    win.set_theme("dark")
    assert QApplication.instance().palette().color(QPalette.Window).lightness() < 80


def test_tabs_in_order(made):
    win, *_ = made
    names = [win.tabs.tabText(i) for i in range(win.tabs.count())]
    assert names == ["Capture", "Analyse", "Report", "Library", "Fluke 123"]


def test_fluke_capture_is_available_without_hantek_and_enters_library(made, qtbot, monkeypatch):
    win, worker, _ = made
    cap = make_capture(channels=(1,))
    calls = []

    class StubMeter:
        @classmethod
        def open(cls, port):
            calls.append(("open", port))
            return cls()

        def capture(self, channels):
            calls.append(("capture", channels))
            return cap, {"Instrument": "Fluke 123"}

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("freescope.desk.fluke_tab.Fluke123", StubMeter)
    worker.status_changed.emit(RED_USB)
    tab = win.fluke_tab
    win.tabs.setCurrentWidget(tab)
    tab.port.setText("COM6")
    assert tab.capture_button.isEnabled()
    with qtbot.waitSignal(tab.capture_saved, timeout=5000):
        tab.capture_button.click()
    assert calls == [("open", "COM6"), ("capture", "A"), ("close",)]
    assert win.current_record.client == "Fluke 123"
    assert win.library.list_captures()[0].npz == win.current_record.npz
    assert win.current_record.settings["Serial port"] == "COM6"
    assert tab.view.title().startswith("Fluke 123 Channel A")


@pytest.mark.parametrize("error, shown", [
    (FlukeRejected("QW 11", 2, 8, "not valid in the meter's present state"),
     "Fluke QW 11 rejected (acknowledge 2): not valid in the meter's present state. "
     "Enable the Channel A voltage waveform and use a timebase outside Roll mode."),
    (FlukeRejected("QW 11", 1, 1, "illegal command"),
     "Fluke QW 11 rejected (acknowledge 1): illegal command"),
    (ProtocolError("Fluke Channel A contains overloaded or invalid samples. Check its range and try again."),
     "Fluke Channel A contains overloaded or invalid samples. Check its range and try again."),
    (ScopeTimeout("Fluke 123 on COM6 stopped responding"), "Fluke 123 on COM6 stopped responding"),
])
def test_fluke_capture_errors_are_shown_and_the_port_is_closed(made, qtbot, monkeypatch, error, shown):
    win, *_ = made
    closed = []

    class StubMeter:
        @classmethod
        def open(cls, port):
            return cls()

        def capture(self, channels):
            raise error

        def close(self):
            closed.append(True)

    monkeypatch.setattr("freescope.desk.fluke_tab.Fluke123", StubMeter)
    tab = win.fluke_tab
    tab.port.setText("COM6")
    with qtbot.waitSignal(tab.message, timeout=5000) as sent:
        tab.capture_button.click()
    assert sent.args == [f"Could not read Channel A on COM6: {shown}"]
    assert tab.status.text() == sent.args[0]
    assert closed == [True]
    assert tab.capture_button.isEnabled()
    assert not win.library.list_captures()


def test_fluke_capture_without_pyserial_explains_how_to_install_it(made, qtbot, monkeypatch):
    win, *_ = made
    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace())     # the unrelated 'serial' package
    tab = win.fluke_tab
    tab.port.setText("COM6")
    with qtbot.waitSignal(tab.message, timeout=5000) as sent:
        tab.capture_button.click()
    assert sent.args[0].startswith("Could not read Channel A on COM6: Fluke capture requires pyserial. "
                                   "Install freescope[fluke]")


def test_status_bar_states(made):
    win, w, cfg = made
    win.show()
    scope_btn, set_btn = QPushButton("cap"), QPushButton("set")
    win.register_scope_control(scope_btn)
    win.register_settings_control(set_btn)
    sb = win.desk_status
    w.status_changed.emit(GREEN)
    assert sb.text() == "Scope free" and sb.color() == "green"
    assert scope_btn.isEnabled() and set_btn.isEnabled()
    assert not sb.ask_button.isVisible() and not sb.override_button.isVisible()
    w.status_changed.emit(AMBER)
    assert sb.ask_button.isVisible() and sb.override_button.isVisible()
    assert not scope_btn.isEnabled() and scope_btn.toolTip() == "waiting for pytest"
    assert not set_btn.isEnabled()
    w.status_changed.emit(RED_SVC)                 # recoverable: controls stay enabled
    assert sb.color() == "red" and scope_btn.isEnabled() and set_btn.isEnabled()
    assert not sb.ask_button.isVisible()
    w.status_changed.emit(RED_USB)                 # recoverable too: the next capture reconnects
    assert sb.color() == "red" and scope_btn.isEnabled()
    w.status_changed.emit(StatusView("green", "Scope free", None, True, None, "x (PID 5)"))
    assert scope_btn.isEnabled() and scope_btn.toolTip() == ""
    assert not set_btn.isEnabled() and set_btn.toolTip() == "settings locked by x (PID 5)"


def test_own_hold_hides_buttons(made):
    win, w, cfg = made
    win.show()
    me = {"name": "FreeScope", "pid": w.me_pid, "kind": "gui"}
    w.status_changed.emit(StatusView("amber", "In use by FreeScope", me, True, None, None))
    assert not win.desk_status.ask_button.isVisible()


def test_override_asks_first(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(AMBER)
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.No)
    win.desk_status.override_button.click()
    assert w.calls == [] and "Stop pytest (PID 4242) and take the scope?" in asked[0][2]
    Btn = QMessageBox.StandardButton
    assert asked[0][3] == Btn.Yes | Btn.No and asked[0][4] == Btn.No
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    win.desk_status.override_button.click()
    assert w.calls == ["override"]
    win.desk_status.ask_button.click()
    assert w.calls == ["override", "ask_release"]


def test_release_asked_messages(made):
    win, w, cfg = made
    w.status_changed.emit(AMBER)
    w.release_asked.emit(True)
    assert win.statusBar().currentMessage() == "Asked pytest to release the scope"
    w.release_asked.emit(False)
    assert win.statusBar().currentMessage() == (
        "pytest doesn't respond to release requests — use Override to take the scope")


def test_capture_progress_and_failed(made):
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    w.progress.emit(50, 200)
    assert win.desk_status.text() == "Capturing… 25 %"
    w.captured.emit(make_capture(), {}, False)
    w.capture_finished.emit(True, "")
    assert win.desk_status.text() == "Scope free"
    w.progress.emit(100, 100)
    w.failed.emit("boom")
    assert win.statusBar().currentMessage() == "boom"
    w.capture_finished.emit(False, "boom")
    assert win.desk_status.text() == "Scope free"


def test_close_saves_geometry_and_shuts_down(made):
    win, w, cfg = made
    win.show()
    win.close()
    assert "geometry" in cfg.window and "shutdown" in w.calls
    assert "geometry" in DeskConfig.load(cfg.path).window


def test_tray_open_desk_enabled(qtbot, fake_service, monkeypatch):
    import subprocess
    import sys
    from freescope.service.tray import ServiceTray
    service, fake, ep = fake_service
    seen = {}
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(cmd=cmd, kw=kw))
    tray = ServiceTray(service, QApplication.instance())
    try:
        assert tray._desk.isEnabled()
        tray._desk.trigger()
    finally:
        tray.close()
    assert seen["cmd"][1:] == ["-m", "freescope.desk"]
    assert os.path.basename(seen["cmd"][0]).lower() in ("pythonw.exe", os.path.basename(sys.executable).lower())
    assert seen["kw"]["stdin"] is subprocess.DEVNULL


def test_reads_settings_once_on_startup_only(made):
    """A full read takes ~25 s on the real scope: never on every status flip (a share client's every call
    made the scope briefly unusable and so re-read 20 times for 20 calls). The worker re-reads after real
    hand-overs and reconnects by itself."""
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    w.status_changed.emit(AMBER)
    w.status_changed.emit(GREEN)
    w.status_changed.emit(RED_USB)
    w.status_changed.emit(GREEN)
    assert w.calls.count("read_settings") == 1


def test_status_emitted_before_the_window_connected_is_not_lost(qtbot):
    """A real worker's first poll can finish while the window is still being built (found on hardware)."""
    w = StubWorker()
    w.last_view = GREEN
    win = MainWindow(DeskConfig(), w)
    qtbot.addWidget(win)
    assert win.desk_status.color() == "green"


def test_opens_on_the_capture_tab(qtbot):
    win = MainWindow(DeskConfig(), StubWorker())
    qtbot.addWidget(win)
    assert win.tabs.currentIndex() == 0 and win.tabs.tabText(0) == "Capture"


# ---- final review ----------------------------------------------------------------------

def test_recoverable_scope_outage_keeps_capture_enabled(made):
    win, w, cfg = made
    scope_btn = QPushButton("cap")
    win.register_scope_control(scope_btn)
    w.status_changed.emit(RED_USB)
    assert win.desk_status.color() == "red" and scope_btn.isEnabled()


def test_close_shuts_the_worker_down_before_draining(made, monkeypatch):
    win, w, cfg = made
    order = []
    w.shutdown = lambda: order.append("worker")
    for name in ("capture_tab", "analyse_tab", "report_tab", "library_tab"):
        monkeypatch.setattr(getattr(win, name), "shutdown", lambda n=name: order.append(n))
    win.show()
    win.close()
    assert order[0] == "worker" and set(order[1:]) == {"capture_tab", "analyse_tab", "report_tab", "library_tab"}


def test_close_saves_a_capture_posted_before_it(made, qtbot):
    """A capture the worker finished just before the close is still queued: processed, then saved."""
    import threading
    win, w, cfg = made
    win.library.dir = cfg.path.parent / "caps"
    win.show()
    t = threading.Thread(target=lambda: w.captured.emit(make_capture(), {}, False))
    t.start()
    t.join()                                             # queued to the GUI thread, not delivered yet
    win.close()
    assert len(list(win.library.dir.glob("*.npz"))) == 1 and list(win.library.dir.glob("*.json"))


def test_close_during_a_capture_asks_first(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(GREEN)
    win.capture_tab.capture_button.click()
    asked = []
    Btn = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a) or Btn.No)
    win.close()
    assert win.isVisible() and "shutdown" not in w.calls
    assert asked[0][2] == "A capture is in progress — close anyway? It will be discarded."
    assert asked[0][3] == Btn.Yes | Btn.No and asked[0][4] == Btn.No
    monkeypatch.setattr(QMessageBox, "question", lambda *a: Btn.Yes)
    win.close()
    assert not win.isVisible() and "shutdown" in w.calls


def test_no_question_on_close_after_the_capture_finished(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(GREEN)
    win.capture_tab.capture_button.click()
    w.capture_finished.emit(False, "cancelled")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: pytest.fail("asked"))
    win.close()
    assert not win.isVisible()


def test_light_theme_trace_colours(made):
    from freescope.desk import plot
    win, w, cfg = made
    win.capture_tab.view.show_capture(make_capture())
    dark = {ch: c.opts["pen"].color().name() for ch, c in win.capture_tab.view.curves.items()}
    win.set_theme("light")
    light = {ch: c.opts["pen"].color().name() for ch, c in win.capture_tab.view.curves.items()}
    assert dark == {1: "#f2c744", 2: "#3fc1f5"}
    assert light == {1: plot.CH_COLOURS_LIGHT[1], 2: plot.CH_COLOURS_LIGHT[2]}
    assert all(dark[ch] != light[ch] for ch in dark)
    assert win.analyse_tab.view.colours == plot.CH_COLOURS_LIGHT
    assert win.analyse_tab._colours == plot.CH_COLOURS_LIGHT
    win.set_theme("dark")
    assert win.analyse_tab._colours[1] == "#f2c744"


def test_menus_shortcuts_and_busy_indicator(made):
    win, w, cfg = made
    lines = "\n".join(win.shortcut_lines())
    for key in ("Space", "Ctrl+E", "Ctrl+R", "Ctrl+1", "F1"):
        assert key in lines, key
    tops = [a.text().replace("&", "") for a in win.menuBar().actions()]
    assert tops == ["File", "Capture", "Analyse", "View", "Help"]
    w.busy.emit(True)
    assert not win.busy_bar.isHidden()
    w.busy.emit(False)
    assert win.busy_bar.isHidden()

def test_single_key_shortcuts_leave_lists_and_combos_alone(made):
    """L, F and Space type ahead in a focused table or combo box instead of starting Live / Fit / Capture."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    win, w, cfg = made

    def overridden(widget, key, text, mods=Qt.NoModifier):
        ev = QKeyEvent(QEvent.ShortcutOverride, key, mods, text)
        ev.ignore()                                  # as QShortcutMap sends it
        QApplication.sendEvent(widget, ev)
        return ev.isAccepted()

    assert overridden(win.library_tab.captures_table, Qt.Key_L, "l")
    assert overridden(win.library_tab.captures_table.viewport(), Qt.Key_Space, " ")
    assert not overridden(win.capture_tab.live_button, Qt.Key_L, "l")        # a button: L still means Live
    assert not overridden(win.library_tab.captures_table, Qt.Key_O, "\x0f", Qt.ControlModifier)


def test_capture_and_live_keys_only_on_the_capture_tab(made):
    win, w, cfg = made
    cap, live = win._capture_tab_actions
    assert cap.isEnabled() and live.isEnabled()
    for tab in (win.analyse_tab, win.report_tab, win.library_tab):
        win.tabs.setCurrentWidget(tab)
        assert not cap.isEnabled() and not live.isEnabled()
    win.tabs.setCurrentWidget(win.capture_tab)
    assert cap.isEnabled() and live.isEnabled()


def test_no_busy_bar_beside_the_capture_progress(made):
    win, w, cfg = made
    w.progress.emit(1, 10)
    w.busy.emit(True)
    assert win.busy_bar.isHidden()


def test_a_closed_combo_leaves_space_to_capture(made):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    win, w, cfg = made
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    QApplication.sendEvent(win.capture_tab.points_combo, ev)
    assert not ev.isAccepted()


def test_space_ticks_a_focused_check_box(made):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    win, w, cfg = made
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    QApplication.sendEvent(win.capture_tab.gen_on, ev)
    assert ev.isAccepted()


# ---- review round: the close and the settings file -------------------------------------------

def test_a_theme_that_cannot_be_saved_is_reported(made, monkeypatch):
    win, w, cfg = made

    def boom():
        raise OSError("the settings file is locked")
    monkeypatch.setattr(cfg, "save", boom)
    win.set_theme("light")
    assert cfg.theme == "light"                          # the theme is shown
    assert "locked" in win.statusBar().currentMessage()  # but the user is told it was not saved


def test_close_reports_a_failed_export(made, monkeypatch):
    """The export's result is delivered while the window closes: a failed export is not swallowed."""
    import time
    from PySide6.QtCore import Qt
    from freescope.desk import report_tab as report_tab_mod

    win, w, cfg = made
    win.library.save_capture(make_capture(), name="x", settings={})
    win.report_tab.refresh()
    win.lister.wait()
    win.report_tab.capture_list.item(0).setCheckState(Qt.Checked)
    assert win.report_tab.export_button.isEnabled()

    def boom(*a, **k):
        time.sleep(0.3)                              # the export is still running when the window closes
        raise OSError("no space left on the disk")
    monkeypatch.setattr(report_tab_mod, "export_report", boom)
    asked = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: asked.append(a))
    win.show()
    win.report_tab.export()
    win.close()
    assert asked and "no space left" in asked[0][2]


# ---- colour ------------------------------------------------------------------------------------

def _tint(state, dark):
    from freescope.desk import colours as c
    return f"DeskStatusBar {{ background-color: {c.blend(c.trace(state, dark), c.WINDOW[dark], c.APP_TINT)}; }}"


def _ch1_title(win):
    from PySide6.QtWidgets import QGroupBox
    return next(b for b in win.capture_tab.findChildren(QGroupBox) if b.title() == "CH1").styleSheet()


def test_status_bar_colours_follow_state(made):
    from PySide6.QtCore import Qt
    from freescope.desk import colours
    win, w, cfg = made
    sb = win.desk_status
    assert sb.testAttribute(Qt.WA_StyledBackground)
    for view, state in ((GREEN, "green"), (AMBER, "amber"), (RED_SVC, "red")):
        w.status_changed.emit(view)
        assert colours.text(state, True) in sb._text.styleSheet()
        assert sb.styleSheet() == _tint(state, True)
    assert colours.text("red", True) in sb.override_button.styleSheet()


def test_status_after_switch_to_light(made):
    from freescope.desk import colours
    win, w, cfg = made
    win.set_theme("light")
    w.status_changed.emit(AMBER)
    sb = win.desk_status
    assert "#8a5a00" in sb._text.styleSheet() and sb.styleSheet() == _tint("amber", False)
    assert colours.text("red", False) in sb.override_button.styleSheet()


def test_starts_in_light(qtbot, tmp_path):
    from freescope.desk import capture_tab as ct
    cfg = DeskConfig(path=tmp_path / "cfg.json", theme="light")
    win = MainWindow(cfg, StubWorker())
    qtbot.addWidget(win)
    try:
        win.worker.status_changed.emit(GREEN)
        assert "#8a6500" in _ch1_title(win)
        assert "#186a3a" in win.desk_status._text.styleSheet()
        assert win.capture_tab.capture_button.styleSheet() == ct.capture_style(False)
        assert win.library_tab._dark is False and win.analyse_tab._dark is False
    finally:
        apply_dark(QApplication.instance())


def test_theme_round_trip(made):
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    assert "#f2c744" in _ch1_title(win) and "#5cd06a" in win.desk_status._text.styleSheet()
    win.set_theme("light")
    assert "#8a6500" in _ch1_title(win) and "#186a3a" in win.desk_status._text.styleSheet()
    assert win.library_tab._dark is False
    win.set_theme("dark")
    assert "#f2c744" in _ch1_title(win) and "#5cd06a" in win.desk_status._text.styleSheet()
    assert win.library_tab._dark is True and win.capture_tab._dark is True


def test_copy_diagnostics_reports_missing_service(made):
    win, worker, _ = made
    worker.status_changed.emit(RED_SVC)
    win.copy_diagnostics()
    assert "Connection: service unavailable" in QApplication.clipboard().text()


@pytest.mark.parametrize("width,height", [(1024, 576), (870, 520)])
def test_primary_controls_visible_on_compact_desktops(qtbot, made, width, height):
    win, _, _ = made
    win.show()
    win.resize(width, height)
    qtbot.waitUntil(lambda: win.width() == width and win.height() == height)
    for tab, controls in (
        (win.capture_tab, (win.capture_tab.capture_button, win.capture_tab.live_button,
                           win.capture_tab.save_frame_button)),
        (win.analyse_tab, (win.analyse_tab.capture_combo, win.analyse_tab.run_button)),
    ):
        win.tabs.setCurrentWidget(tab)
        qtbot.waitUntil(lambda: all(widget.visibleRegion().boundingRect() == widget.rect() for widget in controls))


def test_help_user_guide_uses_packaged_resource(made, monkeypatch):
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QTextBrowser
    from freescope.desk import window as win_mod

    win, _, _ = made
    help_action = next(a for a in win.menuBar().actions() if a.text().replace("&", "") == "Help")
    labels = [a.text().replace("&", "") for a in help_action.menu().actions()]
    assert "User guide" in labels

    dlg = win.show_help()
    try:
        browser = dlg.findChild(QTextBrowser)
        assert browser is not None
        text = browser.toPlainText()
        assert "freescope --demo" in text
        assert "WinUSB" in text
        assert "Copy diagnostics" in text
        assert "Rollback WinUSB driver" in text
    finally:
        dlg.close()

    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    win._open_help_in_browser()
    assert len(opened) == 1
    assert opened[0].isLocalFile()
    assert opened[0].toLocalFile().endswith("help.html")
    assert win_mod._help_file_path().is_file()


def test_help_copy_in_the_temp_folder_is_named_for_freescope(monkeypatch, tmp_path):
    # used when the package has no help.html beside it (a zipped install): the copy is written to the temp folder
    from freescope.desk import window as win_mod
    from freescope.desk.report import app_version
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(win_mod, "__file__", str(tmp_path / "nowhere" / "window.py"))
    monkeypatch.setattr(win_mod.tempfile, "gettempdir", lambda: str(folder))
    path = win_mod._help_file_path()
    assert path == folder / f"freescope_help_{app_version()}.html"
    assert "WinUSB" in path.read_text(encoding="utf-8")
